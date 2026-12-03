"""Local product API for Matjakt.

The store websites do not publish a stable public API. This service uses
Playwright against their public shopping pages and returns one normalized
shape to the frontend. Keep request volume low and check each store's terms
before deploying this publicly.
"""

import concurrent.futures
import hashlib
import hmac
import json
import logging
import math
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import Request, urlopen

# .env läses FÖRE service-importerna: services.grocery.api räknar ut DB_PATH
# vid import, så en MATJAKT_DATA_DIR i .env ignorerades tyst när filen
# lästes först efteråt - backend startade mot en tom databas.
def load_dotenv(path):
    """Minimal .env loader: fills unset env vars only, never overrides values
    already set by the shell. Avoids adding python-dotenv as a dependency."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key and key not in os.environ:
            os.environ[key] = value.strip()


load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from playwright.sync_api import sync_playwright
from services.accounts import AccountError, AccountStore
from services.analytics import ACTIVATION_EVENT, ANALYTICS_EVENTS, AnalyticsStore
from services import mailings
from services.household import HouseholdStore, NotificationStore
from services.push import PushStore, WeeklyPushScheduler, WebPushSender
from services.household.routes import HouseholdRouter
from services.billing import StripeError, cancel_subscription, create_checkout_session, create_customer, create_portal_session, parse_event, verify_webhook_signature, delete_customer, subscription_period_end, fetch_price as fetch_stripe_price
from services.billing import matjakt_user_id as stripe_matjakt_user_id, orphan_subscriptions as stripe_orphan_subscriptions
from services.billing import automatic_tax_allowed, price_verdict as stripe_price_verdict, tax_readiness as stripe_tax_readiness
from services.billing import oss as stripe_oss
from services.billing import withdrawal
from services.billing import gate as paywall
from services.billing import activation as billing_activation
from services.billing import apple as billing_apple
from services.billing import dunning as billing_dunning
from services.billing import referral as billing_referral
from services.billing.codes import CodeError, PremiumCodeStore, expiry_in
from services.billing import fetch_subscription as fetch_stripe_subscription, update_customer_email as stripe_update_customer_email
from services.billing.savings import SavingsStore
from services.email import MailError, MailNotConfigured, check_transport as check_mail_transport, is_configured as mail_is_configured, send_email
from services.accounts import ratelimit  # noqa: E402
from services.accounts import clientip  # noqa: E402
from services.accounts import data_export  # noqa: E402
from services import admin_audit  # noqa: E402
from services import backup as backup_service  # noqa: E402
from services import backup_crypto  # noqa: E402
from services.bounded_server import BoundedThreadingHTTPServer  # noqa: E402
from services.grocery import alerts as grocery_alerts  # noqa: E402
from services.grocery import api as grocery_api  # noqa: E402
from services.recipes import api as recipes_api
from services.recipes import prices as recipe_prices
from services.accounts import features as plan_features  # noqa: E402
from services.grocery import importer as grocery_importer  # noqa: E402
from services.grocery.scheduler import SCHEDULER as GROCERY_SCHEDULER  # noqa: E402
from services.pricing import CHAIN_TO_PRIMAT, KeyValueCacheStore, OpenFoodFactsError, PRIMAT_ATTRIBUTION, PriceCacheStore, PrimatError, image_url_for_gtin, nearby_stores as primat_nearby_stores, primat_account_status, resolve_stores as primat_resolve_stores, search_products as primat_search_products, to_matjakt_product as primat_to_matjakt_product
from services.recipe_providers import RecipeService, TheMealDbProvider

from services.observability import (  # noqa: E402
    METRICS, configure_logging, email_domain, log_access, new_request_id, request_id_var)
configure_logging()
logger = logging.getLogger("matjakt.api")



HOST = os.environ.get("MATJAKT_HOST", "127.0.0.1")
PORT = int(os.environ.get("MATJAKT_PORT", os.environ.get("PORT", "8000")))
def _parse_allowed_origins(raw):
    """MATJAKT_FRONTEND_ORIGIN may hold one origin or several comma-separated
    ones (used during the matjakt.store domain migration, so both the new
    domain and the old GitHub Pages origin stay allowed at once)."""
    origins = [o.strip().rstrip("/") for o in raw.split(",")]
    return tuple(o for o in origins if o)


ALLOWED_ORIGINS = _parse_allowed_origins(os.environ.get("MATJAKT_FRONTEND_ORIGIN", "http://localhost:5500"))
# Back-compat single-value name, kept as the default/fallback CORS origin
# (e.g. for non-browser requests with no Origin header).
ALLOWED_ORIGIN = ALLOWED_ORIGINS[0]
# Where Stripe should redirect the browser back to after checkout/the billing portal.
# Distinct from ALLOWED_ORIGIN (used for the CORS header, which must be a bare origin
# with no path) because GitHub Pages serves this app from a project subpath
# (.../matjakt/), not the origin root.
APP_URL = os.environ.get("MATJAKT_APP_URL", ALLOWED_ORIGIN).rstrip("/")
# Ordinary product prices: fresh for 6h, matching how often a Swedish
# grocery chain actually changes shelf prices (campaigns are handled
# separately below, at a much shorter TTL, since those genuinely can start
# or end within hours).
CACHE_TTL_SECONDS = 900
CACHE_MAX_AGE_SECONDS = 6 * 3600
ICA_STORE_FAILURE_TTL_SECONDS = 300
ICA_STORE_SUCCESS_TTL_SECONDS = 24 * 3600
# Each worker thread keeps its own persistent Chromium process alive (see
# get_shared_browser) - this is therefore also the hard ceiling on how many
# Chromium processes can ever run at once. Defaults to 1 (not 3) because the
# production host has just 512MB-2GB of RAM; a second concurrent browser is
# exactly what caused a real OOM kill (Render Events: "Ran out of memory
# (used over 512MB)") on 2026-08-30. Only raise this on a host with RAM to
# spare for genuinely concurrent scraping.
MAX_CONCURRENT_SCRAPES = int(os.environ.get("MATJAKT_MAX_SCRAPES", "1"))
MAX_BATCH_ITEMS = 20
PANTRY_RECIPE_CACHE_TTL_SECONDS = 1800
CAMPAIGN_CACHE_TTL_SECONDS = 3600
# Produkthändelserna (se _handle_analytics_event) - en fast allowlist, inte
# fritext, så vägen aldrig kan bli en plats att smuggla in godtycklig data
# genom. Listan och lagringen bor i services/analytics; namnet här finns
# kvar för äldre anrop och tester.
ANALYTICS_ALLOWED_EVENTS = ANALYTICS_EVENTS
CAMPAIGN_CAPABLE_CHAINS = ("Coop", "Hemköp")
CAMPAIGN_SCAN_INGREDIENTS = ["Kycklingfilé", "Kycklinglårfilé", "Köttfärs", "Biff", "Fläskfilé", "Laxfilé", "Fryst torsk", "Räkor", "Kalvschnitzel", "Falukorv", "Halloumi"]
GEOCODE_CACHE_TTL_SECONDS = 86400
PREMIUM_CODE = os.environ.get("MATJAKT_PREMIUM_CODE", "")
# H5: den gamla env-koden var en EVIG sträng utan förbrukning, utgång eller
# räknare. Den fungerar fortfarande - men som en RAD med gränser, och
# gränserna är satta säkert från början. Adam höjer dem i Renders dashboard
# om han behöver; en osäker standard hade varit ett hål som ingen upptäcker
# förrän koden ligger på ett forum.
PREMIUM_CODE_DAYS = int(os.environ.get("MATJAKT_PREMIUM_CODE_DAYS") or 365)
PREMIUM_CODE_MAX_USES = int(os.environ.get("MATJAKT_PREMIUM_CODE_MAX_USES") or 50)

# UTVECKLINGSLÅSET ÄR AVVECKLAT (2026-09-06). Matjakt är öppet för
# allmänheten: konsumentvägarna (recept, butiker, prissättning) kräver ingen
# token, konto- och hushållsdata kräver användarsession, admin kräver
# admin-token, partner partnernyckel och Stripes webhook sin signatur.
# Native-appen (capacitor://localhost) kunde annars hamna i ett UI utan
# någon väg att skaffa en gate-token. /api/health -> gate: false.
# Gates GET /api/admin/primat-status (current Primat quota usage) - a
# separate, unset-by-default secret, not tied to any user account (this app
# has no admin-role concept on accounts, and building one just for this one
# read-only diagnostic would be more machinery than the need warrants). When
# unset, the endpoint refuses every request rather than falling open.
# .strip() ÄR INTE KOSMETIK. Jämförelsen är hmac.compare_digest, tecken för
# tecken. Klistrar man in en hemlighet i Renders formulär följer det lätt med
# en radbrytning eller ett mellanslag på slutet - och då är "hemlighet\n" inte
# lika med "hemlighet", fast de ser identiska ut på skärmen. Resultatet blir
# 404 på varje försök med RÄTT värde, utan att något i loggen säger varför.
# MATJAKT_MAIL_SECRET strippades redan; de här två glömdes.
#
# Ingen hemlighet har ett meningsfullt inledande eller avslutande blanksteg,
# så det finns ingenting att förlora. HTTP tar redan bort blanksteg runt
# headervärden, så det är miljösidan som behövde det här.
def secret_from_env(name: str) -> str:
    """En hemlighet ur miljön, utan omgivande blanksteg."""
    return os.environ.get(name, "").strip()


ADMIN_TOKEN = secret_from_env("MATJAKT_ADMIN_TOKEN")
# B5: nedladdningen av HELA kontodatabasen har en egen hemlighet. Kontroll-
# rumstoken sitter i en webbläsare, i utvecklarverktyg och i minst en gammal
# commit (27edd8a); allas personuppgifter ska inte hänga på samma sträng.
# Sätts den inte finns vägen inte - 404 som allt annat okänt.
BACKUP_TOKEN = secret_from_env("MATJAKT_BACKUP_TOKEN")
# B8: tak för samtidiga anslutningar. ThreadingHTTPServer startade en tråd
# per anslutning utan gräns - femtusen tysta sockets räckte för att döda en
# 512 MB-instans. Se services/bounded_server.py.
try:
    MAX_CONNECTIONS = max(1, int(os.environ.get("MATJAKT_MAX_CONNECTIONS", "64") or 64))
except ValueError:
    MAX_CONNECTIONS = 64
# Sätts i main() så /api/health kan visa hur nära taket vi ligger.
SERVER = None
PRIMAT_API_KEY = secret_from_env("PRIMAT_API_KEY")
PRIMAT_STORE_CACHE_TTL_SECONDS = 86400
PRIMAT_CIRCUIT_COOLDOWN_SECONDS = 60
OFF_IMAGE_CACHE_TTL_SECONDS = 7 * 86400
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PRICE_MONTHLY = os.environ.get("STRIPE_PRICE_MONTHLY", "")
STRIPE_PRICE_YEARLY = os.environ.get("STRIPE_PRICE_YEARLY", "")

# Resultatet av uppstartens Stripe-kontroll (fylls av verify_stripe_prices).
# Ett pris-id som inte finns märks annars först när en kund trycker
# "Prenumerera" - och bara på just den planen. Innehåller aldrig id:n eller
# nyckelmaterial, bara om det stämmer, så /api/health kan visa det öppet.
STRIPE_PRICE_CHECK = {"checked": False}


STRIPE_PLANS = (("monthly", 5900, "month"), ("yearly", 39900, "year"))


def stripe_price_id(plan: str) -> str:
    return STRIPE_PRICE_YEARLY if plan == "yearly" else STRIPE_PRICE_MONTHLY


def check_oss_countries(*, alarm=True):
    """B2b: har någon BETALANDE kund en adress utanför Sverige?

    Prenumerationen går att köpa från vilket EU-land som helst, och då gäller
    köparlandets momssats via One Stop Shop. Stripe Tax räknar rätt sats av
    sig självt - men OSS-registreringen görs hos Skatteverket, och den finns
    inte förrän Adam gjort den. Kontrollen ska alltså upptäcka den FÖRSTA
    utländska kunden när hon dyker upp, inte vid en granskning två år senare
    med retroaktiv moms i ett land vi inte var registrerade i.

    Får aldrig stoppa något: ett nätfel mot Stripe är inte en tysk kund, och
    svaret säger då att kontrollen inte kördes i stället för att låtsas att
    listan är tom.

    Sammanfattningen (ALDRIG kundlistan - den bär e-postadresser) läggs i
    STRIPE_PRICE_CHECK så /api/health kan visa den utan admin-token, precis
    som de andra Stripe-kontrollerna."""
    if not STRIPE_SECRET_KEY:
        report = stripe_oss.unavailable("Stripe är inte konfigurerat")
    else:
        try:
            report = stripe_oss.foreign_customers(STRIPE_SECRET_KEY)
        except Exception as error:
            logger.exception("OSS-kontrollen kunde inte köras")
            report = stripe_oss.unavailable(
                f"kontrollen kunde inte köras ({error.__class__.__name__})")
    if report.get("alarm") and alarm:
        METRICS.incr("stripe_oss_foreign_customer")
        logger.error("OSS-LARM: %s. GET /api/admin/stripe-check listar kunderna.",
                     report.get("reason"))
    STRIPE_PRICE_CHECK["oss"] = {key: report.get(key) for key in
                                 ("alarm", "foreignCount", "countries", "unknownCountry",
                                  "checked", "truncated", "reason", "available")}
    return report


def verify_stripe_prices():
    """Frågar Stripe om de konfigurerade priserna finns och stämmer
    (59 kr/mån, 399 kr/år, ingen provperiod, angivna INKLUSIVE moms) och om
    Stripe Tax är aktiverat. Körs vid uppstart i bakgrunden och får aldrig
    stoppa servern.

    Domen per pris fälls av services/billing/tax.py, samma modul som
    kontrollrummet läser - de två får aldrig säga olika saker om samma
    pris. Resultatet av momsdelen styr dessutom om checkout skickar
    automatic_tax: se stripe_client.create_checkout_session."""
    if not STRIPE_SECRET_KEY:
        STRIPE_PRICE_CHECK.update(checked=True, ok=None, reason="Stripe är inte konfigurerat",
                                  automaticTax={"ready": False, "reason": "Stripe är inte konfigurerat"})
        return STRIPE_PRICE_CHECK
    result = {"checked": True, "checkedAt": time.time(), "plans": {}}
    for plan, amount, interval in STRIPE_PLANS:
        price_id = stripe_price_id(plan)
        if not price_id:
            result["plans"][plan] = "saknas i miljön"
            continue
        try:
            result["plans"][plan] = stripe_price_verdict(
                fetch_stripe_price(STRIPE_SECRET_KEY, price_id), amount, interval)
        except Exception as error:                       # nätfel, fel id, allt
            # Kategori, inte råtext: /api/health är öppen och ska inte eka
            # tillbaka konfigurationsvärden. Detaljen hamnar i loggen.
            logger.exception("Stripe-priset för %s kunde inte hämtas", plan)
            result["plans"][plan] = ("finns inte i Stripe-kontot" if "no such price" in str(error).lower()
                                     else "kunde inte hämtas")
    prices_ok = all(value == "ok" for value in result["plans"].values())
    tax = stripe_tax_readiness(STRIPE_SECRET_KEY)
    # automatic_tax kräver BÅDA halvorna. Skickas det utan aktiverad Stripe
    # Tax vägrar Stripe skapa sessionen och köpknappen slutar fungera för
    # alla - därför är klartecknet villkorat, och synligt i /api/health.
    result["automaticTax"] = {"ready": bool(prices_ok and tax["active"]), "taxSettings": tax["status"],
                              "reason": tax["reason"] if not tax["active"] else
                              (None if prices_ok else "priserna är inte satta inklusive moms")}
    result["ok"] = prices_ok and result["automaticTax"]["ready"]
    STRIPE_PRICE_CHECK.clear()
    STRIPE_PRICE_CHECK.update(result)
    if not result["ok"]:
        logger.error("Stripe-konfigurationen stämmer inte: priser=%s moms=%s",
                     result["plans"], result["automaticTax"])
    # B2b: OSS-kontrollen körs i samma svep, så larmet finns i /api/health
    # från första uppstarten - inte först när någon öppnar kontrollrummet.
    check_oss_countries()
    return STRIPE_PRICE_CHECK
MAIL_CONFIG = {
    "host": os.environ.get("SMTP_HOST", ""),
    "port": os.environ.get("SMTP_PORT", "587"),
    "user": os.environ.get("SMTP_USER", ""),
    "password": os.environ.get("SMTP_PASSWORD", ""),
    "from_email": os.environ.get("SMTP_FROM_EMAIL", ""),
}
# Utskick (services/mailings). Av tills MATJAKT_MAILINGS_ENABLED=1 - en lokal
# körning mejlar aldrig någon av sig själv. Avprenumerationslänkarna signeras
# med MATJAKT_MAIL_SECRET, annars admin-token; saknas båda skickas inget.
MAILINGS_ENABLED = os.environ.get("MATJAKT_MAILINGS_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
# Utan egen nyckel HÄRLEDS en ur admin-token i stället för att vara den:
# två förtroendenivåer ska inte dela hemlighet, och en avprenumerationslänk
# får aldrig kunna leda tillbaka till admin-token. Stabil över omstarter,
# så redan utskickade länkar fortsätter gälla.
_mail_secret_env = os.environ.get("MATJAKT_MAIL_SECRET", "").strip()
MAIL_SECRET = _mail_secret_env or (
    hmac.new(ADMIN_TOKEN.encode("utf-8"), b"matjakt-mail-secret", hashlib.sha256).hexdigest()
    if ADMIN_TOKEN else "")
# Den publika adressen till API:t, för länkar i mejl (avprenumeration).
PUBLIC_API_URL = (os.environ.get("MATJAKT_PUBLIC_API_URL") or os.environ.get("MATJAKT_API_URL")
                  or f"http://{HOST}:{PORT}/api").rstrip("/")
AXFOOD_STORE_LIST_URL = {"Willys": "https://www.willys.se/axfood/rest/v1/store", "Hemköp": "https://www.hemkop.se/axfood/rest/v1/store"}
STORE_LIST_CACHE_TTL_SECONDS = 86400
ICA_STORE_LIST_TTL_SECONDS = 3600
COOP_STORE_SEARCH_TTL_SECONDS = 86400
# How long a CLIENT may reuse a store list. Deliberately short and unrelated
# to the server-side cache above it: the payload is tiny, and a stale list is
# a user standing outside a shop that is not there.
# Whether X-Forwarded-For may be believed. True only when a trusted proxy
# sits in front of us and overwrites it (Render does); false by default so a
# directly-exposed instance cannot be fooled about who is calling.
TRUST_PROXY_HEADERS = str(os.environ.get("MATJAKT_TRUST_PROXY", "")).strip().lower() in {"1", "true", "yes", "on"}
# Hur många led i X-Forwarded-For som är VÅRA proxies, räknat bakifrån.
# Render har ett; en CDN framför gör det två. Se services/accounts/clientip.py.
TRUSTED_PROXY_HOPS = clientip.trusted_hops()

STORE_LIST_RESPONSE_CACHE_SECONDS = 900

NEARBY_STORE_LIMIT = 12
NEARBY_STORE_RADIUS_KM = 60
# Whole-result cache for nearby_stores() itself (see its docstring) - a
# successful list is cached as long as a store list normally would be;
# an empty result gets a much shorter TTL so a transient Primat/geocode
# hiccup doesn't lock a postcode out of any stores for a full day.
NEARBY_STORES_TTL_SECONDS = STORE_LIST_CACHE_TTL_SECONDS
NEARBY_STORES_EMPTY_TTL_SECONDS = 300

STORE_CONFIG = {
    "Willys": {
        "search_url": "https://www.willys.se/sok?q={query}",
        "base_url": "https://www.willys.se",
        "product_selector": '[data-testid="product"]',
    },
    "Hemköp": {
        "search_url": "https://www.hemkop.se/sok?q={query}",
        "base_url": "https://www.hemkop.se",
        "product_selector": '[data-testid="product-container"]',
    },
    # ICA/Coop selectors below are best-effort guesses - verify against the
    # live site with DevTools before relying on them in production.
    # ICA is handled separately in parse_ica_products/resolve_ica_store - it has
    # no search results at all until a store is picked for a postnummer, so it
    # doesn't fit the generic search_url/product_selector shape used here.
    "ICA": {},
    # Verified live on 2026-08-27: coop.se has no stable data-testid, but every
    # product card has a direct-child link to /handla/varor/... which is stable.
    "Coop": {
        "search_url": "https://www.coop.se/handla/sok/?q={query}",
        "base_url": "https://www.coop.se",
        "product_selector": 'div:has(> a[href*="/handla/varor/"])',
    },
}
DEFAULT_ZIP = "11122"
_primat_store_scope_lock = threading.Lock()
_primat_circuit_open_until = 0.0
PANTRY_RECIPE_CACHE = {}
# One lock per (chain, query, cache_zip) so two concurrent requests for the
# SAME uncached item (two different users searching "Kycklingfilé" for the
# same chain/zip at the same moment, or one user's own several devices)
# never both hit Primat/scrape it at once - the second just waits, then
# reads what the first one cached, exactly the "flera samtidiga anrok får
# inte hämta samma uppgift parallellt" requirement. Same double-checked-
# locking shape as _primat_store_scope_lock below, generalized to a lock per
# key instead of one global lock, since product queries are far higher
# cardinality than zip codes.
_product_fetch_locks = {}
_product_fetch_locks_guard = threading.Lock()


def _lock_for_product_key(key):
    with _product_fetch_locks_guard:
        lock = _product_fetch_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _product_fetch_locks[key] = lock
        return lock
_scrape_executor = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_CONCURRENT_SCRAPES, thread_name_prefix="playwright-worker")
_thread_browser = threading.local()
BROWSER_MAX_REQUESTS = 4


def get_shared_browser():
    """Launching headless Chromium costs 1-3s on its own, before any navigation -
    every scrape endpoint used to pay that on EVERY request (launch a fresh
    browser, use it once, close it), which is why a chain of small batched
    requests could take longer than a client-side timeout even though each one
    eventually succeeded. Playwright's sync API binds its greenlet dispatcher to
    the thread that called sync_playwright().start(), so a browser can only ever
    be driven from that same OS thread - it can't be launched on one thread and
    then used from another (ThreadingHTTPServer's per-request threads). So
    "shared" here means shared across every job that lands on the same
    _scrape_executor worker thread: each of its fixed pool of threads lazily
    launches its own Chromium once and keeps it for the life of the server,
    instead of paying the launch cost on every request. Callers get their own
    page per job for isolation and just close the page (not the browser) when
    done. This must only be called from inside a function passed to
    run_on_scrape_thread, never directly from a request-handling thread. If the
    thread's browser has died (crash, OOM), it's relaunched on the next call.

    Also force-relaunches after BROWSER_MAX_REQUESTS regardless of health -
    measured directly against production: a long run of consecutive real page
    loads on the same browser process visibly slows down and starts failing
    more (a 10-item week went from consistently succeeding on isolated
    single-item requests to only 2/10 succeeding back to back), on a host
    with just 512MB of RAM to work with. Deliberately low (4, not 10 or more):
    a typical shopping week is itself ~10 items, and the whole point is for a
    week-sized run to actually get recycled partway through instead of aging
    on one browser the entire time - a threshold at or above a typical batch
    size would never trigger during the run it's meant to help. Periodically
    starting clean is cheap (the 1-3s relaunch cost this function exists to
    avoid paying per-request) compared to the alternative of degrading for the
    rest of the process's life."""
    browser = getattr(_thread_browser, "browser", None)
    if browser is not None and (not browser.is_connected() or _thread_browser.request_count >= BROWSER_MAX_REQUESTS):
        try:
            browser.close()
        except Exception:
            pass
        _thread_browser.browser = None
    if getattr(_thread_browser, "browser", None) is None:
        if getattr(_thread_browser, "playwright", None) is None:
            _thread_browser.playwright = sync_playwright().start()
        _thread_browser.browser = _thread_browser.playwright.chromium.launch(headless=True)
        _thread_browser.request_count = 0
    _thread_browser.request_count += 1
    return _thread_browser.browser


def new_scrape_page():
    """A fresh page from the shared browser, with a short default action
    timeout. Without this, any Playwright call that waits for an element
    (inner_text, get_attribute, etc.) falls back to Playwright's own 30s
    default - and a page can make dozens of such calls per scrape (parse_products
    loops over up to 80 product cards), so worst case adds up to minutes rather
    than the ~25s SCRAPE_TASK_TIMEOUT_SECONDS is meant to bound things to."""
    page = get_shared_browser().new_page(locale="sv-SE")
    page.set_default_timeout(12000)
    return page


SCRAPE_TASK_TIMEOUT_SECONDS = 30


def run_on_scrape_thread(fn):
    """Runs fn on one of the dedicated Playwright worker threads and blocks the
    caller for the result - see get_shared_browser for why Playwright calls can't
    happen on an arbitrary request-handling thread. Also bounds how many scrapes
    run at once, since the executor has a fixed-size pool (MATJAKT_MAX_SCRAPES).

    A worker thread that hangs inside a blocking Playwright/OS call (a stalled
    navigation, a browser process that died mid-call) can't be interrupted -
    Python threads can't be killed from outside. Without a bound here, a single
    such hang permanently wedges every future scrape behind it forever, since
    with MATJAKT_MAX_SCRAPES=1 (the production setting) there's no other worker
    to pick up new requests - this happened for real: one stuck request took
    down the entire /api/products* surface until the process was restarted. So
    a call that runs past the timeout replaces the whole executor with a fresh
    one - the wedged thread is abandoned (it keeps running in the background,
    but nothing waits on it anymore) and every request after this one gets a
    brand new worker instead of queuing behind a dead one. 30s (just under the
    frontend's 35s per-item fetch timeout) so the server gives up at roughly
    the same point the client already would have - measured against the real
    production host: Willys scrapes in ~9-10s, but Coop alone can take
    18-25s even with nothing else competing for the CPU, so anything much
    tighter than this cuts off Coop specifically before it has a real chance
    to finish."""
    global _scrape_executor
    future = _scrape_executor.submit(fn)
    try:
        return future.result(timeout=SCRAPE_TASK_TIMEOUT_SECONDS)
    except concurrent.futures.TimeoutError:
        logger.error("Scrape task exceeded %ss - replacing the worker pool so future requests aren't wedged behind it", SCRAPE_TASK_TIMEOUT_SECONDS)
        stale_executor = _scrape_executor
        _scrape_executor = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_CONCURRENT_SCRAPES, thread_name_prefix="playwright-worker")
        # The wedged thread's browser can only ever be closed from that same
        # thread (Playwright's sync API isn't safe to touch cross-thread -
        # see get_shared_browser). Queuing the close behind the stuck job is
        # a best-effort, not a guarantee (a truly-forever-hung call means
        # this never runs), but without it every timeout permanently leaked
        # one more live Chromium process for the rest of the server's
        # lifetime - on a memory-constrained host that quietly defeats
        # MAX_CONCURRENT_SCRAPES over time even though it's meant to be a
        # hard ceiling.
        try:
            stale_executor.submit(_close_thread_browser)
        except RuntimeError:
            pass
        stale_executor.shutdown(wait=False)
        raise
# Extern receptkälla (TheMealDB): engelska recept med översatta ingredienser,
# tomt svar för svenska sökord. Matjakts egen receptbank är den enda sanningen
# för användarna; den externa källan är avstängd tills den medvetet slås på.
EXTERNAL_RECIPES_ENABLED = os.environ.get("MATJAKT_EXTERNAL_RECIPES", "").strip().lower() in {"1", "true", "yes", "on"}
RECIPE_SERVICE = RecipeService([TheMealDbProvider()] if EXTERNAL_RECIPES_ENABLED else [])
FRONTEND_DIR = Path(__file__).resolve().parents[1] / "frontend"
# Where the persisted stores live. Overridable so a TEST RUN never touches
# the real files: the suite calls KV_CACHE.clear() (documented "test-only")
# nine times, which against the real database wipes every cached geocode,
# store list, campaign and product image the machine had. On a developer's
# machine that just made the app slow for a while; pointed at a deployed data
# directory it would throw away real cached state on every CI run.
DATA_DIR = Path(os.environ.get("MATJAKT_DATA_DIR") or (Path(__file__).resolve().parent / "data"))
# En testkörning som importerar api_server utan att först ha pekat
# MATJAKT_DATA_DIR på en tempkatalog stoppas här, innan katalogen skapas
# och innan matjakt.db/prices.db öppnas nedan - se services/data_guard.py.
from services.data_guard import guard_database_path, test_mode_active  # noqa: E402
guard_database_path(DATA_DIR, purpose="datakatalogen")
# Räknarna överlever omstart och delas av processer på samma disk.
ratelimit.configure(DATA_DIR / "ratelimit.db")
DATA_DIR.mkdir(parents=True, exist_ok=True)

def _free_chain_for(week_result: dict) -> str | None:
    """The one chain Free sees in full: the cheapest QUALIFIED one.

    The comparison's own verdict when it has one; otherwise the comparable
    chain with the lowest real total; otherwise the best-covered chain. All
    decided from real computed results - never invented."""
    comparison = week_result.get("comparison") or {}
    if comparison.get("cheapestChain"):
        return comparison["cheapestChain"]
    results = week_result.get("results") or []
    comparable = [r for r in results if r.get("comparable") and r.get("realPriceItems")]
    pool = comparable or [r for r in results if r.get("realPriceItems")]
    if not pool:
        return None
    return min(pool, key=lambda r: r["totalCheckoutCost"])["chain"]


def mask_pricing_for_free(week_result: dict) -> dict:
    """Free's view of the week pricing: full truth for the cheapest
    qualified chain, honest silhouettes of the rest.

    Locked chains keep their name and whether they qualified, lose their
    numbers and items. The comparison keeps the REAL price spread as a
    single figure ("prices differ by up to X kr") so Free learns the value
    of Premium without the per-chain totals - computed, never invented."""
    free_chain = _free_chain_for(week_result)
    results = week_result.get("results") or []
    priced = [r for r in results if r.get("realPriceItems")]
    spread = None
    comparable = [r for r in priced if r.get("comparable")]
    if len(comparable) >= 2:
        totals = [r["totalCheckoutCost"] for r in comparable]
        spread = round(max(totals) - min(totals), 2)

    masked_results = []
    for r in results:
        if r["chain"] == free_chain:
            entry = dict(r)
            entry["free"] = True
            masked_results.append(entry)
        else:
            masked_results.append({
                "chain": r["chain"],
                "locked": True,
                "comparable": r.get("comparable", False),
                "hasData": bool(r.get("realPriceItems")),
            })
    comparison = dict(week_result.get("comparison") or {})
    # Free ser ATT det skiljer, inte VAD varje butik kostar.
    masked_comparison = {
        "cheapestChain": comparison.get("cheapestChain"),
        "reason": comparison.get("reason"),
        "locked": True,
        "priceSpread": spread,
    }
    return {"results": masked_results, "comparison": masked_comparison,
            "freeChain": free_chain}


def storage_info(detail: bool = False) -> dict:
    """Whether DATA_DIR is actually on a mounted disk - PROVEN, not assumed.

    Exists because production lost a completed 10 837-product import on a
    deploy: render.yaml declares a disk, but that block only applies to
    Blueprint-managed services, and this service was created by hand in the
    dashboard. The lesson is that a setting is not evidence - so this reads
    the filesystem itself. A mounted disk is a separate device, which means
    st_dev differs between the data directory and its parent. That check
    cannot be faked by configuration.

    The boolean is public (via /api/grocery/status): it reveals nothing
    sensitive and lets an outside check confirm persistence after every
    deploy. Paths, file sizes and mount details stay behind the admin
    token."""
    # The docstring's promise, enforced: the PUBLIC shape is the boolean
    # alone. The internal path was leaking here despite it - a server's
    # filesystem layout is reconnaissance data, not status.
    info = {}
    try:
        info["mounted"] = os.stat(DATA_DIR).st_dev != os.stat(DATA_DIR.parent).st_dev
    except OSError:
        info["mounted"] = False
    if not detail:
        return info
    info["dataDir"] = str(DATA_DIR)
    databases = {}
    for path in sorted(DATA_DIR.glob("*.db")):
        try:
            databases[path.name] = path.stat().st_size
        except OSError:
            pass
    info["databases"] = databases
    # Which mounts actually cover the data directory - answers "the disk IS
    # mounted, just at the wrong path" directly instead of leaving it to
    # guesswork.
    mounts = []
    try:
        with open("/proc/mounts", encoding="utf-8") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) >= 2 and parts[1] != "/" and str(DATA_DIR).startswith(parts[1]):
                    mounts.append({"device": parts[0], "mountPoint": parts[1],
                                   "fsType": parts[2] if len(parts) > 2 else ""})
    except OSError:
        pass  # not Linux - local dev on Windows has no /proc
    info["mounts"] = mounts
    return info


# Named so the "everything is on the same disk" invariant is checkable - one
# database persisting while another does not is not persistence, and that is
# the kind of thing you want a test to catch rather than a user.
ACCOUNT_STORE_PATH = DATA_DIR / "matjakt.db"
PRICE_CACHE_PATH = DATA_DIR / "prices.db"

ACCOUNT_STORE = AccountStore(ACCOUNT_STORE_PATH)
# Hushållet delar SQLite-fil med kontona (household_members refererar users)
# men har egen anslutning och eget schema - se services/household/store.py.
HOUSEHOLD_STORE = HouseholdStore(ACCOUNT_STORE_PATH)
NOTIFICATION_STORE = NotificationStore(ACCOUNT_STORE_PATH)
PRICE_CACHE = PriceCacheStore(PRICE_CACHE_PATH)
# Same SQLite file/connection as PRICE_CACHE (see KeyValueCacheStore's
# docstring) - campaigns, geocoding, store lists and Primat/OFF lookups used
# to live only in plain process-memory dicts, which reset to empty on every
# deploy/restart. Persisting them here is what actually makes "senast
# uppdaterad" survive a deploy.
KV_CACHE = KeyValueCacheStore(PRICE_CACHE.connection, lock=PRICE_CACHE.lock)
# Produktmätningen bor i KONTOdatabasen (samma anslutning som ACCOUNT_STORE)
# så tratten kan joina users. De gamla räknarna låg i KV_CACHE, som rensar
# allt äldre än sju dagar - flytten nedan räddar det som finns kvar där och
# är ofarlig att köra vid varje uppstart (skriver bara dagar som saknas).
ANALYTICS = AnalyticsStore(ACCOUNT_STORE.connection, lock=ACCOUNT_STORE.lock)
# J3: sparhistoriken bor i KONTOdatabasen, samma anslutning och samma lås
# som ovan. Före J3 fanns den bara i webbläsarens localStorage - alltså borta
# vid varje telefonbyte. "Du sparade 1 340 kr i september" går inte att säga
# om siffran försvinner med en rensad cache.
SAVINGS = SavingsStore(ACCOUNT_STORE.connection, lock=ACCOUNT_STORE.lock)
ANALYTICS.import_legacy_counters(lambda event, day: KV_CACHE.get("analytics", f"{event}:{day}")[0])
# H5: premium-koder som rader med gränser. Samma anslutning och lås som
# kontona - koderna hänger ihop med users och ska säkerhetskopieras med dem.
PREMIUM_CODES = PremiumCodeStore(ACCOUNT_STORE.connection, lock=ACCOUNT_STORE.lock)


def seed_env_premium_code() -> None:
    """Lyfter in MATJAKT_PREMIUM_CODE i koddatabasen, med tak och utgång.

    Körs vid varje uppstart och är ofarlig att köra om: raden skrivs över med
    aktuella gränser, men RÄKNAREN behålls (se PremiumCodeStore.create). Byter
    Adam env-variabeln slutar den gamla koden fungera vid nästa inlösen - och
    det var precis det som inte gick förut."""
    if not PREMIUM_CODE:
        return
    try:
        PREMIUM_CODES.create(label="env", grant_days=PREMIUM_CODE_DAYS,
                             max_uses=PREMIUM_CODE_MAX_USES, code=PREMIUM_CODE)
    except Exception:
        logger.exception("Kunde inte lägga in MATJAKT_PREMIUM_CODE i koddatabasen")


seed_env_premium_code()
# P02c: Apple In-App Purchase. Av tills MATJAKT_APPLE_IAP=1 - då finns
# notismottagaren och appens köpanmälan (services/billing/apple.py). Ingen
# hemlighet: verifieringen bygger på Apples publika rot. Notistabellen delar
# anslutning och lås med kontona, som koderna gör - markeringen av ett
# notificationUUID och tillståndsändringen ska ligga i samma transaktion.
APPLE_IAP = billing_apple.AppleIapConfig.from_env(os.environ)
APPLE_NOTIFICATIONS = billing_apple.AppleNotificationStore(ACCOUNT_STORE.connection, lock=ACCOUNT_STORE.lock)
if APPLE_IAP.enabled:
    logger.info("Apple IAP är PÅ (sandbox %s, Apple ID %s)",
                "godtas" if APPLE_IAP.accept_sandbox else "ignoreras",
                "satt" if APPLE_IAP.app_apple_id else "inte satt - appAppleId prövas inte")
MAIL_LOG = mailings.MailingStore(ACCOUNT_STORE.connection, lock=ACCOUNT_STORE.lock)
# J5: livscykeln efter köpet. Lagret, mejlvägen och uppsägningen skickas in
# som funktioner, så hela dunning-logiken går att pröva mot en lista i minnet
# i stället för mot Stripe och en SMTP-server.
#
# Dunning-mejlet är TRANSAKTIONELLT: det går ut oavsett MATJAKT_MAILINGS_ENABLED
# och oavsett marknadsföringssamtycke, precis som verifierings- och
# lösenordsmejlen. Ett besked om att kundens egen betalning inte gick igenom
# är inte reklam - och att tiga om den är att säga upp kunden åt henne.
DUNNING = billing_dunning.Dunning(
    ACCOUNT_STORE,
    send_mail=lambda to, subject, text, html: send_email_async(MAIL_CONFIG, to, subject, text, html),
    cancel_subscription=lambda sub: cancel_subscription(STRIPE_SECRET_KEY, sub),
    render_dunning=mailings.render_dunning,
    render_renewal=mailings.render_fornyelse,
    app_url=APP_URL,
    # Portalen kräver en session; länken i mejlet tar kunden till appen, som
    # öppnar portalen åt henne. En rå portal-URL hade varit utgången när
    # mejlet lästes.
    billing_url=f"{APP_URL}/?billing=portal",
    mail_log=MAIL_LOG, metrics=METRICS)
# H1: SÖNDAGSNOTISEN. Prenumerationerna bor i kontodatabasen (samma
# anslutning som ACCOUNT_STORE) för att mottagarfrågan behöver synced_state -
# notisen ska bära ANVÄNDARENS egna tal, inte påhittade. Samtycket läses ur
# NOTIFICATION_STORE:s notification_prefs; inget andra system bredvid.
#
# Utan MATJAKT_VAPID_PUBLIC_KEY/_PRIVATE_KEY skickas ingenting och allt annat
# fungerar oförändrat - avsändaren svarar med ett blocked_reason i stället
# för att kasta. Nycklarna sätts i Renders dashboard; den privata halvan får
# aldrig finnas i repot (CLAUDE.md, förbud 3 och 4).
PUSH_STORE = PushStore(ACCOUNT_STORE.connection, lock=ACCOUNT_STORE.lock)
WEB_PUSH = WebPushSender.from_env()
WEEKLY_PUSH = WeeklyPushScheduler(PUSH_STORE, WEB_PUSH, NOTIFICATION_STORE, app_url=APP_URL)
MAILINGS = mailings.MailingScheduler(
    MAIL_LOG,
    lambda to, subject, text, body_html, unsub: send_email(MAIL_CONFIG, to, subject, text, body_html, unsub),
    lambda: grocery_api.campaign_deals(per_chain=mailings.DEALS_PER_CHAIN).get("deals", {}),
    api_base=PUBLIC_API_URL, app_url=APP_URL, secret=MAIL_SECRET, enabled=MAILINGS_ENABLED,
    mail_configured=lambda: mail_is_configured(MAIL_CONFIG), released_chains=grocery_api.RELEASED_CHAINS,
    # I4: låt fynden välja menyn. Receptbanken med bara ingrediensNAMNEN -
    # det är allt matchningen behöver - så Kampanjtorget kan visa middagar
    # byggda på veckans reor och inte bara en lista med rabatter.
    # M1: week_candidates() i stället för hela banken - "middagar byggda på
    # veckans reor" ska vara middagar, och ett fynd på risgryn får inte
    # föreslå gröt till torsdag.
    recipes_provider=lambda: [
        {"name": recipe.get("name"), "slug": recipe.get("slug"),
         "ingredients": recipe.get("ingredientNames") or []}
        for recipe in recipes_api.week_candidates()])


def insights_payload() -> dict:
    """Kontrollrummets svar (GET /api/admin/insights): tratten per
    registreringsvecka, händelserna dag för dag och fritextfeedbacken.
    Premium avgörs av kontotjänstens egen regel så tratten och /auth/me
    aldrig säger olika saker om samma konto."""
    funnel = ANALYTICS.funnel(
        premium_of=lambda row: AccountStore._to_public(row)["premium"],
        premium_source_of=lambda row: AccountStore._to_public(row)["premiumSource"])
    events = ANALYTICS.daily_events(14)
    return {
        "tratt": funnel,
        # I7: de fem talen, färdigräknade med sina nämnare. Kontrollrummet
        # ska inte behöva räkna procent själv - två ställen som räknar samma
        # andel blir förr eller senare två olika andelar.
        "veckansTal": ANALYTICS.veckans_tal(
            premium_of=lambda row: AccountStore._to_public(row)["premium"],
            premium_source_of=lambda row: AccountStore._to_public(row)["premiumSource"]),
        "handelser": events,
        # Gamla fältet från /testresultat: totalsumma per händelse.
        "events14Dagar": {event: entry["total"] for event, entry in events["events"].items()},
        "feedback": ACCOUNT_STORE.list_feedback(),
        "utskick": MAILINGS.status(),
        # J5: senaste avstämningen mot Stripe. `divergenceCount` > 0 betyder
        # konton med Premium utan levande prenumeration - listan hämtas med
        # GET /api/admin/subscription-audit.
        "fakturering": dict(BILLING_WATCH),
        "veckonotis": WEEKLY_PUSH.status(),
        # H5: koderna och hänvisningarna - hur många som delats ut, hur många
        # som lösts in och hur många belöningar som faktiskt betalats.
        "koder": PREMIUM_CODES.summary(),
    }

# ---------------------------------------------------------------------------
# PRISAUDITEN SOM DRIFTSFAKTA. Releasegaten för prisdelen är auditen mot
# DEN HÄR miljöns riktiga data (alla recept x ingredienser x släppta kedjor,
# ~30-90 s). Den kördes bara på begäran med admin-token; nu körs den i
# bakgrunden vid serverstart och efter varje lyckad import, och en
# summering - bara siffror, inga produktnamn - visas i /api/health så att
# "är prisdelen releaseklar?" kan besvaras utan hemligheter.
# ---------------------------------------------------------------------------
PRICING_AUDIT_STATE = {"running": False, "pending": None}
_PRICING_AUDIT_LOCK = threading.Lock()
# Under den här täckningen per kedja är auditen RÖD: en kedja vars priser
# till stor del saknas kan inte kallas kontrollerad. Helt utan träffar =
# INGEN DATA (ett tomt prisregister får aldrig ett grönt kvitto).
PRICING_AUDIT_MIN_COVERAGE_PERCENT = 90.0
# Vänta in kallstarten (receptprissättning, förvärmning, första kunderna)
# innan auditen tar CPU. 0 i tester.
PRICING_AUDIT_START_DELAY_SECONDS = float(os.environ.get("MATJAKT_PRICING_AUDIT_DELAY", "120") or 0)


def pricing_audit_summary():
    """Senaste auditen i den här miljön, eller None om ingen körts än."""
    stored, _ = KV_CACHE.get("pricing_audit", "latest")
    return stored


def _pricing_audit_gate(result: dict) -> tuple[str, dict]:
    """Auditens egna farliga kategorier + TÄCKNING. Returnerar (gate,
    täckning per kedja). 'saknade' ingår inte i auditens eget gate-uttryck
    (det mäter fel pris, inte avsaknad av pris) - därför vägs den här."""
    checks = int(result.get("kontroller") or 0)
    missing = int((result.get("flaggor") or {}).get("saknade") or 0)
    per_chain = {}
    for chain, row in (result.get("perKedja") or {}).items():
        n, m = int(row.get("kontroller") or 0), int(row.get("saknade") or 0)
        per_chain[chain] = {"kontroller": n, "saknade": m,
                            "tackningProcent": round(100.0 * (n - m) / n, 1) if n else 0.0}
    if checks == 0 or missing >= checks:
        return "INGEN DATA", per_chain
    if any(row["kontroller"] and row["saknade"] >= row["kontroller"] for row in per_chain.values()):
        return "INGEN DATA", per_chain
    if result.get("gate") != "GRÖN":
        return "RÖD", per_chain
    coverage = 100.0 * (checks - missing) / checks
    if coverage < PRICING_AUDIT_MIN_COVERAGE_PERCENT or any(
            row["kontroller"] and row["tackningProcent"] < PRICING_AUDIT_MIN_COVERAGE_PERCENT
            for row in per_chain.values()):
        return "RÖD", per_chain
    return "GRÖN", per_chain


def _store_pricing_audit_summary(result: dict, reason: str, started: float) -> dict:
    """Siffror ur audit-resultatet - exemplen (produktnamn) stannar hos
    admin-vägen. Bär också vilken commit som körde auditen, så health kan
    visa om siffrorna gäller den körande deployen."""
    checks = int(result.get("kontroller") or 0)
    missing = int((result.get("flaggor") or {}).get("saknade") or 0)
    gate, per_chain = _pricing_audit_gate(result)
    summary = {"gate": gate, "kontroller": checks, "saknade": missing,
               "tackningProcent": round(100.0 * (checks - missing) / checks, 1) if checks else 0.0,
               "recept": result.get("recept"), "kedjor": result.get("kedjor"),
               "perKedja": per_chain, "flaggor": result.get("flaggor"),
               "estimatPerIngrediens": result.get("estimatPerIngrediens") or {},
               "ranAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "durationSeconds": round(time.time() - started, 1), "reason": reason,
               "commit": (os.environ.get("RENDER_GIT_COMMIT") or "")[:12] or None}
    KV_CACHE.set("pricing_audit", "latest", summary)
    if gate == "RÖD":
        METRICS.incr("pricing_audit_red")
        logger.warning("Prisaudit RÖD (%s): %s", reason, summary["flaggor"])
    else:
        logger.info("Prisaudit %s (%s): %d kontroller", gate, reason, checks)
    return summary


def run_pricing_audit_in_background(reason: str = "", delay_seconds: float | None = None) -> bool:
    """Startar auditen i en tråd. Pågår en redan köas begäran (senaste
    skälet vinner) och körs direkt efteråt - nattens tre importer ger alltså
    en audit som sett alla tre kedjornas nya priser, aldrig en tyst
    överhoppad. Returnerar False när begäran köades."""
    with _PRICING_AUDIT_LOCK:
        if PRICING_AUDIT_STATE["running"]:
            pending = PRICING_AUDIT_STATE.get("pending")
            PRICING_AUDIT_STATE["pending"] = f"{pending}+{reason}" if pending else reason
            return False
        PRICING_AUDIT_STATE["running"] = True
        PRICING_AUDIT_STATE["pending"] = None
    wait = PRICING_AUDIT_START_DELAY_SECONDS if delay_seconds is None else delay_seconds

    def work():
        from services.grocery.audit import run_pricing_audit
        try:
            if wait:
                time.sleep(wait)
            started = time.time()
            db = grocery_api.open_store()
            rs = recipes_api.open_store()
            try:
                chains = [c for c in grocery_api.RELEASED_CHAINS if c in grocery_api.PROVIDER_STATUS]
                result = run_pricing_audit(db, rs, chains)
            finally:
                db.close()
                rs.close()
            _store_pricing_audit_summary(result, reason, started)
        except Exception:
            logger.exception("Prisauditen misslyckades (%s)", reason)
            METRICS.incr("pricing_audit_failed")
            try:
                # Ett tydligt värde - inte None - så "gate != RÖD" aldrig
                # läser en havererad audit som godkänd.
                KV_CACHE.set("pricing_audit", "latest", {
                    "gate": "FEL", "error": "audit_failed", "kontroller": 0, "reason": reason,
                    "ranAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "commit": (os.environ.get("RENDER_GIT_COMMIT") or "")[:12] or None})
            except Exception:
                logger.exception("Kunde inte spara auditens felstatus")
        finally:
            with _PRICING_AUDIT_LOCK:
                PRICING_AUDIT_STATE["running"] = False
                pending = PRICING_AUDIT_STATE.get("pending")
                PRICING_AUDIT_STATE["pending"] = None
            if pending:
                run_pricing_audit_in_background(pending, delay_seconds=0)

    threading.Thread(target=work, name="pricing-audit", daemon=True).start()
    return True


# Efter varje lyckad import (nattjobben) är priserna nya - audita igen.
grocery_importer.AFTER_IMPORT_HOOKS.append(
    lambda chain, saved: run_pricing_audit_in_background(f"import {chain}"))


# Mejl som skickas MEDAN någon väntar på svaret gör svarstiden till ett
# orakel: fanns adressen tog det en SMTP-session längre. Skicka på egen tråd
# och svara direkt - lika snabbt för alla adresser.
_MAIL_WORKERS: set = set()


def send_email_async(*args, **kwargs) -> None:
    def worker():
        try:
            send_email(*args, **kwargs)
        except MailError:
            METRICS.incr("mail_send_failed")
            logger.exception("Kunde inte skicka mejl i bakgrunden")
        except Exception:
            logger.exception("Ohanterat fel när mejl skickades i bakgrunden")
        finally:
            _MAIL_WORKERS.discard(thread)
    thread = threading.Thread(target=worker, name="matjakt-mail", daemon=True)
    _MAIL_WORKERS.add(thread)
    thread.start()


BILLING_WATCH = {"running": False, "lastRun": None, "divergenceCount": None,
                 "remindersSent": 0, "error": None}


def run_billing_watch_once() -> dict:
    """Ett varv av J5:s efterköpsvakt: avstämning mot Stripe, och
    årspåminnelserna.

    Båda halvorna är säkerhetsnät. Avstämningen hittar det webhooken aldrig
    fick se; påminnelsen hindrar den chargeback som följer av en oväntad
    dragning på 399 kr. Ingen av dem får kunna stoppa servern, så allt är
    inringat och resultatet läggs i BILLING_WATCH för /api/health."""
    BILLING_WATCH["lastRun"] = datetime.now(timezone.utc).isoformat()
    BILLING_WATCH["error"] = None
    try:
        BILLING_WATCH["remindersSent"] = DUNNING.send_renewal_reminders()
    except Exception as error:
        BILLING_WATCH["error"] = str(error)[:200]
        logger.exception("Förnyelsepåminnelserna kunde inte skickas")
    if not STRIPE_SECRET_KEY:
        BILLING_WATCH["divergenceCount"] = None
        return dict(BILLING_WATCH)
    try:
        report = billing_dunning.reconcile(
            ACCOUNT_STORE, lambda sub: fetch_stripe_subscription(STRIPE_SECRET_KEY, sub))
        BILLING_WATCH["divergenceCount"] = report["divergenceCount"]
        if report["divergenceCount"]:
            # LOGG + MÄTETAL, inte ett mejl per varv: avvikelsen är kvar
            # nästa timme också, och ett larm som kommer varje timme läses
            # snart inte alls. GET /api/admin/subscription-audit har listan.
            METRICS.incr("stripe_subscription_divergence")
            logger.error("Avstämning: %s konton har Premium utan levande prenumeration hos "
                         "Stripe. GET /api/admin/subscription-audit listar dem.",
                         report["divergenceCount"])
    except Exception as error:
        BILLING_WATCH["error"] = str(error)[:200]
        logger.exception("Avstämningen mot Stripe misslyckades")
    return dict(BILLING_WATCH)


def start_billing_watch() -> None:
    if BILLING_WATCH["running"] or test_mode_active():
        return
    BILLING_WATCH["running"] = True

    def loop():
        while True:
            try:
                run_billing_watch_once()
            except Exception:
                logger.exception("Faktureringsvakten föll")
            time.sleep(billing_dunning.WATCH_INTERVAL_SECONDS)

    threading.Thread(target=loop, name="matjakt-billing-watch", daemon=True).start()


def join_mail_workers(timeout: float = 5.0) -> None:
    """Väntar in pågående mejltrådar. För tester och nedstängning - aldrig i
    en begäran (då vore timingen tillbaka)."""
    for thread in list(_MAIL_WORKERS):
        thread.join(timeout=timeout)


def _admin_alert_domain():
    """Domänen ur larmmottagaren, aldrig adressen. Räcker för att svara på
    "går larmen till rätt ställe?" utan att lägga en e-postadress i ett
    publikt health-svar."""
    address = grocery_alerts.admin_email()
    return address.rsplit("@", 1)[1].lower() if "@" in address else None


def _mail_from_domain():
    """Bara domänen ur avsändaradressen - räcker för att verifiera "rätt
    From-domän" i drift utan att visa adressen."""
    from email.utils import parseaddr
    address = parseaddr((MAIL_CONFIG.get("from_email") or "").strip())[1].strip("<> ")
    return address.rsplit("@", 1)[1].lower() if "@" in address else None


def clean_text(value):
    return re.sub(r"\s+", " ", value or "").strip()


# JÄMFÖRPRIS ÄR INTE VAD VARAN KOSTAR.
#
# "94,64 kr/kg" och "11,83 kr" står bredvid varandra på varje produktkort.
# Bara det senare är vad kunden betalar. Parsrarna tog tidigare första bästa
# tal följt av "kr", vilket gav rätt svar på Willys (som lägger förpacknings-
# priset först i DOM:en) och fel på Hemköp (som lägger jämförpriset först).
# Felet syntes i produktion: samma SEMPER-burk 125 g kostade 11,83 kr hos
# Willys och 111,60 kr hos Hemköp - och 111,60 × 0,125 = 13,95, alltså ett
# kilopris som presenterades som förpackningspris. Kvoten följde förpacknings-
# storleken (70 g gav 17×, 190 g gav 6×), vilket är signaturen för just det.
#
# Prisrevisionen fångar det inte: den granskar den nattimporterade databasen,
# inte livesökningen. Därför får spärren sitta i parsern, som är den enda
# punkt båda kedjorna passerar.
#
# "kr" mellan talet och snedstrecket är valfritt: Hemköp skriver "94,64 kr/kg"
# medan Willys delade format ger "94 64 kr/kg".
PER_UNIT_SUFFIX = re.compile(r"\s*(?:kr)?\s*/\s*(?:kg|hg|l|liter|kilo)\b", re.I)


def parse_price(text):
    """Förpackningspriset ur en text som också kan innehålla jämförpris.

    Går igenom alla träffar och hoppar över dem som följs av en enhets-
    markör, i stället för att ta den första och hoppas. Hittas bara
    jämförpriser blir svaret None - att gissa ett pris vore värre än att
    säga att vi inte vet, och anroparen hoppar över varan."""
    for match in re.finditer(r"(\d{1,4}(?:[.,]\d{1,2})?)\s*(?:kr|:-)", text, re.I):
        if PER_UNIT_SUFFIX.match(text, match.end()):
            continue
        return float(match.group(1).replace(",", "."))
    return None


def parse_willys_price(text):
    cleaned = clean_text(text)
    for match in re.finditer(r"(\d+)\s+(\d{2})", cleaned):
        if PER_UNIT_SUFFIX.match(cleaned, match.end()):
            continue
        return float(f"{match.group(1)}.{match.group(2)}")
    return parse_price(cleaned)


def geocode_postcode(zip_code):
    """Free, keyless Swedish postcode -> town/lat/lon lookup via zippopotam.us,
    so postcode-based distance works outside the Gävle demo data. Cached
    forever, persisted to disk since postal geography doesn't change day to
    day and this must survive restarts/deploys, not just this process's
    lifetime.

    Returns None on any failure (unknown postcode, network error, timeout) -
    never lets urlopen's exception escape. Found live: an invalid postcode
    makes zippopotam.us answer with a genuine HTTP 404, which urlopen raises
    as an uncaught HTTPError - that propagated all the way up through
    nearby_stores() to /api/stores's generic handler, which turned it into a
    502. A 502 is exactly what this app must never return for "we couldn't
    resolve this", per the same reasoning as stale_products - an honest
    empty/not-found result, not a server error, is what a bad or unlucky
    input should produce.

    HTTPS, inte HTTP. Postnumret är en personuppgift och det ligger i
    SÖKVÄGEN, inte i en kropp - över en okrypterad förbindelse är det
    läsbart för varje mellanled, och det syns dessutom i proxyloggar som
    aldrig loggar request-kroppar. Tjänsten svarar likadant på https
    (samma data, samma 404 för okänt postnummer), så det fanns aldrig
    något skäl till http; raden såg bara aldrig efter."""
    cached, updated_at = KV_CACHE.get("geocode", zip_code)
    if cached is not None and time.time() - updated_at < GEOCODE_CACHE_TTL_SECONDS:
        return cached
    request = Request(f"https://api.zippopotam.us/SE/{zip_code}", headers={"User-Agent": "Matjakt/1.0"})
    try:
        with urlopen(request, timeout=8) as response:
            data = json.load(response)
    except Exception:
        logger.exception("Geocode lookup failed for zip %s", zip_code)
        return None
    place = (data.get("places") or [None])[0]
    if not place:
        return None
    result = {"ort": place.get("place name", ""), "lat": float(place["latitude"]), "lon": float(place["longitude"])}
    KV_CACHE.set("geocode", zip_code, result)
    return result


def ica_stores_for_zip(zip_code):
    """ICA has no search results at all until a pickup/delivery store is chosen
    for a postnummer. Found via live network inspection: this JSON endpoint
    backs their own "Välj butik" widget, so it's the same data they use. Returns
    every store ICA offers for the zip (used both to pick one for product
    scraping and to list real nearby branches).

    Plain HTTP, no Playwright - verified live (2026-08-30) that this endpoint
    serves ordinary JSON with no browser/session/CAPTCHA requirement (unlike
    ICA's product SEARCH, which is genuinely blocked - see the "Kända
    begränsningar" note in README.md). Driving a whole Chromium instance just
    to fetch a JSON document was wasted memory on a host where that's scarce;
    this is the same urlopen pattern already used successfully for
    geocode_postcode/fetch_axfood_stores."""
    cached, updated_at = KV_CACHE.get("ica_stores", zip_code)
    if cached is not None:
        ttl = ICA_STORE_SUCCESS_TTL_SECONDS if cached["stores"] else ICA_STORE_FAILURE_TTL_SECONDS
        if time.time() - updated_at < ttl:
            return cached["stores"]
    request = Request(f"https://handla.ica.se/api/store/v1?zip={quote(zip_code)}&customerType=B2C", headers={"User-Agent": "Matjakt/1.0"})
    try:
        with urlopen(request, timeout=10) as response:
            data = json.load(response)
    except Exception:
        logger.exception("Failed to parse ICA store lookup response for zip %s", zip_code)
        data = {}
    stores = data.get("forPickupDelivery") or data.get("forHomeDelivery") or []
    KV_CACHE.set("ica_stores", zip_code, {"stores": stores})
    return stores


def resolve_ica_store(zip_code):
    stores = ica_stores_for_zip(zip_code)
    return stores[0] if stores else None


def haversine_km(lat1, lon1, lat2, lon2):
    earth_radius = 6371
    lat_delta, lon_delta = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(lat_delta / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(lon_delta / 2) ** 2
    return earth_radius * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def fetch_axfood_stores(chain):
    """Willys and Hemköp (both Axfood brands) expose their full national store
    list at this undocumented-but-public, unauthenticated REST endpoint - found
    via live network inspection of "Hitta butik". Cached for a day (persisted
    to disk, survives restarts) since store locations essentially never
    change."""
    cached, updated_at = KV_CACHE.get("store_list", chain)
    if cached is not None and time.time() - updated_at < STORE_LIST_CACHE_TTL_SECONDS:
        return cached
    request = Request(AXFOOD_STORE_LIST_URL[chain], headers={"User-Agent": "Matjakt/1.0"})
    with urlopen(request, timeout=15) as response:
        raw = json.load(response)
    stores = []
    for item in raw:
        point = item.get("geoPoint") or {}
        lat, lon = point.get("latitude"), point.get("longitude")
        name = item.get("name")
        if not name or not lat or not lon:
            continue
        stores.append({"kedja": chain, "namn": name, "lat": lat, "lon": lon, "ort": (item.get("address") or {}).get("town") or ""})
    KV_CACHE.set("store_list", chain, stores)
    return stores


def search_coop_stores(page, city):
    """Coop's store search needs a real browser session (their API sits behind
    an Azure APIM subscription key that's only attached by their own frontend
    JS), so - like ICA - this drives their real "Butiker" search and reads the
    same response their page renders from, instead of replicating the request."""
    cached, updated_at = KV_CACHE.get("coop_store_search", city)
    if cached is not None and time.time() - updated_at < COOP_STORE_SEARCH_TTL_SECONDS:
        return cached
    captured = {}

    def on_response(response):
        if "personalization/search/global" in response.url and response.request.method == "POST":
            try:
                captured["data"] = response.json()
            except Exception:
                pass

    page.on("response", on_response)
    try:
        page.goto("https://www.coop.se/butiker-erbjudanden/", wait_until="networkidle", timeout=20000)
        try:
            page.click("text=Acceptera alla cookies", timeout=3000)
        except Exception:
            pass
        box = page.locator('input[type="search"], input[type="text"]').first
        box.click(timeout=5000)
        box.fill(city)
        page.wait_for_timeout(400)
        box.press("Enter")
        page.wait_for_timeout(3000)
    except Exception:
        logger.exception("Coop store search interaction failed for %s", city)
    finally:
        page.remove_listener("response", on_response)
    data = captured.get("data") or {}
    items = ((data.get("storesResults") or {}).get("results") or {}).get("items") or []
    stores = []
    for item in items:
        lat, lon = item.get("latitude"), item.get("longitude")
        if not lat or not lon:
            continue
        stores.append({"kedja": "Coop", "namn": item.get("name") or "", "lat": lat, "lon": lon, "ort": item.get("city") or ""})
    KV_CACHE.set("coop_store_search", city, stores)
    return stores


def fetch_citygross_stores():
    """City Gross' own store list, via the provider that already knows how to
    read it (plain HTTP + coordinates, no browser).

    Added because /api/stores covered Willys, Hemköp, ICA and Coop but not
    City Gross - so a chain we hold real prices for could never be shown as a
    nearby store, and its shopping list was unreachable from the comparison.
    Cached for a day like the Axfood list; store locations barely change."""
    cached, updated_at = KV_CACHE.get("store_list", "City Gross")
    if cached is not None and time.time() - updated_at < STORE_LIST_CACHE_TTL_SECONDS:
        return cached
    stores = []
    try:
        from services.grocery.providers.citygross import CityGrossProvider
        for store in CityGrossProvider().get_stores():
            if store.latitude and store.longitude:
                stores.append({
                    "kedja": "City Gross",
                    "namn": store.name,
                    "lat": store.latitude,
                    "lon": store.longitude,
                    "ort": store.city or "",
                })
    except Exception:
        # A chain we cannot reach right now must not break the whole store
        # lookup - the other chains are still perfectly usable.
        logger.exception("Kunde inte hämta City Gross butikslista")
        return cached or []
    KV_CACHE.set("store_list", "City Gross", stores)
    return stores


def _limit_keeping_every_chain(stores, limit=None):
    """Caps the store list without letting one dense chain crowd out another.

    A plain distance sort truncated to 12 dropped City Gross entirely for
    Gävle: five Coop branches inside 2 km pushed out the only City Gross
    store at ~3 km - a chain Matjakt holds over ten thousand real prices for.
    Five branches of the same chain are not more useful to a shopper than one
    branch of a chain they could actually compare against.

    So: every chain gets its nearest branch first, then the remaining slots
    are filled by distance as before. Input must already be distance-sorted."""
    limit = NEARBY_STORE_LIMIT if limit is None else limit
    first_per_chain, rest, seen = [], [], set()
    for store in stores:
        chain = store.get("kedja")
        if chain in seen:
            rest.append(store)
        else:
            seen.add(chain)
            first_per_chain.append(store)
    kept = first_per_chain[:limit] + rest[:max(0, limit - len(first_per_chain))]
    return sorted(kept, key=lambda store: store["avstandKm"])


def _citygross_stores_or_empty():
    """One chain's store lookup must never be able to take down the others.

    fetch_citygross_stores() already swallows its own network errors, but the
    call sites guard it too: a chain being unreachable is a normal Tuesday,
    and losing Willys, Hemköp, ICA and Coop over it would turn a small outage
    into a total one."""
    try:
        return fetch_citygross_stores()
    except Exception:
        logger.exception("City Gross-butiksuppslag misslyckades")
        return []


def nearby_stores(zip_code):
    """Cached, single-flight wrapper around _compute_nearby_stores - see that
    function for the actual Primat/geocode/scrape logic. Added because
    /api/stores previously called the real computation on every single
    request with no result cache of its own (only its sub-lookups were
    individually cached) - with Primat's quota exhausted, that meant every
    request fell through to a real Coop scrape, which is exactly the kind of
    repeated Chromium usage that caused a real OOM kill on the production
    host (Render Events: "Ran out of memory (used over 512MB)", 2026-08-30).
    The per-zip lock (same _lock_for_product_key used for products) ensures
    concurrent requests for the same postcode share one fetch instead of each
    starting their own."""
    cached, updated_at = KV_CACHE.get("nearby_stores", zip_code)
    if cached is not None and time.time() - updated_at < (NEARBY_STORES_TTL_SECONDS if cached else NEARBY_STORES_EMPTY_TTL_SECONDS):
        return cached
    with _lock_for_product_key(("nearby_stores", zip_code)):
        cached, updated_at = KV_CACHE.get("nearby_stores", zip_code)
        if cached is not None and time.time() - updated_at < (NEARBY_STORES_TTL_SECONDS if cached else NEARBY_STORES_EMPTY_TTL_SECONDS):
            return cached
        result = _compute_nearby_stores(zip_code)
        KV_CACHE.set("nearby_stores", zip_code, result)
        return result


def _compute_nearby_stores(zip_code):
    # Primat's own store resolver first - a fast, ordinary HTTPS call that
    # already covers Willys/Coop/Hemköp/ICA with real distances, no
    # geocoding or scraping needed at all. Falls through to the existing
    # scrape-based approach only if Primat has nothing. Shares the same
    # circuit breaker as primat_store_scope/fetch_from_primat - see
    # _trip_primat_circuit for why a failure here shouldn't be retried
    # immediately either.
    primat_results = []
    if not _primat_circuit_is_open():
        try:
            primat_results = primat_nearby_stores(zip_code, api_key=PRIMAT_API_KEY or None)
        except PrimatError:
            logger.exception("Primat nearby-stores failed for zip %s", zip_code)
            _trip_primat_circuit()
    place = geocode_postcode(zip_code)

    if primat_results:
        nearby = [s for s in primat_results
                  if s["avstandKm"] is not None and s["avstandKm"] <= NEARBY_STORE_RADIUS_KM]
        # Primat resolves Willys/Coop/Hemköp/ICA but knows nothing about City
        # Gross, so returning here without it would permanently hide a chain
        # we hold real prices for.
        if place:
            for store in _citygross_stores_or_empty():
                distance = round(haversine_km(place["lat"], place["lon"], store["lat"], store["lon"]), 1)
                if distance <= NEARBY_STORE_RADIUS_KM:
                    nearby.append({**store, "avstandKm": distance, "primatKey": ""})
        return _limit_keeping_every_chain(sorted(nearby, key=lambda s: s["avstandKm"]))

    if not place:
        return []
    lat, lon = place["lat"], place["lon"]
    # Willys/Hemköp (plain HTTP, cached) and ICA (plain HTTP, cached - see
    # ica_stores_for_zip) never need a browser at all. Only Coop's store
    # search genuinely does (its API sits behind a key only its own frontend
    # JS attaches - see search_coop_stores), so a Chromium page is only
    # opened when Coop's own cache is actually cold, not on every lookup.
    candidates = [*fetch_axfood_stores("Willys"), *fetch_axfood_stores("Hemköp"),
                  *_citygross_stores_or_empty()]
    for store in ica_stores_for_zip(zip_code):
        s_lat, s_lon = store.get("latitude"), store.get("longitude")
        if s_lat and s_lon:
            candidates.append({"kedja": "ICA", "namn": store.get("name") or "", "lat": s_lat, "lon": s_lon, "ort": (store.get("address") or {}).get("city") or ""})

    coop_cached, coop_updated_at = KV_CACHE.get("coop_store_search", place["ort"])
    if coop_cached is not None and time.time() - coop_updated_at < COOP_STORE_SEARCH_TTL_SECONDS:
        candidates.extend(coop_cached)
    else:
        def _scrape_coop():
            page = new_scrape_page()
            try:
                return search_coop_stores(page, place["ort"])
            finally:
                page.close()
        try:
            candidates.extend(run_on_scrape_thread(_scrape_coop))
        except Exception:
            logger.exception("Failed to resolve Coop stores for %s", place["ort"])

    for store in candidates:
        store["avstandKm"] = round(haversine_km(lat, lon, store["lat"], store["lon"]), 1)
    nearby = sorted((s for s in candidates if s["avstandKm"] <= NEARBY_STORE_RADIUS_KM), key=lambda s: s["avstandKm"])
    return _limit_keeping_every_chain(nearby)


def parse_ica_products(page, query, zip_code):
    store = resolve_ica_store(zip_code)
    if not store:
        return []
    account_id = store["accountId"]
    base_url = f"https://handlaprivatkund.ica.se/stores/{account_id}"
    # A fresh page.goto() straight to "{base_url}/search?q=..." is silently
    # redirected away to the bare handlaprivatkund.ica.se domain (verified
    # live 2026-08-30, before and after this fix - reproduced with several
    # different queries and store ids) - this SPA doesn't support deep-
    # linking directly into /search on a cold load, even though that exact
    # URL works fine once reached by an in-app route change. The fix is to
    # load the store's base page first (that navigation is unaffected) and
    # then drive the real search box, matching what a user's browser
    # actually does - not a second goto(). The result page's own markup
    # (.product-card-container, [data-test="fop-price"] etc. below) is
    # completely unchanged from before; only how you reach it changed.
    page.goto(base_url, wait_until="domcontentloaded", timeout=30000)
    try:
        # A fresh session (no stored consent) shows a OneTrust cookie banner
        # that sits on top of the page and blocks every later click as
        # "intercepts pointer events" until dismissed - verified live
        # 2026-08-30 that this is what actually broke the submit-button click
        # below, not the click itself. #onetrust-accept-btn-handler is
        # OneTrust's own stable button id (not page-specific/guessed markup),
        # unlike a text match, which matched two different elements on this
        # page and clicked the wrong one. A session that already has consent
        # just skips this (button never appears).
        page.click("#onetrust-accept-btn-handler", timeout=4000)
        # The banner's own fade-out transition still intercepts clicks for a
        # moment after the accept click resolves - waiting for it to actually
        # leave the DOM (not just for the click itself) is what made this
        # reliable in testing, vs. clicks landing on the still-fading overlay.
        page.wait_for_selector("#onetrust-banner-sdk", state="hidden", timeout=5000)
    except Exception:
        pass
    search_input = page.locator("#search")
    try:
        search_input.wait_for(state="visible", timeout=3000)
    except Exception:
        # Mobile-width layouts collapse the search box behind a "hoppa till
        # sökning" skip-link that must be opened first (verified live
        # 2026-08-30) - desktop-width layouts show #search immediately and
        # never need this.
        skip_link = page.locator('a[href="#search"]').first
        if skip_link.count():
            skip_link.click()
        search_input.wait_for(state="visible", timeout=10000)
    search_input.fill(query)
    # Clicking the form's real submit button, not pressing Enter - verified
    # live (2026-08-30) that Enter alone changes the URL but never actually
    # triggers the results fetch (only the autocomplete "suggestions"
    # endpoints fire), while the submit button reliably loads real, priced
    # results. Falls back to Enter only if the button isn't found at all, so
    # a future markup change degrades instead of hard-failing.
    submit_button = search_input.locator("xpath=ancestor::form").locator('button[type="submit"]')
    if submit_button.count():
        submit_button.first.click()
    else:
        search_input.press("Enter")
    try:
        page.locator(".product-card-container").first.wait_for(state="visible", timeout=10000)
    except Exception:
        # No results ever rendered - handled the same as any other "nothing
        # found" case by the loop's own retry/empty-return below, not a
        # special error path.
        pass
    products = []
    for attempt in range(3):
        page.wait_for_timeout(1800)
        products = []
        seen = set()
        for card in page.locator(".product-card-container").all()[:80]:
            link = card.locator('[data-test="fop-product-link"][aria-hidden="false"]').first
            price_node = card.locator('[data-test="fop-price"]').first
            if not link.count() or not price_node.count():
                continue
            name = clean_text(link.inner_text())
            price = parse_price(price_node.inner_text())
            href = link.get_attribute("href")
            if not name or not price or not href:
                continue
            image_node = card.locator("img").first
            image = (image_node.get_attribute("src") if image_node.count() else "") or ""
            if image.startswith("//"):
                image = f"https:{image}"
            key = (name, price, href)
            if key in seen:
                continue
            seen.add(key)
            products.append({"kedja": "ICA", "produktnamn": name, "marke_och_storlek": store["name"], "bild": image or "", "pris_kr": price, "storlek": "", "lager": True, "url": f"https://handlaprivatkund.ica.se{href}", "sokning": query, "kampanj": None})
        if products:
            break
    return products[:20]


def parse_kronor_ore_text(text):
    match = re.search(r"(\d+)\s*kronor(?:\s+och\s+(\d+)\s*öre)?", text or "", re.I)
    if not match:
        return None
    return int(match.group(1)) + int(match.group(2) or 0) / 100


def extract_campaign(chain, text, aria_label):
    """Coop and Hemköp mark discounted products distinctly in their search
    results (verified live 2026-08-28); Willys/ICA showed no such markup in
    samples checked, so they're left undetected rather than guessed at."""
    if chain == "Coop":
        if not aria_label or "erbjudande" not in aria_label.lower():
            return None
        parts = [clean_text(part) for part in aria_label.split(",")]
        offer = next((part for part in parts if part.lower().startswith("erbjudande") and "jämförpris" not in part.lower()), None)
        if not offer:
            return None
        ordinary = next((part for part in parts if part.lower().startswith("ordinarie pris")), None)
        return {"text": offer, "ordinariePris": parse_kronor_ore_text(ordinary) if ordinary else None}
    if chain == "Hemköp":
        match = re.search(r"\d+\s+för\s+\d+[.,]?\d*\s*kr", text or "", re.I)
        return {"text": clean_text(match.group(0)), "ordinariePris": None} if match else None
    return None


def parse_products(page, chain, query):
    config = STORE_CONFIG[chain]
    page.goto(config["search_url"].format(query=quote(query)), wait_until="domcontentloaded", timeout=30000)
    products = []
    for attempt in range(3):
        page.wait_for_timeout(1800)
        products = []
        seen = set()
        for card in page.locator(config["product_selector"]).all()[:80]:
            text = clean_text(card.inner_text())
            # Selektorn matchar VARJE testid som innehåller "price" - även
            # jämförprisrutan - och kortens DOM-ordning skiljer sig mellan
            # kedjorna. Att ta .first blev därför rätt på en sida och fel på
            # en annan. Vi går i stället igenom noderna och tar den första som
            # ger ett pris parsern accepterar; jämförpriser ger None och
            # hoppas över. Taket på sex noder är bara för att inte loopa över
            # ett kort med oväntat många träffar.
            price = None
            price_nodes = card.locator('[data-testid*="price"], [data-testid*="Price"]')
            for index in range(min(price_nodes.count(), 6)):
                price = parse_willys_price(price_nodes.nth(index).inner_text())
                if price is not None:
                    break
            if price is None:
                price = parse_price(text)
            link = card.locator("a").first
            href = link.get_attribute("href") if link.count() else None
            if not text or not price or not href:
                continue
            name_node = card.locator('[itemprop="name"], [data-testid="product-title"]')
            brand_node = card.locator('[itemprop="brand"], [data-testid="display-manufacturer"]')
            name = clean_text(name_node.first.inner_text()) if name_node.count() else clean_text(link.inner_text())
            aria_label = link.get_attribute("aria-label") or ""
            aria_parts = []
            if not name:
                # Coop's product link only wraps the image; the name/brand/size
                # live in the link's aria-label instead, e.g. "Mellanmjölk, Coop,
                # 1.5 l, Pris 16 kronor och 27 öre styck, ...".
                aria_parts = [clean_text(p) for p in aria_label.split(",")]
                name = aria_parts[0] if aria_parts else ""
            brand = clean_text(brand_node.first.inner_text()) if brand_node.count() else ""
            if not brand and len(aria_parts) > 2:
                brand = f"{aria_parts[1]} {aria_parts[2]}".strip()
            volume_node = card.locator('[data-testid="display-volume"]')
            if volume_node.count():
                brand = f"{brand} {clean_text(volume_node.first.inner_text())}".strip()
            image_node = card.locator("img").first
            image = (image_node.get_attribute("src") if image_node.count() else "") or ""
            if image.startswith("//"):
                image = f"https:{image}"
            key = (name, price, href)
            if key in seen:
                continue
            seen.add(key)
            products.append({"kedja": chain, "produktnamn": name, "marke_och_storlek": brand, "bild": image or "", "pris_kr": price, "storlek": "", "lager": True, "url": href if href.startswith("http") else f"{config['base_url']}{href}", "sokning": query, "kampanj": extract_campaign(chain, text, aria_label)})
        if products:
            break
    return products[:20]


STORE_KEY_PATTERN = re.compile(r"^[a-z]+:[A-Za-z0-9]+$")


def store_key_param(raw):
    """Validates a client-supplied Primat store key ("chain:store_id", from a
    branch's primatKey) before it's trusted anywhere - rejects anything that
    doesn't match the shape Primat itself hands out, rather than passing
    arbitrary client input straight into a cache key and an outbound API
    call."""
    value = clean_text(str(raw or ""))[:40]
    return value if STORE_KEY_PATTERN.fullmatch(value) else None


def _register_stores_response(rows):
    """Registerbutiker i samma form som gamla nearby_stores-svaret (kedja,
    namn, ort, avstandKm, primatKey) plus de nya nationella fälten
    (externalStoreId, pricingScope, prisbar, harPriser) - frontendens
    befintliga mappning fortsätter fungera och kan plocka upp de nya fälten
    i sin egen takt."""
    from services.grocery.register import PRIMAT_TO_CHAIN
    chain_to_primat = {chain: key for key, chain in PRIMAT_TO_CHAIN.items()}
    response = []
    for row in rows:
        primat_chain = chain_to_primat.get(row["kedja"])
        response.append({**row,
                         "primatKey": f"{primat_chain}:{row['externalStoreId']}"
                         if primat_chain else ""})
    return response


_STORE_SELECTION_ID = re.compile(r"^[A-Za-z0-9_-]{1,20}$")


def _store_selection_param(payload) -> dict[str, str]:
    """Användarens valda butiker ur en pricing-payload: {"stores": {kedja:
    externt butiks-id}}. Valideras hårt innan något litas på - kedjenamn
    måste vara kända, id:n måste se ut som butiks-id:n (Lidl har
    bokstavsprefix: SE0128), och max en handfull poster. Ogiltiga poster
    släpps tyst i stället för att fälla hela prissättningen."""
    raw = payload.get("stores") if isinstance(payload, dict) else None
    if not isinstance(raw, dict):
        return {}
    selection = {}
    for chain, store_id in list(raw.items())[:12]:
        chain = clean_text(str(chain))
        store_id = clean_text(str(store_id))
        if chain in grocery_api.PROVIDER_STATUS and _STORE_SELECTION_ID.fullmatch(store_id):
            selection[chain] = store_id
    return selection


def cache_scope(zip_code, store_key):
    """A specific pinned store's prices must never share a cache entry with
    the chain's default door for this zip - two Coop locations can genuinely
    have different prices (member deals, local campaigns), and conflating
    them would let one silently overwrite what "auto" shows for the other.
    Folded into the existing zip_code-shaped cache key (see PriceCacheStore,
    which treats it as an opaque string) rather than changing the cache's
    schema."""
    return f"{zip_code}#{store_key}" if store_key else zip_code


def cached_products(chain, query, zip_code):
    """Returns (products, updated_at) for a persisted cache entry within
    CACHE_MAX_AGE_SECONDS (6h), or (None, None) if there's no usable entry.
    updated_at is a real time.time() timestamp (not time.monotonic() - this
    has to stay meaningful across restarts, since the whole point of
    PRICE_CACHE is surviving them) so callers can label a served price
    "Senast uppdaterat <tid>" instead of quietly passing off an old number
    as current. Deliberately reused for the full 6h rather than just a few
    minutes: re-scraping on every request is exactly what made this
    unreliable in practice (see get_shared_browser's docstring) - a same-day
    price is close enough to correct that re-fetching it is waste, not
    accuracy. See stale_products() for the fallback used when a fresh
    re-fetch is attempted (this returned None/expired) and then fails."""
    products, updated_at = PRICE_CACHE.get(chain, query.lower(), zip_code)
    if products is None:
        return None, None
    if time.time() - updated_at >= CACHE_MAX_AGE_SECONDS:
        return None, None
    return products, updated_at


def stale_products(chain, query, zip_code):
    """Returns (products, updated_at) regardless of age (up to
    PriceCacheStore's own 7-day prune horizon), or (None, None) if nothing
    was ever cached at all. Used only as a last resort when both the fresh
    cache (cached_products) missed AND a live re-fetch (Primat + scraping)
    just failed - a real price from earlier, honestly labeled "Senast känt
    pris <tid>", beats an empty shopping list row."""
    return PRICE_CACHE.get_stale(chain, query.lower(), zip_code)


def store_products(chain, query, zip_code, products):
    PRICE_CACHE.set(chain, query.lower(), zip_code, products)


def scrape_products(page, chain, query, zip_code):
    return parse_ica_products(page, query, zip_code) if chain == "ICA" else parse_products(page, chain, query)


def annotate_updated(products, updated_at):
    """Stamps each product with when this price was actually captured (a real
    time.time() timestamp) so the frontend can tell a just-scraped price from
    one served out of the 24h cache and label it honestly - "Live" only for
    the former, "Senast uppdaterat <tid>" for the latter. Never omitted: a
    price with no indication of its age is exactly the kind of claim the app
    has deliberately avoided making all along."""
    return [{**product, "uppdaterad": updated_at} for product in products]


def stamp_match(product, updated_at):
    if not product:
        return None
    return {**fill_missing_image(product), "uppdaterad": updated_at}


# Verified live against real Primat data (2026-08-30) for the ingredient
# names known to collide with a wrong grocery department when only a
# leading-word check is used - see best_match()'s docstring for the general
# mechanism. Kept as a small, explicit table (not a generic classifier)
# because the app's ingredient vocabulary is itself small and fixed (see
# RECIPE_QUANTITIES/PRODUCT_CATALOG in frontend/app/app.js) - every entry here
# should be backed by a real reproduction, not a guess.
#
# "category_top" checks Primat's own top-level department (the first segment
# of "kategori", e.g. "Frukt & Grönsaker > Grönsaker > Paprika" -> "Frukt &
# Grönsaker") - only applied when a candidate actually has a category
# (Primat-sourced only; scraped rows have "kategori": ""). "exclude_words" is
# a substring check on the product name, applied regardless of source, for
# cases where the category alone doesn't distinguish the right product from
# a wrong one in the *same* department (risotto rice shares "Skafferi > Ris,
# Mos & Gryner > Ris" with everyday rice).
INGREDIENT_MATCH_RULES = {
    "citron": {
        # Live reproduction: Coop's top "Citron" relevance hits included
        # "Citronsoda Sockerfri" and "Sprite" (category "Dryck > Läsk >
        # Citron- & limesmak") - a citron-*flavoured* drink starts with the
        # literal word "Citron" just as validly as a real lemon does, so the
        # word-boundary check alone lets it through.
        "category_top": "frukt & grönsaker",
        "exclude_words": ["zero", "soda", "sprite", "läsk", "juice", "saft", "syra", "peppar"],
    },
    "paprika": {
        "category_top": "frukt & grönsaker",
        "exclude_words": ["pulver", "krydda", "kryddor", "chips", "sås"],
    },
    "ris": {
        # Category alone doesn't help here - "Risottoris"/"Avorioris" share
        # the exact same "Skafferi > Ris, Mos & Gryner > Ris" category as
        # everyday jasmine/basmati rice. Live reproduction: Willys/"Ris"
        # picked "Avorio Risottoris" (specialty risotto rice) once no plain
        # "Ris ..." leading-word match existed in that store's current stock.
        "category_top": "skafferi",
        "exclude_words": ["risotto", "arborio", "avorio", "risifrutti", "gröt", "pudding", "nudlar", "kaka", "kakor", "snacks"],
    },
    "majs": {
        # Already covered by the word-boundary check for "Majskakor" (one
        # compound word), but category adds a second, independent layer -
        # "Majssnacks" is itself a separate two-word product name that could
        # otherwise slip through if Primat ever lists it split differently.
        "category_top": "frukt & grönsaker",
        "exclude_words": ["kaka", "kakor", "snacks", "chips", "popcorn"],
    },
}

# Words that never belong to a legitimate match for ANY ingredient this app
# searches for - none of RECIPE_QUANTITIES' ~90 ingredient names are
# themselves a soft drink, candy, or snack, so excluding these everywhere is
# safe (unlike a per-ingredient list, this needs no per-query justification).
UNIVERSAL_EXCLUDE_WORDS = ["zero", "läsk", "cola", "fanta", "sprite", "loka", "ramlösa", "zingo", "saft", "chips", "godis", "glass", "karamell", "tuggummi", "kex", "muffin", "bulle", "wienerbröd"]


def _passes_ingredient_rules(product, query_key):
    name = product["produktnamn"].lower()
    rule = INGREDIENT_MATCH_RULES.get(query_key)
    exclude_words = UNIVERSAL_EXCLUDE_WORDS + (rule["exclude_words"] if rule else [])
    if any(word in name for word in exclude_words):
        return False
    if rule and rule.get("category_top"):
        category = (product.get("kategori") or "").strip()
        if category and category.split(">")[0].strip().lower() != rule["category_top"]:
            return False
    return True


def best_match(products, query):
    """Search results are sorted by relevance, not name accuracy, so a plain
    "first result" can be a wrong department entirely (e.g. "Paprika" matching
    a paprika-flavoured cracker). Only a result that passes ALL THREE checks
    below is trusted; if none do, this returns None and the caller must show
    "Pris saknas" rather than guess - a wrong product silently priced is
    worse than an honest gap.

    1. Whole leading WORDS, not a raw string prefix - found directly against
       real Primat data: "Majs" (corn) matching "Majskakor" (corn cakes, a
       snack) because the string "majskakor" happens to start with "majs" as
       a character sequence. Swedish compounds words this way constantly
       ("Ris"/"Riskakor", "Paprika"/"Paprikapulver"), so a substring check
       quietly recommends the wrong department just as easily as no filter
       at all - comparing whole words closes exactly that gap while still
       matching "Kidneybönor" against "Kidneybönor Naturella".
    2. Category (see INGREDIENT_MATCH_RULES) - Primat's own department path,
       when available, for the handful of ingredient names verified to need
       it.
    3. Negative keywords (also INGREDIENT_MATCH_RULES, plus
       UNIVERSAL_EXCLUDE_WORDS) - catches wrong-but-same-department products
       category alone can't separate (risotto rice vs. everyday rice).

    There used to be a fourth step here: fall back to whatever Primat ranked
    first if nothing passed the word check. That's exactly how "Ris" turned
    into "Avorio Risottoris" and "Paprika" into paprika-flavoured chips in
    production - removed on purpose, not simplified away by accident.

    Among equally-good matches, prefer one with a real GTIN attached (Primat
    results carry this; scraped results never have a "gtin" key at all, so
    .get() just returns None for them and this tiebreaker is a no-op there -
    a GTIN doesn't make a wrong name match right, it only breaks ties between
    otherwise-safe candidates)."""
    if not products:
        return None
    query_key = query.strip().lower()
    query_words = query_key.split()
    starts_with = [
        product for product in products
        if product["produktnamn"].lower().split()[:len(query_words)] == query_words
    ]
    safe = [product for product in starts_with if _passes_ingredient_rules(product, query_key)]
    if not safe:
        return None
    with_gtin = [product for product in safe if product.get("gtin")]
    return (with_gtin or safe)[0]


def _primat_circuit_is_open():
    """True while Primat is in a post-failure cooldown - see
    _trip_primat_circuit for why this exists."""
    return time.monotonic() < _primat_circuit_open_until


def _trip_primat_circuit():
    """Opens the circuit for PRIMAT_CIRCUIT_COOLDOWN_SECONDS after ANY Primat
    failure (resolve or search). Measured directly while building this: a
    single bad response (a transient block, a brief outage) meant every
    subsequent lookup - one per ingredient, times however many are in flight -
    retried immediately, which is itself the kind of request burst that gets
    a shared API key rate-limited or blocked by the provider's own abuse
    protection (confirmed: a burst of retries here produced a 403 from
    Primat's own Cloudflare layer, while a single clean request right after
    succeeded normally). A short global cooldown after any failure turns
    "keep hammering a service that just said no" into "back off briefly,
    let scraping cover this round, try Primat again soon" - the difference
    between being a well-behaved client and being the reason a key gets
    throttled."""
    global _primat_circuit_open_until
    _primat_circuit_open_until = time.monotonic() + PRIMAT_CIRCUIT_COOLDOWN_SECONDS


def primat_store_scope(zip_code):
    """{primat_chain: "chain:store_id"} for a zip code, cached for a day
    (store locations don't change often, and this saves a network round trip
    on every single search). Returns {} - not an exception - if Primat's own
    resolver is unreachable or the circuit is open, so callers just fall back
    to searching without a store scope (or, if that's not sensible, skip
    Primat and go straight to scraping) rather than failing the request.

    Serialized with a lock - measured directly while building this: a
    shopping list's items are looked up with a few concurrent workers (see
    LIVE_PRICE_CONCURRENCY in app.js), and on a cold cache every one of them
    would race to resolve the same zip code at once. That thundering herd of
    simultaneous requests is a very different, worse pattern than a few
    requests spread out over time, and it's what actually triggered a 403
    from Primat's own abuse protection during testing - a single request
    right after succeeded normally. The lock means only the first caller
    for an uncached zip actually hits the network; everyone else just reads
    the cache it fills in. Persisted to disk (not just this process's
    memory) so a restart doesn't throw away a day's worth of resolved zips."""
    cached, updated_at = KV_CACHE.get("primat_store_scope", zip_code)
    if cached is not None and time.time() - updated_at < PRIMAT_STORE_CACHE_TTL_SECONDS:
        return cached
    with _primat_store_scope_lock:
        # Re-check inside the lock - another thread may have just resolved
        # (or failed to resolve) this exact zip while we were waiting.
        cached, updated_at = KV_CACHE.get("primat_store_scope", zip_code)
        if cached is not None and time.time() - updated_at < PRIMAT_STORE_CACHE_TTL_SECONDS:
            return cached
        if _primat_circuit_is_open():
            return {}
        try:
            stores = primat_resolve_stores(zip_code, api_key=PRIMAT_API_KEY or None)
        except PrimatError:
            logger.exception("Primat store resolve failed for zip %s", zip_code)
            _trip_primat_circuit()
            return {}
        KV_CACHE.set("primat_store_scope", zip_code, stores)
        return stores


def fill_missing_image(product):
    """Primat never returns product images at all (see
    primat_client.to_matjakt_product) - this fills one in from Open Food
    Facts via the product's GTIN when possible. Cached for a week (an image
    URL essentially never changes) since this is a real extra network call
    per product. Swedish private-label groceries are frequently NOT in Open
    Food Facts at all - that's an expected, common outcome (see
    open_food_facts_client's docstring), not something to log as an error;
    the item just keeps the placeholder icon, same as before this existed."""
    gtin = product.get("gtin")
    if product.get("bild") or not gtin:
        return product
    # "no image found" is itself a real, worth-caching result (a GTIN that's
    # simply not in Open Food Facts, common for Swedish private-label
    # groceries) - cached_image is None in that case, so freshness is judged
    # by updated_at being present, not by truthiness of the value itself.
    cached_image, updated_at = KV_CACHE.get("off_image", gtin)
    if updated_at is not None and time.time() - updated_at < OFF_IMAGE_CACHE_TTL_SECONDS:
        image_url = cached_image
    else:
        try:
            image_url = image_url_for_gtin(gtin)
        except OpenFoodFactsError:
            logger.exception("Open Food Facts image lookup failed for GTIN %s", gtin)
            image_url = None
        KV_CACHE.set("off_image", gtin, image_url)
    if image_url:
        # bild_kalla lets the frontend show Open Food Facts' own required
        # attribution specifically when one of their images is actually on
        # screen, same idea as "kalla" for Primat's price attribution.
        product = {**product, "bild": image_url, "bild_kalla": "openfoodfacts"}
    return product


def fetch_from_primat(chain, query, zip_code, store_key=None):
    """Tries Primat for a single ingredient query before ever touching
    Playwright. A fast, ordinary HTTPS call - no headless browser - so this
    runs directly on the request-handling thread; run_on_scrape_thread's
    dedicated worker pool exists specifically to manage Playwright's
    cost/slowness, which doesn't apply here. Always returns a list (possibly
    empty) rather than raising - "Primat has nothing for this" and "Primat
    couldn't be reached" both mean the same thing to callers: fall back to
    scraping (see get_shared_browser/parse_products), since Primat is
    explicitly still under active development and this app must never depend
    on it always answering.

    store_key ("chain:store_id", from a branch's primatKey - see
    primat_client.nearby_stores) pins the search to that exact door instead
    of the zip code's default pick for the chain - this is how a user
    picking a specific branch in the store comparison list (e.g. "Coop
    Tullhuset" over the default "Coop Nian") actually changes which real
    prices come back. Only trusted when its own chain prefix matches the
    chain being searched, so a stale/mismatched key from switching chains
    can't silently scope a search to the wrong store."""
    if _primat_circuit_is_open():
        return []
    primat_chain = CHAIN_TO_PRIMAT.get(chain)
    if not primat_chain:
        return []
    if store_key and store_key.split(":", 1)[0] != primat_chain:
        store_key = None
    store_scope = store_key or primat_store_scope(zip_code).get(primat_chain)
    if not store_scope:
        return []
    try:
        results = primat_search_products(query, stores=store_scope, api_key=PRIMAT_API_KEY or None)
    except PrimatError:
        logger.exception("Primat product search failed for %s/%s", chain, query)
        _trip_primat_circuit()
        return []
    return [primat_to_matjakt_product(product, chain, query) for product in results]


class ApiHandler(SimpleHTTPRequestHandler):
    # Inga versionsnummer i Server-headern: "SimpleHTTP/0.6 Python/3.10.12"
    # är en gratis fingeravtryck för den som letar kända sårbarheter.
    server_version = "Matjakt"
    sys_version = ""
    # Socket-timeout: en halvöppen anslutning som aldrig skickar radslut
    # (Slowloris) höll annars en tråd för evigt - ThreadingHTTPServer har
    # inget tak på trådar. Läsning/skrivning som står stilla längre än så
    # här stängs; normala svar tar sekunder, skrap-vägen har egen 30 s-gräns.
    timeout = int(os.environ.get("MATJAKT_SOCKET_TIMEOUT", "30") or 30)

    def version_string(self):
        return "Matjakt"   # utan det efterföljande mellanslag stdlib annars lägger till
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FRONTEND_DIR), **kwargs)

    def _cors_origin(self):
        request_origin = self.headers.get("Origin", "")
        if request_origin.rstrip("/") in ALLOWED_ORIGINS:
            return request_origin
        return ALLOWED_ORIGIN

    def send_json(self, status, payload, cache_seconds=None, etag=False):
        """JSON-svaret. `etag=True` (AN1) ger svaret en svag ETag ur
        kroppens hash och svarar 304 utan kropp när klienten redan har
        exakt den kroppen (If-None-Match). Receptbanken är 260 KB och
        hämtades i sin helhet vid varje start; med ETag kostar en oförändrad
        bank en rundresa och noll byte - och en ändrad bank kommer hel, för
        hashen är kroppens, inte en klockas. Bara på cachebara svar: ett
        no-store-svar får ingen ETag, och ett fel (status >= 400) inte
        heller."""
        self._json_response = True
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        tag = None
        if etag and cache_seconds and status == 200:
            tag = 'W/"' + hashlib.sha1(body).hexdigest()[:32] + '"'
            if self._matches_etag(tag):
                status, body = 304, b""
        self.send_response(status)
        if status != 304:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        request_id = getattr(self, "_request_id", None)
        if request_id:
            self.send_header("X-Request-Id", request_id)
        self.send_header("Access-Control-Allow-Origin", self._cors_origin())
        self.send_header("Vary", "Origin")
        self.send_header("Cache-Control", f"public, max-age={cache_seconds}" if cache_seconds else "no-store")
        if tag:
            self.send_header("ETag", tag)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _matches_etag(self, tag):
        """If-None-Match får bära flera taggar, och en cache får skicka en
        stark tagg för ett svar den fick med svag - jämför värdet."""
        raw = self.headers.get("If-None-Match") if getattr(self, "headers", None) else None
        if not raw:
            return False
        mine = tag[2:] if tag.startswith("W/") else tag
        for candidate in raw.split(","):
            candidate = candidate.strip()
            if candidate == "*":
                return True
            if (candidate[2:] if candidate.startswith("W/") else candidate) == mine:
                return True
        return False

    # Sent on everything this server serves. The frontend also carries the
    # policy as a meta tag, because GitHub Pages serves it without any
    # headers of its own - but frame-ancestors and X-Frame-Options only work
    # as real headers, so they live here.
    # Inga inline-skript i appen (låsskriptet är borta), så script-src behöver
    # ingen hash. test_frontend_contract låser det.
    CONTENT_SECURITY_POLICY = ("default-src 'self'; script-src 'self' https://plausible.io https://cloud.umami.is; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; img-src 'self' data: https:; connect-src 'self' https://matjakt.onrender.com https://plausible.io https://cloud.umami.is; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")

    def send_response(self, *args, **kwargs):
        # One handler instance serves MANY requests over a keep-alive
        # connection, so the "already sent" flag has to be cleared where a
        # response begins - otherwise only the first request on each
        # connection got the security headers.
        self._security_headers_sent = False
        if args:
            self._last_status = args[0]
        super().send_response(*args, **kwargs)

    def end_headers(self):
        if not getattr(self, "_security_headers_sent", False):
            self._security_headers_sent = True
            self.send_header("Content-Security-Policy", self.CONTENT_SECURITY_POLICY)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
            # HSTS när vi står bakom den betrodda proxyn (Render terminerar all
            # trafik över HTTPS; MATJAKT_TRUST_PROXY sätts bara där). Lokalt över
            # http ska headern aldrig sättas. Proxyn skickar inte
            # X-Forwarded-Proto pålitligt - därför flaggan, inte headern.
            if TRUST_PROXY_HEADERS or self.headers.get("X-Forwarded-Proto", "").lower() == "https":
                self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

        # Static files (frontend/*.js, *.css, ...) get no Cache-Control from
        # SimpleHTTPRequestHandler, so browsers fall back to heuristic caching
        # off Last-Modified - which can silently keep serving a stale ES module
        # (e.g. src/api/config.js) after a deploy, with no error until a whole
        # import breaks. Force revalidation instead; conditional GETs still get
        # cheap 304s. API responses set their own Cache-Control via send_json.
        if not getattr(self, "_json_response", False):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def list_directory(self, path):
        self.send_error(404, "File not found")
        return None

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", self._cors_origin())
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Admin-Token, X-Partner-Key")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def _client_ip(self):
        """The caller's address, honouring the proxy header Render sets.

        The reading of X-Forwarded-For lives in services/accounts/clientip.py
        with the full argument for why the LAST entries are the trustworthy
        ones. Short version: a proxy that appends writes the client's own
        text first, so entry [0] is whatever the attacker typed - and reading
        it turns the rate limiter into decoration."""
        # getattr: handlern instansieras utan socket i enhetstester av
        # gate- och admin-logiken - då finns ingen adress, och ingen räknare.
        address = getattr(self, "client_address", None)
        return clientip.client_ip(
            self.headers.get("X-Forwarded-For", ""),
            (address[0] if address else "") or "",
            trust_proxy=TRUST_PROXY_HEADERS,
            hops=TRUSTED_PROXY_HOPS)

    def _rate_limit(self, action, *identifiers):
        """Returns True when the request must be refused. Sends the 429."""
        try:
            ratelimit.check(action, self._client_ip(), *identifiers)
            return False
        except ratelimit.RateLimited as limited:
            self.send_json(429, {"error": str(limited), "retryAfter": limited.retry_after})
            return True

    def _admin_authorized(self, hidden=False) -> bool:
        """The ONE admin check. True when the request carries the right
        admin token. Otherwise the refusal is already sent - 403, or 404 for
        paths that should not reveal they exist (hidden=True) - and the
        attempt counts against the IP's guessing budget, exactly like a
        password: the limiter runs BEFORE the comparison, so once the budget
        is spent even the right token gets 429 until the window passes.
        A correct token clears the counter, so the control room's own
        polling never locks Adam out. Never configured = never authorized."""
        if self._rate_limit("admin"):
            return False
        presented = self.headers.get("X-Admin-Token", "")
        if ADMIN_TOKEN and hmac.compare_digest(presented, ADMIN_TOKEN):
            ratelimit.clear_on_success("admin", self._client_ip())
            self._log_admin_access("control-room")
            return True
        if hidden:
            self.send_json(404, {"error": "Okänd endpoint"})
        else:
            self.send_json(403, {"error": "Admin-token krävs"})
        return False

    def _log_admin_access(self, scope):
        """B5: varje GODKÄND admin-kontroll får en revisionsrad - väg,
        maskerad IP, request-id. Se services/admin_audit.py för varför."""
        admin_audit.log_admin_access(path=urlparse(self.path).path, client_ip=self._client_ip(), scope=scope)

    def _backup_download_authorized(self) -> bool:
        """B5: nedladdningen av hela kontodatabasen har en EGEN hemlighet.

        Kontrollrumstoken duger inte här - den räcker till driftsiffror, inte
        till varje användares e-postadress. Samma gissningsbudget och samma
        404 som resten av admin-ytan, så vägen inte ens går att kartlägga.
        Ingen `MATJAKT_BACKUP_TOKEN` i miljön = ingen kommer in."""
        if self._rate_limit("admin"):
            return False
        presented = self.headers.get("X-Backup-Token") or self.headers.get("X-Admin-Token", "")
        if BACKUP_TOKEN and hmac.compare_digest(presented, BACKUP_TOKEN):
            ratelimit.clear_on_success("admin", self._client_ip())
            self._log_admin_access("backup-download")
            return True
        self.send_json(404, {"error": "Okänd endpoint"})
        return False

    def send_html(self, status, body_html):
        """En liten HTML-sida (avprenumeration) - samma säkerhetshuvuden som
        allt annat, ingen cache."""
        self._json_response = True
        body = body_html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _bearer_token(self):
        header = self.headers.get("Authorization", "")
        return header[7:] if header.lower().startswith("bearer ") else None

    def _session_bucket(self):
        """Rate-limit-nyckel för den anropande sessionen. B9: tidigare
        `token[:16]`, som skrevs oförändrad till rate_limit_hits - en
        levande bärartoken i klartext i en fil som följer med i backupen.
        Se ratelimit.token_identifier."""
        return ratelimit.token_identifier(self._bearer_token())

    def _handle_household(self, method, parsed, payload):
        """Alla /api/household-vägar. Routern byggs per begäran så att den
        alltid ser MODULENS aktuella lager - testerna byter ut dem, och en
        router som fångat gamla referenser vid uppstart hade tyst skrivit i
        fel databas."""
        limit = "household_invite" if parsed.path == "/api/household/invite" else "household"
        if self._rate_limit(limit, self._session_bucket()):
            return
        router = HouseholdRouter(HOUSEHOLD_STORE, NOTIFICATION_STORE, ACCOUNT_STORE, APP_URL,
                                 push=PUSH_STORE, push_public_key=WEB_PUSH.public_key)
        status, body = router.handle(method, parsed.path, parse_qs(parsed.query), payload,
                                     self._bearer_token())
        self._matning_hushall(parsed.path, status)
        self.send_json(status, body)

    # Största JSON-kropp servern läser in. Största legitima kroppen är ett
    # kontos synkade state (veckor, skafferi, extraval) - långt under 256 kB.
    # Utan tak var en oautentiserad POST med hundratals MB body en gratis
    # OOM-krasch av 512MB-instansen.
    MAX_JSON_BODY_BYTES = 256 * 1024

    class _BodyTooLarge(ValueError):
        pass

    # Skiljer "vi kunde inte tolka Content-Length" (kroppen är oläst och
    # anslutningen måste överges) från "kroppen lästes men var inte JSON"
    # (ingenting oläst, anslutningen är fin). Samma 400 utåt, olika städning.
    _BAD_FRAMING = "Ogiltig Content-Length"

    # Hur länge tömningen väntar på mer data. Kort med flit: det som redan
    # anlänt hämtas direkt, och att vänta längre skulle bara låta en långsam
    # klient hålla tråden - vilket är precis det taket ovan finns för.
    ABANDON_DRAIN_SECONDS = 0.05

    def _read_json_body(self):
        length = self._content_length()
        if length is None:
            raise json.JSONDecodeError(self._BAD_FRAMING, "", 0)
        if length > self.MAX_JSON_BODY_BYTES:
            raise self._BodyTooLarge(length)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        parsed = json.loads(raw)
        # En array eller ett tal är aldrig en giltig begäran här, och varje
        # hanterare antar dict - utan detta blev icke-dict en 500.
        if not isinstance(parsed, dict):
            raise json.JSONDecodeError("JSON-kroppen måste vara ett objekt", raw.decode("utf-8", "replace")[:40], 0)
        return parsed

    def _abandon_body(self, expected_length=None):
        """Anropas när ett svar skickas UTAN att kroppen lästs: trasig
        Content-Length, eller en kropp som är för stor för att läsa.

        Två saker måste hända, båda av samma skäl - att svaret vi just
        formulerat faktiskt ska nå fram.

        1. Anslutningen kan inte återanvändas. Vid trasig ramning vet vi inte
           var kroppen slutar, så nästa "requestrad" vi läste vore mitt inne
           i den förra kroppen.

        2. Det klienten redan hunnit skicka måste tömmas ur mottagnings-
           bufferten INNAN vi stänger. Windows skickar RST i stället för FIN
           när en socket stängs med oläst data, och en RST kastar bort svaret
           - även när det redan lämnat servern. Uppmätt 2026-09-06: utan detta
           tappade ~1 av 30 begäranden sitt 400, och testsviten föll ungefär
           varannan körning. Hela poängen med den här vägen är ett
           KONTROLLERAT svar i stället för en stängd anslutning; utan
           tömningen blev det ändå en stängd anslutning ibland.

        Tömningen är begränsad till MAX_JSON_BODY_BYTES. En klient som
        fortsätter skicka mer än så är inte den vi försöker svara vänligt -
        då får anslutningen brytas, vilket är hela skälet till taket."""
        self.close_connection = True
        limit = self.MAX_JSON_BODY_BYTES
        if expected_length is not None:
            limit = min(limit, max(0, expected_length))
        if not limit:
            return
        original_timeout = self.connection.gettimeout()
        try:
            # Kort timeout: vi tömmer det som REDAN kommit, vi väntar inte in
            # en kropp klienten kanske aldrig skickar. Datan vi bryr oss om
            # ligger per definition redan i bufferten - det är just den som
            # annars gör stängningen till en RST.
            self.connection.settimeout(self.ABANDON_DRAIN_SECONDS)
            drained = 0
            while drained < limit:
                chunk = self.connection.recv(min(65536, limit - drained))
                if not chunk:
                    break
                drained += len(chunk)
        except OSError:
            pass    # inget mer att hämta, eller klienten är redan borta
        finally:
            try:
                self.connection.settimeout(original_timeout)
            except OSError:
                pass

    def _admin_ok(self) -> bool:
        """Admin-token i konstant tid. Vid fel: 404 som för en okänd väg -
        admin-ytan ska inte ens synas utifrån. Skickar svaret själv. Går
        genom _admin_authorized så att gissningar räknas mot IP:ns budget."""
        return self._admin_authorized(hidden=True)

    def _content_length(self):
        """Kroppens längd, eller None när headern är trasig. Ett negativt tal
        passerade tidigare storlekskontrollen och fick rfile.read(-1) att läsa
        till EOF - en öppen anslutning band då tråden på obestämd tid."""
        raw = self.headers.get("Content-Length", "")
        if not raw:
            return 0
        try:
            length = int(raw)
        except ValueError:
            return None
        return length if length >= 0 else None

    def _handle_stripe_webhook(self):
        length = self._content_length()
        if length is None:
            self._abandon_body()
            self.send_json(400, {"error": "Ogiltig Content-Length"})
            return
        if length > self.MAX_JSON_BODY_BYTES:
            self._abandon_body(length)
            self.send_json(413, {"error": "För stor begäran"})
            return
        raw = self.rfile.read(length) if length else b""
        try:
            verify_webhook_signature(raw, self.headers.get("Stripe-Signature", ""), STRIPE_WEBHOOK_SECRET)
            event = parse_event(raw)
        except StripeError as error:
            logger.warning("Rejected Stripe webhook: %s", error)
            METRICS.incr("stripe_webhook_rejected")
            self.send_json(400, {"error": str(error)})
            return
        except json.JSONDecodeError:
            self.send_json(400, {"error": "Ogiltig JSON"})
            return
        event_type = event.get("type", "")
        event_id = event.get("id")
        event_created = event.get("created")
        data = (event.get("data") or {}).get("object") or {}
        if event_type in billing_dunning.HANDLED_EVENTS:
            # J5: livscykeln EFTER köpet - nekat kort, lyckad omdragning,
            # återbetalning, bestridande. Vägarna förbrukar med flit inget
            # event-id: de är idempotenta i sig själva (past_due_since sätts
            # bara när den är tom, återkallandet skriver ett sluttillstånd,
            # mejlen dedupliceras på mail_log), så en halvvägs misslyckad
            # leverans får köra om hela vägen utan att något dubbleras.
            try:
                outcome = DUNNING.handle(event_type, data,
                                         fallback_user_id=stripe_matjakt_user_id(data))
            except Exception:
                logger.exception("Stripe-webhook %s (%s) kunde inte behandlas", event_id, event_type)
                METRICS.incr("stripe_webhook_errors")
                self.send_json(500, {"error": "Kunde inte behandla händelsen just nu"})
                return
            if outcome == "unknown_customer":
                # Samma regel som B1: 200 här vore slutet. Stripe
                # återlevererar aldrig ett kvitterat event.
                METRICS.incr("stripe_webhook_unknown_customer")
                logger.error("Stripe-webhook %s (%s): ingen kundrad för %s - svarar 500 så Stripe "
                             "försöker igen.", event_id, event_type, billing_dunning.customer_of(data))
                self.send_json(500, {"error": "Kunden hör inte ihop med något konto ännu"})
                return
            logger.info("Stripe event %s (%s): %s", event_id, event_type, outcome)
            self.send_json(200, {"received": True, "handled": event_type, "outcome": outcome})
            return
        if event_type not in ("customer.subscription.created", "customer.subscription.updated",
                              "customer.subscription.deleted"):
            # Andra händelsetyper bekräftas utan att röra något - Stripe ska
            # inte försöka igen för något vi medvetet inte hanterar.
            self.send_json(200, {"received": True, "ignored": event_type})
            return
        try:
            # customer kan vara ett id eller (vid expand) hela objektet.
            customer = data.get("customer")
            customer_id = customer.get("id") if isinstance(customer, dict) else customer
            period_end = subscription_period_end(data)
            period_end_iso = (datetime.fromtimestamp(period_end, tz=timezone.utc).isoformat()
                              if isinstance(period_end, (int, float)) else None)
            items = ((data.get("items") or {}).get("data")) or []
            first = items[0] if items and isinstance(items[0], dict) else {}
            price = first.get("price") if isinstance(first.get("price"), dict) else {}
            price_id = price.get("id")
            if price_id == STRIPE_PRICE_YEARLY:
                plan = "yearly"
            elif price_id == STRIPE_PRICE_MONTHLY:
                plan = "monthly"
            else:
                # Ett okänt pris-id är en felkonfiguration (fel id i miljön,
                # pris utbytt i Stripe). Att spara det rått fick kontosidan
                # att kalla det "59 kr/mån". Säg "okänd plan" och LOGGA.
                plan = None
                if price_id:
                    logger.warning("Stripe event %s: okänt pris-id %s - kontrollera STRIPE_PRICE_MONTHLY/YEARLY",
                                   event_id, price_id)
            outcome = ACCOUNT_STORE.apply_stripe_event(
                event_id=event_id, event_created=event_created, customer_id=customer_id,
                subscription_id=data.get("id"), status=data.get("status"), period_end_iso=period_end_iso,
                cancel_at_period_end=bool(data.get("cancel_at_period_end")), plan=plan,
                fallback_user_id=stripe_matjakt_user_id(data),
            )
        except Exception:
            # Inget är sparat (transaktionen rullades tillbaka). 500 gör att
            # Stripe försöker igen i stället för att händelsen tyst tappas.
            logger.exception("Stripe-webhook %s (%s) kunde inte behandlas", event_id, event_type)
            METRICS.incr("stripe_webhook_errors")
            self.send_json(500, {"error": "Kunde inte behandla händelsen just nu"})
            return
        if outcome != "applied":
            logger.info("Stripe event %s (%s) för %s: %s", event_id, event_type, customer_id, outcome)
        if outcome == "unknown_customer":
            # B1: 200 här var slutet för betalningen. Stripe återlevererar
            # aldrig ett kvitterat event, och kunden - som är debiterad -
            # blev kvar på Free för alltid. 500 ger i stället tre dygns
            # omleveranser, och under tiden hinner kundraden skrivas.
            METRICS.incr("stripe_webhook_unknown_customer")
            logger.error("Stripe-webhook %s: ingen kundrad för %s - svarar 500 så Stripe försöker igen. "
                         "GET /api/admin/stripe-reconcile listar betalande kunder utan konto.",
                         event_id, customer_id)
            self.send_json(500, {"error": "Kunden hör inte ihop med något konto ännu"})
            return
        self._matning_betalning(outcome, event_type, data, customer_id)
        self.send_json(200, {"received": True, **({"duplicate": True} if outcome == "duplicate" else {}),
                             **({"outcome": outcome} if outcome not in ("applied", "duplicate") else {})})

    def do_GET(self):
        self._guarded(self._do_get)

    def do_POST(self):
        self._guarded(self._do_post)

    def _guarded(self, handler):
        """Sista skyddsnätet för varje route: ett oväntat undantag blir ett
        kontrollerat 500 på enkel svenska - aldrig en stängd anslutning
        eller en traceback till klienten. Loggen får hela stacken.

        Här sätts också begärans request-id (ekas i X-Request-Id och följer
        varje loggrad) och accessloggen skrivs med status och svarstid."""
        request_id = new_request_id(self.headers.get("X-Request-Id"))
        token = request_id_var.set(request_id)
        self._request_id = request_id
        self._last_status = None
        started = time.perf_counter()
        try:
            handler()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass   # klienten försvann - ingen att svara
        except Exception:
            logger.exception("Ohanterat fel i %s %s", self.command, self.path.split("?")[0][:120])
            METRICS.incr("unhandled_exceptions")
            if not getattr(self, "_json_response", False):
                try:
                    self.send_json(500, {"error": "Något gick fel. Försök igen om en stund."})
                except OSError:
                    pass
        finally:
            try:
                log_access(method=self.command or "-", path=self.path.split("?")[0],
                           status=self._last_status or 0,
                           duration_ms=(time.perf_counter() - started) * 1000,
                           client_ip=self._client_ip(), request_id=request_id)
            finally:
                request_id_var.reset(token)

    def log_message(self, format, *args):
        """Stdlib:s accessrad till stderr ersätts av log_access ovan (JSON,
        request-id, maskerad IP). Tyst här."""
        return

    def _do_get(self):
        self._json_response = False
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/household"):
            self._handle_household("GET", parsed, None)
            return
        if parsed.path == "/api/health":
            if self._rate_limit("public"):
                return
            # recipeCount: ett ensamt tal säger inget om produkten men låter
            # driftverifiering se att en deploy faktiskt synkade receptbanken.
            # platform: aggregerade driftsiffror (inga priser, inga
            # användare) så den nationella prisplattformens tillstånd kan
            # verifieras i produktion utan hemligheter.
            try:
                platform = grocery_api.platform_status()
            except Exception:
                logger.exception("Kunde inte läsa plattformsstatus")
                platform = None
            self.send_json(200, {"ok": True, "stores": sorted(STORE_CONFIG), "mail": mail_is_configured(MAIL_CONFIG),
        # Driftsräknare sedan senaste start: begäranden, 4xx/5xx, långsamma
        # svar, misslyckade inloggningar, avvisade webhookar, mejlfel,
        # prisgate-stopp. Siffror - aldrig innehåll.
        "metrics": METRICS.snapshot(),
        "rateLimitPersistent": ratelimit.persistent(),
        # Vilken commit som kör (Render sätter RENDER_GIT_COMMIT) - beviset
        # för att en röd CI INTE deployade.
        "commit": (os.environ.get("RENDER_GIT_COMMIT") or "")[:12] or None,
        # Utvecklingslåset är avvecklat - fältet finns kvar så driftkontroller
        # som frågar "är appen öppen?" får ett entydigt svar.
        "gate": False,
        # Avsändardomänen (aldrig adressen) så "rätt From-domän" kan
        # kontrolleras utan mejllåda.
        "mailFrom": _mail_from_domain(),
        # Senaste prisauditen mot den här miljöns data - bara siffror.
        "pricingAudit": pricing_audit_summary(),
        # DRIFTLARMEN: går de att skicka, och vart? Utan det här gick det
        # inte att se om larmen var aktiverade - varken för ägaren eller för
        # den som felsöker - eftersom adressen med rätta inte exponeras.
        #
        # De två fälten är AVSIKTLIGT skilda: transporten kan vara
        # konfigurerad utan mottagare (då är larmen tysta) och en mottagare
        # kan finnas utan fungerande SMTP (då når de ingen). Ett enda
        # "larm: ja" hade dolt båda felen.
        #
        # Domänen visas, aldrig adressen: den svarar på "är det rätt
        # mottagare?" utan att lägga en e-postadress i ett publikt svar.
        "adminAlerts": {
            "recipientConfigured": bool(grocery_alerts.admin_email()),
            "recipientDomain": _admin_alert_domain(),
            "transportConfigured": mail_is_configured(MAIL_CONFIG),
        },
        # ATT en admin-token är satt, aldrig vilken.
        #
        # Admin-vägarna svarar 404 på tre helt olika saker: fel token, rätt
        # token som inte matchar på grund av ett blanksteg, och ingen token
        # alls i miljön. Det är med flit - admin-ytan ska inte synas utifrån
        # - men det gjorde också ägarens egen felsökning omöjlig: samma svar
        # oavsett orsak, och ingenting i loggen. En kväll gick åt till att
        # skilja dem åt för hand.
        #
        # Booleanen läcker ingenting en angripare kan använda. Att Matjakt
        # HAR en adminyta står i ett publikt repo, gissningsbudgeten är
        # oförändrad, och längden avslöjas inte. Men den gör skillnad mellan
        # "du skrev fel" och "ingen kan komma in" synlig på en sekund.
        "adminTokenConfigured": bool(ADMIN_TOKEN),
        # B5: samma "ATT, aldrig vilken" för nedladdningshemligheten och för
        # krypteringen. Utan detta upptäcks en obrukbar backupväg först den
        # dag någon behöver backupen - vilket är exakt fel dag.
        "backupTokenConfigured": bool(BACKUP_TOKEN),
        # B8: hur nära anslutningstaket vi ligger. "Servern svarar inte" och
        # "servern har fullt" ser likadana ut utifrån; här syns skillnaden.
        "connections": SERVER.stats() if SERVER is not None else {"max": MAX_CONNECTIONS},
        "backupEncryption": backup_crypto.status(),
        # D10: ÅLDERN PÅ DEN SENASTE SÄKERHETSKOPIAN. B5 gjorde
        # nedladdningsvägen kontrollerbar; det här gör själva backupen det.
        # newest_age_seconds fanns men lästes bara av backuptråden själv - en
        # backup som slutat tas var alltså osynlig ända till den dag den
        # behövdes. Ålder, antal set och en slutsats; inga sökvägar.
        "backup": backup_service.health(DATA_DIR),
        # Stripe-läge utan hemligheter: bara om nyckeln är en TEST- eller
        # LIVE-nyckel (prefix) och vilka delar som är satta. Svarar på
        # "används inga live-nycklar?" utan att någonsin visa nyckeln.
        # P02c: är Apple IAP på i den här miljön, och godtas sandbox? Svarar
        # på "varför gav mitt TestFlight-köp inget Premium?" utan admin-token.
        "appleIap": {"enabled": APPLE_IAP.enabled, "acceptSandbox": APPLE_IAP.accept_sandbox,
                     "appIdConfigured": bool(APPLE_IAP.app_apple_id)},
        "stripe": {"configured": bool(STRIPE_SECRET_KEY),
                   "mode": (("test" if STRIPE_SECRET_KEY.startswith("sk_test_") else
                             "live" if STRIPE_SECRET_KEY.startswith("sk_live_") else "unknown")
                            if STRIPE_SECRET_KEY else None),
                   "webhook": bool(STRIPE_WEBHOOK_SECRET),
                   "prices": {"monthly": bool(STRIPE_PRICE_MONTHLY), "yearly": bool(STRIPE_PRICE_YEARLY)},
                   # Uppstartskontrollen mot Stripe: stämmer beloppen på
                   # riktigt? Svarar på "är årspriset rätt i den här miljön?"
                   # utan att någon behöver admin-token.
                   "pricesVerified": STRIPE_PRICE_CHECK.get("ok"),
                   "priceCheck": STRIPE_PRICE_CHECK.get("plans"),
                   # B2: är momsen påslagen på riktigt? Utan den här raden
                   # var "ingen moms" osynligt tills en revisor frågade.
                   "automaticTax": STRIPE_PRICE_CHECK.get("automaticTax"),
                   # B2b: OSS. Sammanfattningen, aldrig kundlistan - den bär
                   # e-postadresser och /api/health är öppen.
                   "oss": STRIPE_PRICE_CHECK.get("oss")},
        "recipeProviders": sorted(RECIPE_SERVICE.providers),
                                 "recipeCount": recipes_api.stats().get("total", 0),
                                 "productCount": grocery_api.database_summary().get("totalProducts", 0),
                                 "platform": platform}, cache_seconds=60)
            return
        if parsed.path == "/api/admin/stripe-check":
            # Fråga Stripe om konfigurationen VERKLIGEN stämmer: rätt läge,
            # att båda pris-id:na finns, att de kostar 59 respektive 399 kr,
            # att ingen provperiod ligger på dem, och att de är angivna
            # INKLUSIVE moms med Stripe Tax aktiverat. Ett pris-id som inte
            # finns ger annars ett 400 först när en riktig kund trycker
            # "Prenumerera". Svaret innehåller aldrig nyckelmaterial.
            #
            # Vägen kör om hela uppstartskontrollen, så den är också hur
            # Adam ser att dashboard-stegen för momsen tagit - utan omstart.
            if not self._admin_ok():
                return
            mode = (("test" if STRIPE_SECRET_KEY.startswith("sk_test_") else
                     "live" if STRIPE_SECRET_KEY.startswith("sk_live_") else "unknown")
                    if STRIPE_SECRET_KEY else None)
            report = {"configured": bool(STRIPE_SECRET_KEY), "mode": mode,
                      "webhookSecret": bool(STRIPE_WEBHOOK_SECRET), "prices": {}, "ok": False}
            all_ok = bool(STRIPE_SECRET_KEY) and bool(STRIPE_WEBHOOK_SECRET)
            for plan, amount, interval in STRIPE_PLANS:
                price_id = stripe_price_id(plan)
                entry = {"configured": bool(price_id), "exists": False, "matches": False}
                if price_id:
                    try:
                        price = fetch_stripe_price(STRIPE_SECRET_KEY, price_id)
                        recurring = price.get("recurring") or {}
                        entry.update(
                            exists=True, active=bool(price.get("active")),
                            amount=(price.get("unit_amount") or 0) / 100,
                            currency=(price.get("currency") or "").upper(),
                            interval=recurring.get("interval"),
                            trialDays=recurring.get("trial_period_days"),
                            taxBehavior=price.get("tax_behavior"),
                        )
                        entry["verdict"] = stripe_price_verdict(price, amount, interval)
                        entry["matches"] = entry["verdict"] == "ok"
                    except StripeError as error:
                        entry["error"] = str(error)
                report["prices"][plan] = entry
                all_ok = all_ok and entry["matches"]
            tax = stripe_tax_readiness(STRIPE_SECRET_KEY)
            report["automaticTax"] = {"ready": bool(all_ok and tax["active"]),
                                      "taxSettings": tax["status"],
                                      "reason": tax["reason"] if not tax["active"] else
                                      (None if all_ok else "priserna är inte satta inklusive moms")}
            all_ok = all_ok and report["automaticTax"]["ready"]
            report["ok"] = all_ok
            # B2b, OSS. Prenumerationen går att köpa från vilket EU-land som
            # helst, och då gäller KÖPARLANDETS momssats. Stripe Tax räknar
            # rätt sats av sig självt - men OSS-registreringen görs hos
            # Skatteverket, och den första utländska kunden ska upptäckas när
            # hon dyker upp, inte vid en granskning.
            #
            # Kontrollen läser KUNDERNAS adresser, vilket ingenting i B2
            # gjorde: den läste bara prisobjekten och kontots
            # skatteinställningar.
            report["oss"] = check_oss_countries()
            # Larmet gör kontrollrummet GULT, inte rött: `ok` fortsätter
            # handla om konfigurationen, och momsen blir rätt ändå. Det som
            # saknas är en registrering - och det syns på statuskoden, som
            # inte är 200.
            status = 502 if not all_ok else (409 if report["oss"].get("alarm") else 200)
            # Samma svar som uppstartskontrollen skulle gett: skriv in det, så
            # checkout börjar skicka automatic_tax så fort dashboarden är klar.
            verify_stripe_prices()
            self.send_json(status, report)
            return
        if parsed.path == "/api/admin/stripe-reconcile":
            # B1: vem betalar utan att ha fått något? Stripe listar sina
            # levande prenumerationer, kontolagret säger vilka kund-id vi
            # känner igen, och skillnaden är kunder som debiterats men står
            # kvar på Free. Logiken bor i services/billing/reconcile.py.
            if not self._admin_ok():
                return
            if not STRIPE_SECRET_KEY:
                self.send_json(503, {"error": "Stripe är inte konfigurerat på servern"})
                return
            try:
                self.send_json(200, stripe_orphan_subscriptions(
                    STRIPE_SECRET_KEY, ACCOUNT_STORE.known_stripe_customer_ids))
            except StripeError as error:
                self.send_json(502, {"error": str(error)})
            return
        if parsed.path == "/api/admin/premium-code":
            # H5: en kod med gränser, mintad på begäran. Query: dagar, antal,
            # giltig, etikett. Den råa koden står i svaret EN gång.
            if not self._admin_ok():
                return
            params = parse_qs(parsed.query)

            def number(name, default):
                try:
                    return int(params.get(name, [""])[0])
                except (TypeError, ValueError):
                    return default

            days = max(1, min(number("dagar", 30), 3650))
            max_uses = number("antal", 1)
            valid_days = number("giltig", 30)
            code = PREMIUM_CODES.create(
                label=clean_text(params.get("etikett", ["kampanj"])[0])[:80] or "kampanj",
                grant_days=days,
                max_uses=(max_uses if max_uses > 0 else None),
                expires_at=(expiry_in(valid_days) if valid_days > 0 else None))
            self.send_json(200, {"code": code, "grantDays": days,
                                 "maxUses": max_uses if max_uses > 0 else None,
                                 "expiresInDays": valid_days if valid_days > 0 else None})
            return
        if parsed.path == "/api/admin/subscription-audit":
            # J5, andra halvan av B1:s avstämning. B1 frågar "vem betalar
            # utan att ha fått något?". Den här frågar tvärtom: vilka konton
            # HAR Premium hos oss utan en levande prenumeration hos Stripe?
            # Det är säkerhetsnätet under webhooken - ett tappat event syns
            # här i stället för vid en granskning.
            if not self._admin_ok():
                return
            if not STRIPE_SECRET_KEY:
                self.send_json(503, {"error": "Stripe är inte konfigurerat på servern"})
                return
            report = billing_dunning.reconcile(
                ACCOUNT_STORE, lambda sub: fetch_stripe_subscription(STRIPE_SECRET_KEY, sub))
            self.send_json(200 if report["divergenceCount"] == 0 else 409, report)
            return
        if parsed.path == "/api/admin/backup-download":
            # OFF-SITE-KOPIA UTAN TREDJE PART: senaste verifierade backupsetet
            # (services/backup.py) hämtas till en annan maskin -
            # scripts/pull_backup.py gör det dagligen. B5: EGEN hemlighet
            # (MATJAKT_BACKUP_TOKEN, inte kontrollrummets), och arkivet
            # krypteras med publik nyckel innan det lämnar processen. Utan
            # nyckel skickas ingenting. Se services/backup_download.py.
            if not self._backup_download_authorized():
                return
            from services import backup_download
            backup_download.serve(self, DATA_DIR)
            return
        if parsed.path == "/api/admin/incidents":
            # O5/O6: öppna incidenter med "vad är fel / påverkas kunder / vad
            # göra", plus historik med duration och mejlens öde. Admin-gated
            # som allt annat driftinnehåll; health bär bara räknare.
            if not self._admin_ok():
                return
            self.send_json(200, grocery_alerts.overview(KV_CACHE, grocery_api.provider_status()))
            return
        if parsed.path == "/api/admin/primat-status":
            # Never a regular user's endpoint - gated by a separate admin
            # secret (see ADMIN_TOKEN), not account premium status. Refuses
            # everything if the secret was never configured, rather than
            # falling open. The Primat API key itself is never included in
            # the response - only Primat's own usage numbers are.
            if not self._admin_ok():
                return
            if not PRIMAT_API_KEY:
                self.send_json(200, {"configured": False})
                return
            try:
                status = primat_account_status(PRIMAT_API_KEY)
            except PrimatError as error:
                self.send_json(502, {"configured": True, "error": str(error)})
                return
            # Kvoten normaliseras HÄR, inte i webbläsaren: fältnamnen i
            # Primats svar är inte verifierade mot ett riktigt konto, och
            # den osäkerheten hör hemma på ett ställe. Hittas de inte blir
            # quota null och adminvyn skriver "Ej tillgängligt" - aldrig
            # ett gissat tal (O8).
            from services.grocery.alerts import quota_from_account_status
            self.send_json(200, {"configured": True, "status": status,
                                 "quota": quota_from_account_status(status)})
            return
        if parsed.path == "/api/grocery/status":
            if self._rate_limit("public"):
                return
            # Public and deliberately blunt: the frontend must be able to
            # tell "this chain is expensive" apart from "we have barely any
            # data for this chain", and so must we when a deploy comes up
            # with an empty disk.
            summary = grocery_api.database_summary()
            summary["providers"] = grocery_api.provider_status()
            summary["storage"] = storage_info()
            # Enabled-flag and next runs are public on purpose: the times are
            # already in the repo, and an outside persistence check needs to
            # confirm the scheduler survived a restart without the admin token.
            scheduler = GROCERY_SCHEDULER.status()
            summary["scheduler"] = {"enabled": scheduler["enabled"],
                                    "schedule": scheduler["schedule"]}
            self.send_json(200, summary, cache_seconds=60)
            return
        if parsed.path in ("/api/admin/insights", "/api/admin/testresultat"):
            # Kontrollrummet: tratten per registreringsvecka, händelserna
            # dag för dag och fritextfeedbacken, i ett svar. Admin-token,
            # aldrig publikt. /testresultat är det gamla namnet.
            if not self._admin_ok():
                return
            self.send_json(200, insights_payload())
            return
        if parsed.path == "/api/admin/grocery-import":
            if not self._admin_ok():
                return
            self.send_json(200, {
                "import": grocery_importer.status(),
                "scheduler": GROCERY_SCHEDULER.status(),
                "providers": grocery_api.provider_status(),
                "storage": storage_info(detail=True),
            })
            return
        if parsed.path == "/api/entitlements":
            # B8: läsvägarna gick genom AccountStore utan spärr - och lagret
            # har EN delad anslutning bakom ett processglobalt lås.
            if self._rate_limit("public"):
                return
            # The whole Free/Premium contract in one answer: plan, feature
            # flags, dinner cap and the central pricing copy. Anonymous =
            # free. The frontend renders locks from THIS, never from its own
            # idea of what Premium means.
            token = self._bearer_token()
            user = ACCOUNT_STORE.user_for_token(token)
            plan = plan_features.plan_for_user(user)
            # B3: ångerrättstexten kommer härifrån, precis som priserna - så
            # rutan i köpflödet aldrig kan säga en annan sak än den som sparas.
            # P02c: och Apple-blocket - om IAP är på, vilka produkt-id:n, och
            # för en inloggad kontots appAccountToken. Appen läser det här,
            # aldrig en egen kopia av strängarna.
            self.send_json(200, {**plan_features.entitlements(plan), "withdrawal": withdrawal.terms(),
                                 "apple": billing_apple.entitlement_block(
                                     APPLE_IAP, ACCOUNT_STORE.user_id_for_token(token) if user else None)})
            return
        if parsed.path == "/api/referral":
            # LÄSVÄGEN: statistiken, aldrig koden. Den råa strängen lämnades
            # ut en enda gång (POST /api/referral) och finns sedan bara som
            # hash - samma regel som för sessionstoken och inbjudningslänkar.
            if self._rate_limit("public"):
                return
            user_id = ACCOUNT_STORE.user_id_for_token(self._bearer_token())
            if not user_id:
                self.send_json(401, {"error": "Du måste vara inloggad"})
                return
            owned = PREMIUM_CODES.owned_by(user_id)
            uses = PREMIUM_CODES.uses_of(owned["code_hash"]) if owned else []
            self.send_json(200, {
                "hasCode": bool(owned),
                "rewardDays": billing_referral.REFERRAL_REWARD_DAYS,
                "invited": len(uses),
                "rewarded": sum(1 for use in uses if use.get("rewarded_at"))})
            return
        if parsed.path == "/api/savings":
            # J3: sparhistoriken. Free ser sin senaste vecka, Premium hela
            # historiken och månadsrapporten. MASKNING, inte nekande - Free
            # ska se att siffran finns OCH hur många veckor som ligger bakom
            # låset. Att dölja mängden vore att dölja erbjudandet.
            if self._rate_limit("public"):
                return
            token = self._bearer_token()
            user = ACCOUNT_STORE.user_for_token(token)
            user_id = ACCOUNT_STORE.user_id_for_token(token)
            if not user_id:
                self.send_json(401, {"error": "Du måste vara inloggad"})
                return
            plan = plan_features.plan_for_user(user)
            locked = bool(paywall.SAVINGS_HISTORY and paywall.SAVINGS_HISTORY.blocks(plan))
            report = SAVINGS.report(user_id,
                                    max_weeks=plan_features.max_savings_weeks(plan),
                                    include_months=not locked)
            # Svaret beror på planen och får därför aldrig ligga i en delad
            # cache (J1) - send_json utan cache_seconds är no-store.
            self.send_json(200, {**report, "locked": locked,
                                 "feature": "savings_history" if locked else None})
            return
        if parsed.path == "/api/mail/unsubscribe":
            # Avsluta utskicken från länken i mejlet: ingen inloggning, bara
            # den signerade tokenen. Fel token ger samma sida som ett okänt
            # konto - länken avslöjar inte om ett id finns. Rate-limitad så
            # den inte kan användas för att prova sig fram.
            if self._rate_limit("unsubscribe"):
                return
            params = parse_qs(parsed.query)
            user_id, token = (params.get("u") or [""])[0], (params.get("t") or [""])[0]
            ok = mailings.unsubscribe_valid(user_id, token, MAIL_SECRET) and \
                ACCOUNT_STORE.set_marketing_consent(int(user_id), False)
            title = "Du får inga fler utskick" if ok else "Länken fungerar inte"
            text = ("Du är avprenumererad. Kontot och appen fungerar precis som förut - "
                    "du kan tacka ja igen under Konto i appen.") if ok else \
                   ("Länken är ogiltig eller har redan använts. Du kan stänga av utskicken "
                    "under Konto i appen.")
            self.send_html(200 if ok else 400,
                "<!doctype html><html lang=\"sv\"><meta charset=\"utf-8\">"
                "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                f"<title>{title} - Matjakt</title>"
                "<body style=\"margin:0;background:#f6f3ea;color:#1c1b18;font:17px/1.55 Georgia,serif;\">"
                "<div style=\"max-width:520px;margin:0 auto;padding:56px 20px;\">"
                "<p style=\"font-size:13px;letter-spacing:.04em;color:#6b665c;\">MATJAKT</p>"
                f"<h1 style=\"font-weight:normal;font-size:26px;\">{title}</h1><p>{text}</p>"
                f"<p><a href=\"{APP_URL}\" style=\"color:#1c1b18;\">Öppna Matjakt</a></p></div></body></html>")
            return
        if parsed.path == "/api/auth/me":
            if self._rate_limit("public"):     # B8
                return
            user = ACCOUNT_STORE.user_for_token(self._bearer_token())
            if not user:
                self.send_json(401, {"error": "Inte inloggad"})
            else:
                self.send_json(200, {"user": user})
            return
        if parsed.path == "/api/account/export":
            # B10: dataportabilitet (GDPR art. 20). Allt vi vet om kontot i
            # ETT maskinläsbart svar - inte bara appstaten. Innehåll och
            # kategorier bestäms i services/accounts/data_export.py; aldrig
            # lösenordshash, salt, token eller sessioner.
            if self._rate_limit("export", self._session_bucket()):
                return
            try:
                self.send_json(200, data_export.build(
                    ACCOUNT_STORE, HOUSEHOLD_STORE, ANALYTICS, self._bearer_token()))
            except AccountError as error:
                self.send_json(401, {"error": str(error)})
            return
        if parsed.path == "/api/account/state":
            if self._rate_limit("public"):     # B8
                return
            try:
                stored = ACCOUNT_STORE.get_synced_state(self._bearer_token())
                self.send_json(200, {"state": json.loads(stored) if stored else None})
            except AccountError as error:
                self.send_json(401, {"error": str(error)})
            return
        if parsed.path == "/api/grocery/campaigns":
            if self._rate_limit("public"):
                return
            # All chains' current campaign discounts, from our own collected
            # prices. Public and cheap: one cached SQL pass, no scraping.
            try:
                self.send_json(200, grocery_api.campaign_deals(), cache_seconds=900)
            except Exception:
                logger.exception("Kampanjlistan misslyckades")
                self.send_json(503, {"error": "Kampanjerna är inte tillgängliga just nu"})
            return
        if parsed.path == "/api/recipes/shelves":
            if self._rate_limit("public"):
                return
            # Every shelf the recipe page draws, in ONE request. Nine
            # requests on a phone is nine chances to be slow, and the page
            # shows them together anyway.
            try:
                per_shelf = min(max(int(parse_qs(parsed.query).get("perShelf", ["12"])[0]), 1), 40)
            except ValueError:
                per_shelf = 12
            self.send_json(200, recipes_api.shelves(per_shelf), cache_seconds=120, etag=True)
            return
        if parsed.path == "/api/recipes":
            if self._rate_limit("public"):
                return
            params = parse_qs(parsed.query)

            def number(name):
                raw = params.get(name, [""])[0]
                try:
                    return int(raw) if raw else None
                except ValueError:
                    return None

            # Tags come as a repeated or comma-separated parameter and are
            # ANDed - "barn" plus "snabbt" means both, which is what a filter
            # row of toggles means to a person using it.
            tags = [tag for value in params.get("tag", []) for tag in value.split(",") if tag]
            # Z1: "Vad kan vi äta nu" - recept som innehåller någon av de här
            # ingredienserna (skafferiet), flest träffar först. Gratis: det
            # är samma sak som skafferiet, som J3 gjorde fritt.
            ingredienser = [v.strip() for value in params.get("ingredient", []) for v in value.split(",") if v.strip()][:40]
            # J1: fritt närings- och meal prep-filter är Premium, och det
            # avgörs HÄR - inte av om klienten råkar rita ut låset. De
            # kurerade hyllorna (/api/recipes/shelves) är fortsatt gratis:
            # det är "grundläggande näringsfilter" i paketeringen.
            plan = plan_features.plan_for_user(ACCOUNT_STORE.user_for_token(self._bearer_token()))
            gated = [(paywall.NUTRITION_FILTER,
                      number("minProtein") is not None or number("maxKcal") is not None),
                     (paywall.MEAL_PREP_RECIPES, "mealprep" in {tag.lower() for tag in tags})]
            asked_for_premium = False
            for gate, asked in gated:
                if not (gate and asked):
                    continue
                asked_for_premium = True
                if gate.blocks(plan):
                    self.send_json(403, gate.denial())
                    return
            self.send_json(200, recipes_api.search(
                tags=tags or None,
                max_time=number("maxTime"), min_protein=number("minProtein"),
                max_kcal=number("maxKcal"),
                query=clean_text(params.get("q", [""])[0]) or None,
                ingredients_any=[clean_text(v) for v in ingredienser if clean_text(v)] or None,
                limit=number("limit") or 60, offset=number("offset") or 0,
                # Ett svar som beror på planen får ALDRIG ligga i en delad
                # cache: "public, max-age" hade låtit en mellanhand servera
                # Premiums svar vidare till nästa gratiskonto.
            ), cache_seconds=None if asked_for_premium else 120, etag=not asked_for_premium)
            return
        recipes_prefix = "/api/recipes/"
        if parsed.path.startswith(recipes_prefix):
            if self._rate_limit("public"):
                return
            recipe_id = clean_text(unquote(parsed.path[len(recipes_prefix):]))
            recipe = recipes_api.get(recipe_id) if recipe_id else None
            if not recipe:
                self.send_json(404, {"error": "Receptet finns inte"})
                return
            self.send_json(200, {"recipe": recipe}, cache_seconds=300, etag=True)
            return
        if parsed.path == "/api/v1/recipes/search":
            if self._rate_limit("search"):
                return
            query = clean_text(parse_qs(parsed.query).get("q", [""])[0])
            if not 2 <= len(query) <= 100:
                self.send_json(400, {"error": "Ange en receptsökning på 2–100 tecken"})
                return
            try:
                recipes = [recipe.to_dict() for recipe in RECIPE_SERVICE.search(query)]
                self.send_json(200, {"recipes": recipes}, cache_seconds=900)
            except Exception:
                logger.exception("Recipe search failed for query %r", query)
                self.send_json(502, {"error": "Receptkällan svarar inte just nu"})
            return
        if parsed.path == "/api/v1/recipes/by-pantry":
            if self._rate_limit("search"):
                return
            # J1: HELA "Laga med det jag har" hade ingen entitlement-kontroll
            # alls - funktionen såldes som full_pantry och delades ut gratis
            # till var och en som kände till vägen. Den bor i sin helhet på
            # servern (receptkällan söks på skafferiets innehåll), så det här
            # är en spärr klienten inte kan prata sig förbi.
            if paywall.PANTRY_RECIPES and paywall.PANTRY_RECIPES.blocks(
                    plan_features.plan_for_user(ACCOUNT_STORE.user_for_token(self._bearer_token()))):
                self.send_json(403, paywall.PANTRY_RECIPES.denial())
                return
            items = [clean_text(item) for item in parse_qs(parsed.query).get("items", [""])[0].split(",") if clean_text(item)]
            items = items[:30]
            if not items:
                self.send_json(400, {"error": "Ange minst en ingrediens"})
                return
            cache_key = tuple(sorted(item.lower() for item in items))
            cached = PANTRY_RECIPE_CACHE.get(cache_key)
            # Svaret är Premiums, och får därför inte ligga kvar i en delad
            # cache på vägen ut: bara klientens egen, aldrig "public".
            if cached and time.monotonic() - cached[1] < PANTRY_RECIPE_CACHE_TTL_SECONDS:
                self.send_json(200, {"recipes": cached[0]})
                return
            try:
                pairs = RECIPE_SERVICE.search_by_pantry(items)
                recipes = [{**recipe.to_dict(), "matchedIngredients": matched} for recipe, matched in pairs]
                PANTRY_RECIPE_CACHE[cache_key] = (recipes, time.monotonic())
                self.send_json(200, {"recipes": recipes})
            except Exception:
                logger.exception("Pantry-based recipe search failed for items %r", items)
                self.send_json(502, {"error": "Receptkällan svarar inte just nu"})
            return
        recipe_prefix = "/api/v1/recipes/"
        if parsed.path.startswith(recipe_prefix):
            recipe_id = unquote(parsed.path[len(recipe_prefix):])
            try:
                recipe = RECIPE_SERVICE.get(recipe_id)
                if not recipe:
                    self.send_json(404, {"error": "Receptet hittades inte"})
                else:
                    self.send_json(200, {"recipe": recipe.to_dict()}, cache_seconds=900)
            except Exception:
                logger.exception("Recipe lookup failed for id %r", recipe_id)
                self.send_json(502, {"error": "Receptkällan svarar inte just nu"})
            return
        if parsed.path == "/api/geocode":
            if self._rate_limit("lookup"):
                return
            zip_code = clean_text(parse_qs(parsed.query).get("zip", [""])[0])
            if not re.fullmatch(r"\d{5}", zip_code):
                self.send_json(400, {"error": "Ange ett giltigt postnummer (5 siffror)"})
                return
            try:
                place = geocode_postcode(zip_code)
                if not place:
                    self.send_json(404, {"error": "Hittade inget postnummer med den koden"})
                else:
                    self.send_json(200, place, cache_seconds=GEOCODE_CACHE_TTL_SECONDS)
            except Exception:
                logger.exception("Geocoding failed for zip %s", zip_code)
                self.send_json(502, {"error": "Postnummerslagningen svarar inte just nu"})
            return
        if parsed.path == "/api/campaigns":
            if self._rate_limit("scrape"):
                return
            self._handle_campaigns(parse_qs(parsed.query))
            return
        if parsed.path == "/api/stores":
            if self._rate_limit("lookup"):
                return
            query = parse_qs(parsed.query, keep_blank_values=True)
            if "lat" in query or "lon" in query:
                try:
                    lat = float(query.get("lat", [""])[0])
                    lon = float(query.get("lon", [""])[0])
                    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                        raise ValueError("Coordinates out of range")
                except ValueError:
                    self.send_json(400, {"error": "Ange giltig latitud och longitud"})
                    return
                try:
                    stores = _register_stores_response(grocery_api.stores_near(lat, lon))
                    self.send_json(200, {"butiker": stores})
                except Exception:
                    logger.exception("Could not look up stores by coordinates")
                    self.send_json(502, {"error": "Kunde inte hitta butiker just nu"})
                return
            zip_code = clean_text(query.get("zip", [""])[0])
            if not re.fullmatch(r"\d{5}", zip_code):
                self.send_json(400, {"error": "Ange ett giltigt postnummer (5 siffror)"})
                return
            try:
                # NATIONELLT: butikslistan kommer ur det egna butiksregistret
                # (alla svenska butiker, synkade via Primats /stores) - ett
                # geocode-uppslag och sedan ren databasgeometri, oavsett om
                # användaren står i Gävle, Malmö eller en småort. Faller
                # tillbaka på den gamla per-uppslag-vägen bara när registret
                # ännu inte synkats i miljön.
                butiker = None
                if grocery_api.store_register_count() > 0:
                    place = geocode_postcode(zip_code)
                    if place and place.get("lat") is not None:
                        butiker = _register_stores_response(
                            grocery_api.stores_near(float(place["lat"]), float(place["lon"])))
                if butiker is None:
                    butiker = nearby_stores(zip_code)
                # The SERVER keeps its day-long cache - that is where the
                # expensive geocoding and store lookups are. The RESPONSE
                # must not, though: a 24h Cache-Control meant a browser kept
                # serving a day-old store list, so a chain we started
                # carrying (City Gross) stayed invisible for a day and a user
                # who moved kept seeing the old town's shops.
                self.send_json(200, {"butiker": butiker},
                               cache_seconds=STORE_LIST_RESPONSE_CACHE_SECONDS)
            except Exception:
                logger.exception("Failed to compute nearby stores for zip %s", zip_code)
                self.send_json(502, {"error": "Kunde inte hitta butiker just nu"})
            return
        if parsed.path == "/api/products" and self._rate_limit("scrape"):
            return
        if parsed.path != "/api/products":
            if parsed.path.startswith("/api/"):
                self.send_json(404, {"error": "Okänd endpoint"})
            else:
                super().do_GET()
            return
        params = parse_qs(parsed.query)
        chain = params.get("butik", ["Willys"])[0]
        query = clean_text(params.get("q", [""])[0])
        zip_code = clean_text(params.get("zip", [DEFAULT_ZIP])[0]) or DEFAULT_ZIP
        store_key = store_key_param(params.get("butiksnyckel", [""])[0])
        if chain not in STORE_CONFIG or not 2 <= len(query) <= 100 or not re.fullmatch(r"\d{5}", zip_code):
            self.send_json(400, {"error": "Ange butik Willys/Hemköp och en sökning på minst två tecken"})
            return
        cache_zip = cache_scope(zip_code, store_key)
        cached, cached_at = cached_products(chain, query, cache_zip)
        if cached is not None:
            # Reused as-is for the full 24h window (see cached_products) -
            # re-scraping on every request is what made this unreliable, not
            # what made it accurate. uppdaterad lets the frontend say "Senast
            # uppdaterat X" instead of implying this is this-second-live.
            self.send_json(200, {"butik": chain, "sokning": query, "produkter": annotate_updated(cached, cached_at)}, cache_seconds=CACHE_TTL_SECONDS)
            return

        primat_products = fetch_from_primat(chain, query, zip_code, store_key=store_key)
        if primat_products:
            store_products(chain, query, cache_zip, primat_products)
            self.send_json(200, {"butik": chain, "sokning": query, "produkter": annotate_updated(primat_products, time.time())}, cache_seconds=CACHE_TTL_SECONDS)
            return

        def _scrape():
            page = new_scrape_page()
            try:
                return scrape_products(page, chain, query, zip_code)
            finally:
                page.close()

        try:
            products = run_on_scrape_thread(_scrape)
            if products:
                store_products(chain, query, cache_zip, products)
                products = annotate_updated(products, time.time())
            else:
                products = []
            self.send_json(200, {"butik": chain, "sokning": query, "produkter": products}, cache_seconds=CACHE_TTL_SECONDS)
        except Exception:
            logger.exception("Product scrape failed for %s/%s", chain, query)
            self.send_json(502, {"error": "Butikens webbsida kunde inte läsas"})

    def _do_post(self):
        self._json_response = False
        parsed = urlparse(self.path)
        if parsed.path == "/api/billing/webhook":
            self._handle_stripe_webhook()
            return
        try:
            payload = self._read_json_body()
        except self._BodyTooLarge as too_large:
            self._abandon_body(too_large.args[0] if too_large.args else None)
            self.send_json(413, {"error": "För stor begäran"})
            return
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            # Bara en TRASIG RAMNING lämnar kroppen oläst. Ett syntaxfel i en
            # kropp vi faktiskt läst har ingen oläst data kvar, och där ska
            # anslutningen få leva vidare som vanligt.
            if isinstance(error, json.JSONDecodeError) and error.msg == self._BAD_FRAMING:
                self._abandon_body()
            self.send_json(400, {"error": "Ogiltig JSON"})
            return
        if parsed.path.startswith("/api/household"):
            self._handle_household("POST", parsed, payload)
            return
        if parsed.path == "/api/auth/register":
            if self._rate_limit("register", str(payload.get("email") or "").strip().lower()):
                return
            try:
                token, user = ACCOUNT_STORE.register(payload.get("email"), payload.get("password"),
                                                     marketing=bool(payload.get("marketing")))
                # Ärligt om verifieringsmejlet: "sent", "not_configured" eller
                # "failed". UI:t får aldrig påstå att ett mejl gått iväg när
                # inget gjorde det.
                mail_status = "sent"
                try:
                    verify_token = ACCOUNT_STORE.create_verification_token_for_email(user["email"])
                    # Dag 0 i välkomstserien ÄR verifieringsmejlet: det är
                    # transaktionellt (kontot behöver det) och får därför
                    # bära igångsättningstipsen utan samtycke. Copyn och
                    # formen ligger i services/mailings (I4) - samma
                    # preheader, samma knapp och samma avsändare som resten.
                    subject, text, body_html = mailings.render_verify(
                        f"{APP_URL}/?verify={verify_token}", APP_URL)
                    send_email(MAIL_CONFIG, user["email"], subject, text, body_html)
                except MailNotConfigured:
                    mail_status = "not_configured"
                    # B10: domänen, aldrig adressen - se observability.email_domain.
                    logger.info("Verification email skipped for a %s address: mail not configured",
                                email_domain(user["email"]))
                except (AccountError, MailError):
                    mail_status = "failed"
                    METRICS.incr("mail_send_failed")
                    logger.exception("Verification email failed for a %s address", email_domain(user["email"]))
                ANALYTICS.record("konto_skapat", user_id=ACCOUNT_STORE.user_id_for_token(token))
                self.send_json(201, {"token": token, "user": user, "verificationMail": mail_status})
            except AccountError as error:
                self.send_json(400, {"error": str(error)})
            return
        if parsed.path == "/api/auth/login":
            email = str(payload.get("email") or "").strip().lower()
            if self._rate_limit("login", email):
                return
            try:
                token, user = ACCOUNT_STORE.login(payload.get("email"), payload.get("password"))
                # A person who mistypes twice and then gets it right must not
                # stay throttled for the rest of the window - men bara sin EGEN
                # hink. B6: att nollställa IP-hinken lät en angripare med eget
                # konto gissa hur länge som helst - nio försök mot offret, en
                # inloggning på sitt eget, budgeten tillbaka på noll. IP-hinken
                # tappar bara den träff den här lyckade inloggningen just skrev,
                # så framgång varken förlåter eller straffar.
                ratelimit.clear_on_success("login", email)
                ratelimit.uncount("login", self._client_ip())
                self.send_json(200, {"token": token, "user": user})
            except AccountError as error:
                METRICS.incr("auth_login_failed")
                self.send_json(401, {"error": str(error)})
            return
        if parsed.path == "/api/auth/change-password":
            if self._rate_limit("change_password"):
                return
            try:
                user = ACCOUNT_STORE.change_password(
                    self._bearer_token(), payload.get("currentPassword"), payload.get("newPassword"))
                self.send_json(200, {"user": user})
            except AccountError as error:
                self.send_json(400, {"error": str(error)})
            return
        if parsed.path == "/api/auth/logout":
            if self._rate_limit("public"):
                return
            token = self._bearer_token()
            # Identiteten hämtas FÖRE utloggningen - sessionen finns inte efteråt.
            identity = ACCOUNT_STORE.identity_for_token(token) if token else None
            if token:
                ACCOUNT_STORE.logout(token)
            # Enheten ska sluta ta emot det utloggade kontots hushållsnotiser.
            # Klienten skickar sin push-token med i utloggningen; utan detta
            # fortsatte "Sara lade till mjölk" till en telefon som inte längre
            # tillhör hushållet. Bara ÄGAREN (den session som loggar ut) får
            # glömma enheten - annars kunde en läckt token tysta någon annan.
            device_token = payload.get("deviceToken") if isinstance(payload, dict) else None
            if device_token and identity:
                try:
                    NOTIFICATION_STORE.forget_device(device_token, user_id=identity[0])
                except Exception:
                    logger.exception("Kunde inte glömma enheten vid utloggning")
            self.send_json(200, {"ok": True})
            return
        if parsed.path == "/api/auth/redeem":
            # Same brute-force treatment as login: a premium code is a
            # credential, and an unthrottled endpoint is an invitation to
            # guess it.
            if self._rate_limit("redeem", self._session_bucket()):
                return
            user_id = ACCOUNT_STORE.user_id_for_token(self._bearer_token())
            if not user_id:
                self.send_json(400, {"error": "Du måste vara inloggad"})
                return
            try:
                # H5: koden är en RAD med gränser - tak, utgång, räknare och
                # en ägare - och belöningen är DAGAR, inte evighet. Hela
                # kontrollen och räknaren ligger i samma transaktion, så en
                # kod som läggs ut på ett forum tar slut i stället för att
                # dela ut permanent Premium till alla som hinner klicka.
                granted = PREMIUM_CODES.redeem(payload.get("code"), user_id)
            except CodeError as error:
                self.send_json(400, {"error": str(error)})
                return
            ACCOUNT_STORE.extend_premium(user_id, granted["grantDays"])
            self.send_json(200, {"user": ACCOUNT_STORE.user_for_token(self._bearer_token()),
                                 "grantedDays": granted["grantDays"]})
            return
        if parsed.path == "/api/referral":
            # Kontots egen hänvisningskod. Skapas vid FÖRSTA förfrågan, inte
            # vid registrering - ett konto som aldrig delar behöver ingen rad.
            if self._rate_limit("state"):
                return
            user_id = ACCOUNT_STORE.user_id_for_token(self._bearer_token())
            if not user_id:
                self.send_json(401, {"error": "Du måste vara inloggad"})
                return
            raw = billing_referral.code_for(PREMIUM_CODES, user_id)
            if raw:
                # Koden lagras bara som hash. Den råa strängen finns en enda
                # gång - i det här svaret - och sparas därför på kontots
                # synkade tillstånd av klienten, precis som inbjudningslänken.
                self.send_json(200, {**billing_referral.share_text(raw, APP_URL),
                                     "new": True, "invited": 0, "rewarded": 0})
                return
            owned = PREMIUM_CODES.owned_by(user_id) or {}
            uses = PREMIUM_CODES.uses_of(owned.get("code_hash") or "")
            self.send_json(200, {
                # Koden går inte att läsa ut igen - bara statistiken.
                "code": None, "new": False,
                "rewardDays": billing_referral.REFERRAL_REWARD_DAYS,
                "invited": len(uses),
                "rewarded": sum(1 for use in uses if use.get("rewarded_at"))})
            return
        if parsed.path == "/api/auth/start-trial":
            # The automatic/self-serve trial is OUT of the business model
            # (decided 2026-08-31: free forever / 59 kr / 399 kr, no trial).
            # 410 rather than removing the route: an old client that still
            # calls it gets a clear answer instead of a confusing 404.
            self.send_json(410, {"error": "Provperioden finns inte längre - Matjakt är gratis att använda, och Premium kostar 59 kr/mån eller 399 kr/år"})
            return
        if parsed.path == "/api/auth/request-password-reset":
            # Serverfakta FÖRE kontouppslaget och identiskt för varje adress -
            # "inte konfigurerat" respektive "mejlservern svarar inte" läcker
            # inga konton. Tidigare svarade vi "ok" och användaren väntade på
            # ett mejl som aldrig hade en chans att skickas.
            if not mail_is_configured(MAIL_CONFIG):
                self.send_json(503, {"error": "Mejl är inte konfigurerat på servern ännu. Kontakta support på adamfrom@icloud.com.",
                                     "code": "MAIL_NOT_CONFIGURED"})
                return
            if self._rate_limit("password_reset", str(payload.get("email") or "").strip().lower()):
                return
            try:
                check_mail_transport(MAIL_CONFIG)
            except MailError as error:
                METRICS.incr("mail_send_failed")
                self.send_json(503, {"error": str(error), "code": error.code})
                return
            reset_token = ACCOUNT_STORE.request_password_reset(payload.get("email"))
            if reset_token:
                send_email_async(
                    MAIL_CONFIG, (payload.get("email") or "").strip().lower(), "Återställ ditt Matjakt-lösenord",
                    f"Klicka här för att välja ett nytt lösenord:\n{APP_URL}/?reset={reset_token}\n\nLänken slutar gälla om en timme. Om du inte bad om detta kan du ignorera mejlet.",
                )
            # Always respond the same way whether or not the email matched an account -
            # otherwise this endpoint could be used to check which emails have accounts.
            self.send_json(200, {"ok": True})
            return
        if parsed.path == "/api/auth/reset-password":
            # Egen hink: att begära länken och att lösa in den delade budget,
            # så tre klick på "skicka igen" plus två för korta lösenord låste
            # användaren ute i en timme - lika länge som länken lever.
            if self._rate_limit("password_reset_submit"):
                return
            try:
                ACCOUNT_STORE.reset_password(payload.get("token"), payload.get("password"))
                self.send_json(200, {"ok": True})
            except AccountError as error:
                self.send_json(400, {"error": str(error)})
            return
        if parsed.path == "/api/auth/verify-email":
            if self._rate_limit("verify_email"):
                return
            try:
                user = ACCOUNT_STORE.verify_email(payload.get("token"))
                self.send_json(200, {"user": user})
            except AccountError as error:
                self.send_json(400, {"error": str(error)})
            return
        if parsed.path == "/api/auth/change-email":
            # J5: det fanns ingen väg alls. Enda utvägen ur en felstavad
            # adress var att radera kontot - vilket säger upp prenumerationen
            # och kastar hushållet.
            if self._rate_limit("resend_verification", self._session_bucket(), self._client_ip()):
                return
            try:
                raw, new_email, old_email = ACCOUNT_STORE.request_email_change(
                    self._bearer_token(), payload.get("email"), payload.get("password"))
            except AccountError as error:
                self.send_json(400, {"error": str(error)})
                return
            mail_status = "sent"
            try:
                subject, text, body_html = mailings.render_verify(
                    f"{APP_URL}/?bytmejl={raw}", APP_URL)
                send_email(MAIL_CONFIG, new_email, subject, text, body_html)
                # Den GAMLA adressen får veta att bytet begärts. Den som blir
                # av med sitt konto ska höra det från oss, inte upptäcka det.
                send_email_async(
                    MAIL_CONFIG, old_email, "Någon vill byta e-postadress på ditt Matjakt-konto",
                    "Vi har fått en begäran om att flytta ditt Matjakt-konto till en annan "
                    "e-postadress. Bytet sker först när länken i den nya brevlådan följts.\n\n"
                    "Var det inte du: byt lösenord direkt, så blir begäran verkningslös.")
            except MailNotConfigured:
                mail_status = "not_configured"
            except MailError:
                mail_status = "failed"
                METRICS.incr("mail_send_failed")
                logger.exception("Bekräftelsemejl för adressbyte misslyckades till en %s-adress",
                                 email_domain(new_email))
            self.send_json(200, {"ok": True, "pendingEmail": new_email, "mail": mail_status})
            return
        if parsed.path == "/api/auth/confirm-email-change":
            if self._rate_limit("verify_email"):
                return
            try:
                user = ACCOUNT_STORE.confirm_email_change(payload.get("token"))
            except AccountError as error:
                self.send_json(400, {"error": str(error)})
                return
            # Kunden hos Stripe följer med - annars går kvittot fortfarande
            # till adressen som var fel från början, vilket var hela skälet
            # till bytet.
            if user.get("stripeCustomerId") and STRIPE_SECRET_KEY:
                try:
                    stripe_update_customer_email(STRIPE_SECRET_KEY, user["stripeCustomerId"], user["email"])
                except StripeError:
                    logger.exception("Stripe-kundens adress kunde inte uppdateras efter adressbyte")
            send_email_async(
                MAIL_CONFIG, user["previousEmail"], "Din Matjakt-adress är flyttad",
                "Ditt Matjakt-konto använder nu en annan e-postadress. Det här är sista "
                "mejlet till den här adressen.\n\nVar det inte du: svara på det här mejlet "
                "så hjälper vi dig.")
            self.send_json(200, {"user": {key: value for key, value in user.items()
                                          if key not in ("id", "stripeCustomerId")}})
            return
        if parsed.path == "/api/auth/resend-verification":
            # Mejl på begäran är en mejlbombningsvektor utan spärr.
            if self._rate_limit("resend_verification", self._session_bucket(), self._client_ip()):
                return
            try:
                email, verify_token = ACCOUNT_STORE.resend_verification(self._bearer_token())
                subject, text, body_html = mailings.render_verify(
                    f"{APP_URL}/?verify={verify_token}", APP_URL)
                send_email(MAIL_CONFIG, email, subject, text, body_html)
                self.send_json(200, {"ok": True})
            except AccountError as error:
                self.send_json(400, {"error": str(error)})
            except MailError as error:
                self.send_json(503, {"error": str(error), "code": error.code})
            return
        if parsed.path == "/api/auth/delete-account":
            if self._rate_limit("delete_account"):
                return
            try:
                # Prenumerationen avslutas FÖRE kontot raderas. Tvärtom kunde
                # Stripe fortsätta debitera ett konto som inte längre finns.
                customer_id, subscription_id = ACCOUNT_STORE.stripe_ids_for_token(self._bearer_token())
                # Fail closed även på KONFIGURATION: saknas nyckeln kan vi inte
                # säga upp, och att radera kontot ändå skulle lämna en löpande
                # debitering utan konto att säga upp den från.
                if subscription_id:
                    try:
                        cancel_subscription(STRIPE_SECRET_KEY, subscription_id)
                    except StripeError:
                        logger.exception("Could not cancel Stripe subscription %s before account deletion", subscription_id)
                        self.send_json(503, {"error": "Prenumerationen kunde inte avslutas hos Stripe just nu, så kontot är kvar. Försök igen om en stund.",
                                             "code": "STRIPE_UNAVAILABLE"})
                        return
                # Hushållsdatan städas FÖRE kontot försvinner - efteråt finns
                # inget user_id att städa efter. Personlig data (medlemskap,
                # profil, notisinställningar, enheter) tas bort; gemensam
                # hushållsdata stannar hos de andra medlemmarna. Se
                # HouseholdStore.forget_user.
                identity = ACCOUNT_STORE.identity_for_token(self._bearer_token())
                ACCOUNT_STORE.delete_account(self._bearer_token())
                if identity:
                    try:
                        HOUSEHOLD_STORE.forget_user(identity[0])
                        NOTIFICATION_STORE.forget_user(identity[0])
                        SAVINGS.forget_user(identity[0])
                        PUSH_STORE.forget_user(identity[0])
                        PREMIUM_CODES.forget_user(identity[0])
                    except Exception:
                        logger.exception("Kunde inte städa hushållsdata för raderat konto")
                if customer_id and STRIPE_SECRET_KEY:
                    try:
                        delete_customer(STRIPE_SECRET_KEY, customer_id)
                    except StripeError:
                        logger.exception("Could not delete Stripe customer %s after account deletion", customer_id)
                self.send_json(200, {"ok": True})
            except AccountError as error:
                self.send_json(400, {"error": str(error)})
            return
        if parsed.path == "/api/account/state":
            # B8: egen, trängre hink än läsvägarna - den här skriver upp till
            # 200 kB genom det låsta kontolagret för varje anrop.
            if self._rate_limit("state"):
                return
            if not isinstance(payload, dict):
                self.send_json(400, {"error": "Ogiltigt format"})
                return
            try:
                ACCOUNT_STORE.set_synced_state(self._bearer_token(), json.dumps(payload))
                self.send_json(200, {"ok": True})
            except AccountError as error:
                self.send_json(401, {"error": str(error)})
            return
        if parsed.path == "/api/billing/apple/notifications":
            # P02c: App Store Server Notifications V2. Av = vägen finns inte,
            # som adminvägarna utan token. Ingen rate limit, som för Stripes
            # webhook: allt som kommer in är signerat eller avvisas.
            if not APPLE_IAP.enabled:
                self.send_json(404, {"error": "Okänd endpoint"})
                return
            try:
                result = billing_apple.handle_notification(
                    ACCOUNT_STORE, APPLE_NOTIFICATIONS, payload.get("signedPayload"), APPLE_IAP)
            except (billing_apple.AppleJwsError, billing_apple.AppleIapError) as error:
                # Osignerat, fel rot, fel app: 400 - loggat, men aldrig
                # payloaden, som kan vara vad som helst.
                logger.warning("Avvisad Apple-notis: %s", error)
                METRICS.incr("apple_notification_rejected")
                self.send_json(400, {"error": str(error)})
                return
            except Exception:
                # Inget är sparat (transaktionen rullades tillbaka). 500 gör
                # att Apple försöker igen i stället för att händelsen tappas.
                logger.exception("Apple-notis kunde inte behandlas")
                METRICS.incr("apple_notification_errors")
                self.send_json(500, {"error": "Kunde inte behandla händelsen just nu"})
                return
            outcome = result["outcome"]
            if outcome == "unknown_customer":
                # B1:s regel, oförändrad: 200 här vore slutet. Apple försöker
                # igen efter 1, 12, 24, 48 och 72 timmar, och under tiden
                # hinner appens egen anmälan binda köpet till kontot.
                METRICS.incr("apple_notification_unknown_customer")
                logger.error("Apple-notis %s (%s): ingen kundrad - svarar 500 så Apple försöker igen.",
                             result.get("uuid"), result.get("type"))
                self.send_json(500, {"error": "Köpet hör inte ihop med något konto ännu"})
                return
            if outcome == "applied":
                METRICS.incr("apple_notification_applied")
            logger.info("Apple-notis %s (%s/%s): %s", result.get("uuid"), result.get("type"),
                        result.get("subtype"), outcome)
            self.send_json(200, {"received": True, "outcome": outcome})
            return
        if parsed.path == "/api/billing/apple/transaction":
            # P02c: appens egen anmälan av ett köp eller en återställning -
            # transaktionens JWS från StoreKit 2, bunden till DET INLOGGADE
            # kontot och bara om appAccountToken är kontots.
            if not APPLE_IAP.enabled:
                self.send_json(404, {"error": "Okänd endpoint"})
                return
            if self._rate_limit("billing"):
                return
            user_id = ACCOUNT_STORE.user_id_for_token(self._bearer_token())
            if not user_id:
                self.send_json(401, {"error": "Du måste vara inloggad"})
                return
            try:
                result = billing_apple.bind_transaction(ACCOUNT_STORE, user_id, payload.get("jws"), APPLE_IAP)
            except (billing_apple.AppleJwsError, billing_apple.AppleIapError) as error:
                logger.warning("Avvisad Apple-transaktion för konto %s: %s", user_id, error)
                METRICS.incr("apple_transaction_rejected")
                self.send_json(400, {"error": str(error)})
                return
            METRICS.incr("apple_transaction_bound")
            self.send_json(200, {**result, "user": ACCOUNT_STORE.user_for_token(self._bearer_token())})
            return
        if parsed.path == "/api/billing/checkout":
            if self._rate_limit("billing"):
                return
            try:
                user_id, email, customer_id = ACCOUNT_STORE.billing_identity_for_token(self._bearer_token())
                current = ACCOUNT_STORE.user_for_token(self._bearer_token()) or {}
                # J5: VERIFIERAD ADRESS FÖRE KÖP, och den kontrollen ligger
                # FÖRST med flit. Någon som skrev adam@gmial.com och betalade
                # 399 kr kunde varken få kvittot, återställa lösenordet eller
                # nå portalen - och kunde inte heller byta adress. Nu måste
                # adressen bevisas fungera innan pengar byter ägare, och
                # beskedet får inte döljas bakom ett serverkonfigurationsfel
                # kunden ändå inte kan göra något åt. Koden är den klienten
                # visar en "skicka länken igen"-knapp på.
                if not current.get("emailVerified"):
                    self.send_json(403, {
                        "error": "Bekräfta din e-postadress innan du köper Premium - "
                                 "kvittot, lösenordsåterställningen och prenumerationssidan "
                                 "går alla till den adressen.",
                        "code": "EMAIL_NOT_VERIFIED"})
                    return
                price_id = stripe_price_id(payload.get("plan"))
                if not price_id:
                    raise StripeError("Stripe-priser är inte konfigurerade på servern ännu")
                if current.get("subscriptionStatus") in ("active", "trialing", "past_due"):
                    # En andra Checkout ger två prenumerationer. Planbyte
                    # och uppsägning sker i Stripes portal.
                    self.send_json(409, {"error": "Du har redan en prenumeration. Byt plan eller säg upp under Hantera prenumeration.",
                                         "code": "ALREADY_SUBSCRIBED"})
                    return
                if current.get("entitlementSource") == "apple":
                    # P02c: samma sak med en levande App Store-prenumeration.
                    # Två leverantörer för samma Premium är dubbel debitering,
                    # och kunden ska sägas var den befintliga hanteras.
                    self.send_json(409, {"error": "Du har redan en prenumeration via App Store. Hantera den i "
                                                  "iPhonens inställningar under Prenumerationer.",
                                         "code": "ALREADY_SUBSCRIBED"})
                    return
                # B3, ångerrätten. Kryssrutan följer med köpet och sparas med
                # tidsstämpel INNAN sessionen skapas - sanningen läses sedan ur
                # databasen, aldrig ur det klienten råkade skicka. Utan ett
                # aktuellt samtycke blir det ingen Checkout alls: en digital
                # tjänst som levereras direkt får bara undantas från fjorton
                # dagars ångerrätt om kunden uttryckligen avstått den.
                if payload.get("withdrawalConsent") is True:
                    ACCOUNT_STORE.record_withdrawal_consent(user_id, withdrawal.VERSION)
                if not withdrawal.consent_is_current(ACCOUNT_STORE.withdrawal_consent(user_id)["version"]):
                    self.send_json(400, {"error": withdrawal.ERROR_TEXT, "code": withdrawal.ERROR_CODE,
                                         "withdrawal": withdrawal.terms()})
                    return
                if not customer_id:
                    customer_id = create_customer(STRIPE_SECRET_KEY, email, user_id)
                    ACCOUNT_STORE.set_stripe_customer_id(user_id, customer_id)
                url = create_checkout_session(
                    STRIPE_SECRET_KEY, customer_id, price_id,
                    success_url=f"{APP_URL}/?billing=success",
                    cancel_url=f"{APP_URL}/?billing=cancelled",
                    # B1: andra spåret tillbaka till kontot om kundraden brister.
                    user_id=user_id,
                    # B2: bara när Stripe självt sagt att Stripe Tax är aktivt
                    # och priserna är satta inklusive moms - annars vägrar
                    # Stripe skapa sessionen och köpknappen dör för alla.
                    automatic_tax=automatic_tax_allowed(STRIPE_PRICE_CHECK),
                )
                self._matning_checkout(user_id, payload.get("plan"))
                self.send_json(200, {"url": url})
            except (AccountError, StripeError) as error:
                self.send_json(400, {"error": str(error)})
            return
        if parsed.path == "/api/billing/portal":
            if self._rate_limit("billing"):
                return
            try:
                customer_id = ACCOUNT_STORE.stripe_customer_id_for_token(self._bearer_token())
                url = create_portal_session(STRIPE_SECRET_KEY, customer_id, return_url=f"{APP_URL}/")
                self.send_json(200, {"url": url})
            except (AccountError, StripeError) as error:
                self.send_json(400, {"error": str(error)})
            return
        if parsed.path == "/api/products/batch":
            if self._rate_limit("scrape"):
                return
            self._handle_products_batch(payload)
            return
        if parsed.path == "/api/pricing/week":
            if self._rate_limit("pricing"):
                return
            self._handle_pricing_week(payload)
            return
        if parsed.path == "/api/pricing/list":
            if self._rate_limit("pricing"):
                return
            self._handle_pricing_list(payload)
            return
        if parsed.path.startswith("/api/admin/partner"):
            self._handle_admin_partner(parsed.path, payload)
            return
        if parsed.path == "/api/partner/feed":
            # Partnerbutikens egen prisleverans. Autentiseras med partnerns
            # API-nyckel (bara hashen finns hos oss) och går sedan genom
            # EXAKT samma staging/gate/publicering som kedje-API:erna.
            from services.grocery import partners as partner_api
            if self._rate_limit("partner_feed", self._client_ip()):
                return
            db = grocery_api.open_store()
            try:
                partner = partner_api.authenticate_partner(db, self.headers.get("X-Partner-Key", ""))
                if partner is None:
                    self.send_json(401, {"error": "Ogiltig partnernyckel"})
                    return
                store_id = (payload or {}).get("storeId")
                feed_format = str((payload or {}).get("format") or "API").upper()
                try:
                    result = partner_api.ingest_feed(
                        db, partner_id=partner["id"], store_id=int(store_id),
                        format=feed_format, payload=(payload or {}).get("rows") or (payload or {}).get("payload"))
                except PermissionError as error:
                    self.send_json(403, {"error": str(error)})
                    return
                except (ValueError, TypeError) as error:
                    self.send_json(400, {"error": str(error)[:200]})
                    return
                grocery_api.clear_cache()
                self.send_json(200, result)
            finally:
                db.close()
            return
        if parsed.path in ("/api/admin/dabas-enrich", "/api/admin/dabas-lookup"):
            # Dabas-masterdata. enrich: kör kön nu (begränsat antal).
            # lookup: ett GTIN - provider-rad, Dabas-svar och Matjakts
            # normaliserade produkt sida vid sida, för testprodukterna.
            # Nyckeln finns bara i miljön och når aldrig svaret.
            if not self._admin_ok():
                return
            from services.grocery import enrichment as dabas_enrichment
            from services.grocery.providers.dabas import DabasClient, DabasError
            client = DabasClient()
            if not client.configured:
                self.send_json(503, {"error": "DABAS_API_KEY är inte satt i miljön"})
                return
            db = grocery_api.open_store()
            try:
                if parsed.path == "/api/admin/dabas-enrich":
                    limit = int((payload or {}).get("limit") or 50)
                    summary = dabas_enrichment.run_enrichment(db, client, limit=min(limit, 500))
                    grocery_api.clear_cache()
                    self.send_json(200, summary)
                    return
                gtin = str((payload or {}).get("gtin") or "")
                try:
                    dabas_product = client.get_product(gtin)
                except DabasError as error:
                    self.send_json(200, {"gtin": gtin, "dabas": None, "error": str(error)[:200]})
                    return
                existing = db._find_product_by_gtin(dabas_product.gtin) if dabas_product else None
                merged = (dabas_enrichment.merge_fields(existing, dabas_product)
                          if existing and dabas_product else None)
                self.send_json(200, {
                    "gtin": gtin,
                    "provider": existing.to_dict() if existing else None,
                    "dabas": json.loads(dabas_product.to_json()) if dabas_product else None,
                    "normalized": {k: v for k, v in (merged or {}).items() if k != "dabas_data"},
                })
            finally:
                db.close()
            return
        if parsed.path == "/api/admin/pricing-audit":
            # Releasegatens audit mot PRODUKTIONENS databas: alla recept x
            # ingredienser x släppta kedjor. Tar ~30-90 s. Admin-token.
            if not self._admin_ok():
                return
            from services.grocery.audit import run_pricing_audit
            chains = (payload or {}).get("chains") or list(grocery_api.RELEASED_CHAINS)
            db = grocery_api.open_store()
            rs = recipes_api.open_store()
            started = time.time()
            try:
                result = run_pricing_audit(db, rs, [c for c in chains if c in grocery_api.PROVIDER_STATUS])
            finally:
                db.close(); rs.close()
            _store_pricing_audit_summary(result, "admin", started)
            self.send_json(200, result)
            return
        if parsed.path == "/api/admin/platform-activate":
            # Hela aktiveringen i ett anrop: registersynk + första referens-
            # publicering + (valfritt) nattjobben för de släppta kedjorna nu.
            if not self._admin_ok():
                return
            from services.grocery.publish import backfill_reference_prices
            from services.grocery.register import sync_store_register
            result = {}
            db = grocery_api.open_store()
            try:
                if PRIMAT_API_KEY and (payload or {}).get("registerSync", True):
                    try:
                        result["registerSync"] = sync_store_register(db, PRIMAT_API_KEY)
                    except Exception as error:
                        result["registerSync"] = {"error": str(error)[:200]}
                result["referenceBackfill"] = backfill_reference_prices(db)
            finally:
                db.close()
            grocery_api.clear_cache()
            if (payload or {}).get("startImports"):
                started = []
                # D11b: de SLÄPPTA kedjorna, inte en lista skriven när det var
                # tre. ICA släpptes i D11 och den här raden hoppade tyst över
                # den - "aktivera allt" startade import för tre kedjor av fyra.
                for chain in grocery_api.RELEASED_CHAINS:
                    started.append({chain: grocery_importer.start(chain)})
                result["imports"] = started
            self.send_json(200, result)
            return
        if parsed.path == "/api/admin/store-register-sync":
            # Nationella butiksregistret: alla svenska butiker (sex kedjor,
            # ~2 800 rader) in i grocery_stores i en körning. Veckosyssla,
            # inte nattlig - butiker byter inte adress varje dag, och
            # körningen kostar ~2 800 rader av Primat-dygnskvoten.
            if not self._admin_ok():
                return
            if not PRIMAT_API_KEY:
                self.send_json(503, {"error": "PRIMAT_API_KEY är inte satt"})
                return
            try:
                from services.grocery.register import sync_store_register
                db = grocery_api.open_store()
                try:
                    summary = sync_store_register(db, PRIMAT_API_KEY)
                finally:
                    db.close()
                grocery_api.clear_cache()
                self.send_json(200, summary)
            except Exception as error:
                logger.exception("Butiksregistersynken misslyckades")
                self.send_json(502, {"error": str(error)[:200]})
            return
        if parsed.path == "/api/admin/grocery-import":
            if not self._admin_ok():
                return
            chain = (payload or {}).get("chain")
            # ALL_STORES, not DEFAULT_STORES: an admin may refresh ICA by
            # hand. The scheduler still cannot reach it (see importer's
            # MANUAL_ONLY_STORES), which is the distinction that matters.
            if chain not in grocery_importer.ALL_STORES:
                self.send_json(400, {"error": f"Okänd kedja. Välj en av "
                                              f"{sorted(grocery_importer.ALL_STORES)}"})
                return
            per_category = (payload or {}).get("perCategory")
            if per_category is not None and (isinstance(per_category, bool) or not isinstance(per_category, int)
                                             or not 1 <= per_category <= 500):
                # 0 gjorde en full körning "partiell" och kringgick 30 %-regeln.
                self.send_json(400, {"error": "perCategory måste vara ett heltal 1-500"})
                return
            store = (payload or {}).get("store")
            if store is not None and (not isinstance(store, (str, int)) or len(str(store)) > 40):
                self.send_json(400, {"error": "store måste vara ett butiks-id"})
                return
            self.send_json(200, grocery_importer.start(
                chain, store_id=str(store) if store is not None else None,
                limit_per_category=per_category))
            return
        if parsed.path == "/api/analytics/event":
            if self._rate_limit("analytics"):
                return
            self._handle_analytics_event(payload)
            return
        if parsed.path == "/api/savings/week":
            # J3: veckans besparing skrivs ner när veckan är handlad. En rad
            # per konto och vecka - skrivs samma vecka om (byten, ändrad
            # lista) ersätts raden i stället för att läggas till, annars
            # växer "sparat i september" med varje omräkning.
            if self._rate_limit("state"):
                return
            user_id = ACCOUNT_STORE.user_id_for_token(self._bearer_token())
            if not user_id:
                self.send_json(401, {"error": "Du måste vara inloggad"})
                return
            if not isinstance(payload, dict):
                self.send_json(400, {"error": "Ogiltig kropp"})
                return
            try:
                self.send_json(200, SAVINGS.record_week(
                    user_id,
                    week_key=payload.get("weekKey"),
                    cheapest_total=payload.get("cheapestTotal"),
                    priciest_total=payload.get("priciestTotal"),
                    saved=payload.get("savedKr"),
                    chain=payload.get("chain")))
            except Exception:
                logger.exception("Kunde inte spara veckans besparing")
                self.send_json(503, {"error": "Kunde inte spara just nu"})
            return
        if parsed.path == "/api/account/marketing":
            # Tacka ja/nej till utskick från Konto-vyn. Servern äger svaret.
            if self._rate_limit("state"):      # B8: skrivväg genom kontolagret
                return
            try:
                user = ACCOUNT_STORE.set_marketing_consent_for_token(
                    self._bearer_token(), bool((payload or {}).get("consent")))
                self.send_json(200, {"user": user})
            except AccountError as error:
                self.send_json(401, {"error": str(error)})
            return
        if parsed.path == "/api/admin/mailing":
            # preview: skicka ett exempel till en adress (kräver bara SMTP).
            # run: kör dagens utskick nu (respekterar alla spärrar).
            if not self._admin_ok():
                return
            action = (payload or {}).get("action")
            try:
                if action == "preview":
                    self.send_json(200, MAILINGS.preview(str((payload or {}).get("kind") or ""),
                                                         str((payload or {}).get("email") or "")))
                elif action == "run":
                    self.send_json(200, MAILINGS.run_due())
                else:
                    self.send_json(400, {"error": "action ska vara preview eller run"})
            except (ValueError, RuntimeError, MailError) as error:
                self.send_json(400, {"error": str(error)})
            return
        if parsed.path == "/api/feedback":
            # Anonym testarfeedback. Rate-limitad så den inte blir en
            # skrivbar soptunna, gated som allt annat under utvecklingen.
            if self._rate_limit("feedback", self._client_ip()):
                return
            try:
                ACCOUNT_STORE.add_feedback(str((payload or {}).get("screen") or ""),
                                           str((payload or {}).get("text") or ""))
                self.send_json(200, {"ok": True})
            except AccountError as error:
                self.send_json(400, {"error": str(error)})
            return
        self.send_json(404, {"error": "Okänd endpoint"})

    # Prices are capped per request so one call can't walk the whole
    # database: a week's list is ~20-40 lines, and anything far beyond that
    # is a mistake or an abuse, not a shopping list.
    MAX_PRICING_ITEMS = 80

    # A week is at most 7 dinners; anything far beyond that in one request
    # is a mistake, not a menu.
    MAX_PRICING_RECIPES = 14

    def _recipe_items(self, payload):
        """Aggregates {recipeIds, people} into priced shopping lines, server
        side, from the recipe bank's own structured ingredients.

        This is the honest path for recipes: the client sends WHICH recipes
        and for HOW MANY people, and the amounts come from the same rows the
        recipe page shows - not from a hand-maintained quantity table in the
        frontend that new recipes were never added to (which is how a week of
        database recipes priced as an empty list). Returns (items, error);
        (None, None) means the payload isn't recipe-shaped at all."""
        raw_ids = payload.get("recipeIds")
        if not isinstance(raw_ids, list) or not raw_ids:
            return None, None
        if len(raw_ids) > self.MAX_PRICING_RECIPES:
            return None, f"För många recept (max {self.MAX_PRICING_RECIPES})"
        try:
            people = max(1, min(int(payload.get("people") or 4), 20))
        except (TypeError, ValueError):
            people = 4
        totals = {}
        store = recipes_api.open_store()
        try:
            for raw_id in raw_ids[: self.MAX_PRICING_RECIPES]:
                recipe = store.get(clean_text(str(raw_id)))
                if not recipe:
                    # An unknown id is skipped, not fatal: the client may hold
                    # a stale week from before a recipe was retired.
                    continue
                servings = recipe.get("servings") or 4
                scale = people / servings
                for ingredient in recipe.get("ingredients", []):
                    if ingredient.get("pantryStaple") or ingredient.get("optional"):
                        continue
                    name = ingredient["name"]
                    # `if ... is not None`, inte `or`: en 0-mängd är noll,
                    # inte "en hel enhet" - klientens ?? behåller 0 och båda
                    # aggregaten måste säga samma sak.
                    amount = (ingredient.get("amount") if ingredient.get("amount") is not None else 1) * scale
                    unit = ingredient.get("unit") or "st"
                    row = totals.setdefault(name, {"name": name, "amount": 0.0, "unit": unit})
                    # Mixed units for the same name (400 g + 2 st) can't be
                    # summed; keep the first unit's line and add a separate
                    # line for the other so nothing silently disappears.
                    if row["unit"] != unit:
                        row = totals.setdefault(f"{name}||{unit}",
                                                {"name": name, "amount": 0.0, "unit": unit})
                    row["amount"] += amount
        finally:
            store.close()
        if not totals:
            return None, "Inga av recepten finns i receptbanken"
        return list(totals.values()), None

    def _pricing_items(self, payload):
        """Normalises the week's summed ingredient lines, dropping anything
        that isn't a usable {name, amount, unit}. Returns (items, error)."""
        if not isinstance(payload, dict):
            return None, "Ogiltig begäran"
        # Recipe ids take precedence: the server's own aggregation of its own
        # recipe rows beats whatever the client could reconstruct.
        recipe_items, recipe_error = self._recipe_items(payload)
        if recipe_error:
            return None, recipe_error
        if recipe_items is not None:
            extra = payload.get("items") if isinstance(payload.get("items"), list) else []
            merged = recipe_items + [e for e in extra if isinstance(e, dict)]
            payload = dict(payload, items=merged)
        raw_items = payload.get("items") or payload.get("varor")
        if not isinstance(raw_items, list) or not raw_items:
            return None, "items saknas"
        if len(raw_items) > self.MAX_PRICING_ITEMS:
            return None, f"För många varor (max {self.MAX_PRICING_ITEMS})"
        items = []
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            name = clean_text(str(entry.get("name") or entry.get("namn") or ""))[:120]
            if not name:
                continue
            try:
                amount = float(entry.get("amount") if entry.get("amount") is not None
                               else entry.get("total") or 0)
            except (TypeError, ValueError):
                amount = 0.0
            # Ändlig och rimlig, annars 400: 1e308 gick tidigare hela vägen in
            # i motorn och kom ut som "Prisdatabasen är inte tillgänglig".
            if not math.isfinite(amount) or amount < 0 or amount > 1_000_000:
                return None, f"Ogiltig mängd för {name[:40]}"
            unit = clean_text(str(entry.get("unit") or entry.get("enhet") or "st"))[:20] or "st"
            items.append({"name": name, "amount": amount, "unit": unit})
        # Varor användaren aktivt tagit bort ur sin lista ("finns hemma",
        # "redan köpt"). The recipeIds path re-aggregates the week server
        # side, so a client-side removal MUST be honoured here - otherwise
        # the store comparison keeps pricing food the user isn't buying.
        excluded = payload.get("excludeItems")
        if isinstance(excluded, list) and excluded:
            drop = {clean_text(str(name)).casefold()
                    for name in excluded[:self.MAX_PRICING_ITEMS] if isinstance(name, str)}
            kept = [item for item in items if item["name"].casefold() not in drop]
            if kept != items:
                # Everything removed is a valid list, not an error: the
                # comparison layer already answers an empty week honestly.
                return kept, None
        if not items:
            return None, "Inga giltiga varor"
        return items, None

    def _handle_admin_partner(self, path, payload):
        """Internt adminlager för butikspartner - översikt, teckning,
        aktivering/paus/uppsägning, feedinmatning och statistik. Admin-
        token, aldrig publikt. Betalning påverkar aldrig rankingen: det
        här lagret styr LEVERANSRÄTT, inte prisresultat."""
        if not self._admin_ok():
            return
        from services.grocery import partners as partner_api
        payload = payload or {}
        db = grocery_api.open_store()
        try:
            if path == "/api/admin/partner-overview":
                self.send_json(200, {"stores": partner_api.admin_overview(db),
                                     "partners": [dict(row) for row in db.list_partners()]})
                return
            if path == "/api/admin/partner":
                action = str(payload.get("action") or "")
                if action == "create":
                    result = partner_api.create_partner(
                        db, kind=str(payload.get("kind") or "PER_STORE"),
                        name=clean_text(str(payload.get("name") or "")),
                        chain=payload.get("chain"),
                        store_external_ids=[str(s) for s in (payload.get("storeIds") or [])],
                        plan_code=str(payload.get("planCode") or "matjakt_butik"),
                        contact_email=payload.get("contactEmail"))
                elif action in ("activate", "pause", "cancel", "pending"):
                    status = {"activate": "ACTIVE", "pause": "PAUSED",
                              "cancel": "CANCELLED", "pending": "PENDING"}[action]
                    result = partner_api.set_status(db, int(payload.get("partnerId")), status)
                else:
                    self.send_json(400, {"error": "action måste vara create/activate/pause/cancel/pending"})
                    return
                grocery_api.clear_cache()
                self.send_json(200, result)
                return
            if path == "/api/admin/partner-feed":
                result = partner_api.ingest_feed(
                    db, partner_id=int(payload.get("partnerId")), store_id=int(payload.get("storeId")),
                    format=str(payload.get("format") or "JSON").upper(),
                    payload=payload.get("rows") if payload.get("rows") is not None else payload.get("payload"))
                grocery_api.clear_cache()
                self.send_json(200, result)
                return
            if path == "/api/admin/partner-stats":
                store_id = int(payload.get("storeId"))
                self.send_json(200, {"storeId": store_id,
                                     "days": int(payload.get("days") or 30),
                                     "stats": db.partner_stats(store_id, int(payload.get("days") or 30))})
                return
            self.send_json(404, {"error": "Okänd partner-endpoint"})
        except PermissionError as error:
            self.send_json(403, {"error": str(error)})
        except (ValueError, TypeError, KeyError) as error:
            self.send_json(400, {"error": str(error)[:200]})
        except Exception:
            logger.exception("Partneradmin misslyckades")
            self.send_json(500, {"error": "Partneradmin misslyckades"})
        finally:
            db.close()

    def _handle_pricing_week(self, payload):
        """Real checkout cost for a week's list, per chain, from Matjakt's own
        price database - not an estimate and not a live scrape.

        Never invents a price: an ingredient with no confident product match
        comes back in missingItems and lowers that chain's coverage. The
        comparison is allowed to stay undecided (cheapestChain null with a
        reason) rather than claim a cheapest chain the data can't support."""
        plan = plan_features.plan_for_user(ACCOUNT_STORE.user_for_token(self._bearer_token()))
        if self._paywall_refuses_week(plan, payload):
            return
        items, error = self._pricing_items(payload)
        if error:
            self.send_json(400, {"error": error})
            return
        chains = payload.get("chains") or payload.get("butiker")
        chains = [clean_text(str(c)) for c in chains if str(c).strip()] if isinstance(chains, list) else None
        pantry = payload.get("pantry") if isinstance(payload.get("pantry"), dict) else None
        store_selection = _store_selection_param(payload)
        try:
            result = grocery_api.price_week(items, chains, pantry,
                                            store_selection=store_selection)
            for gate in (paywall.ALL_STORE_PRICES, paywall.STORE_COMPARISON):
                if gate and gate.blocks(plan):
                    result = mask_pricing_for_free(result)
                    break
            # En prissatt vecka ÄR en skapad vecka: aktiveringssignalen (H5:s
            # hänvisningsbelöning hänger på den). Kroken är avsiktligt här -
            # efter att veckan lyckats, före svaret. Den ger INGEN Premium:
            # J3:s sju dagar togs bort 2026-09-19 (J3b, ingen automatisk trial).
            self._record_first_week()
            self.send_json(200, result)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            raise   # klienten gav upp - inget prisfel, _guarded tar det tyst
        except Exception:
            logger.exception("Prissättning av veckan misslyckades")
            self.send_json(503, {"error": "Prisdatabasen är inte tillgänglig just nu"})

    # J3: krokar som körs när ett konto skapar sin FÖRSTA vecka.
    # H5 hänger hänvisningsbelöningen här: den som bjöd in får sin månad när
    # den INBJUDNA skapat sin första vecka - inte när hon registrerade sig.
    # Villkoret är arbete, inte en e-postadress.
    #
    # Lagret slås upp VID ANROPET (lambdan), inte vid import. Annars pekar
    # kroken på den anslutning som råkade finnas när modulen lästes in, och
    # ett test som byter ut lagret måste bygga om kroken - varpå den här
    # raden aldrig prövas av något test.
    ACTIVATION_HOOKS = (billing_referral.activation_hook(lambda: PREMIUM_CODES),)

    def _record_first_week(self):
        """Aktiveringssignalen. Får ALDRIG kasta: det här är en belöningsväg,
        och en trasig belöning får inte bli ett trasigt prissvar."""
        try:
            user_id = ACCOUNT_STORE.user_id_for_token(self._bearer_token())
        except Exception:
            logger.exception("Kunde inte slå upp kontot för aktiveringssignalen")
            return
        if not user_id:
            return          # anonym vecka: inget konto att belöna
        billing_activation.on_first_week(ACCOUNT_STORE, user_id,
                                         hooks=self.ACTIVATION_HOOKS)

    def _paywall_refuses_week(self, plan, payload):
        """Grindarna som går att ställa på KROPPEN, före allt arbete.

        Båda är riktiga spärrar och ingen av dem beror på att klienten ritar
        ut ett lås: antalet middagar räknas ur recipeIds, och veckotypen är
        den klienten själv säger sig ha byggt. Skickar svaret själv och
        returnerar True när begäran nekats.

        Att kontrollen ligger FÖRE `_pricing_items` är med flit: en vecka som
        inte får prissättas ska kosta servern en jämförelse, inte en
        aggregering av sju recept."""
        if not isinstance(payload, dict):
            return False
        recipe_ids = payload.get("recipeIds")
        dinners = len(recipe_ids) if isinstance(recipe_ids, list) else 0
        if (paywall.SEVEN_DINNERS and dinners > paywall.dinner_limit(plan)
                and paywall.SEVEN_DINNERS.blocks(plan)):
            self.send_json(403, paywall.SEVEN_DINNERS.denial(
                maxDinners=paywall.dinner_limit(plan)))
            return True
        week_gate = paywall.week_type_gate(payload.get("weekType"))
        if week_gate and week_gate.blocks(plan):
            self.send_json(403, week_gate.denial())
            return True
        return False

    def _handle_pricing_list(self, payload):
        """One chain's store-specific shopping list: the actual products to
        put in the basket, with image, pack size, package count and price."""
        user = ACCOUNT_STORE.user_for_token(self._bearer_token())
        plan = plan_features.plan_for_user(user)
        # Samma middagstak som veckoprissättningen: annars vore listvägen en
        # bakdörr till sjudagarsveckans riktiga priser.
        if self._paywall_refuses_week(plan, payload):
            return
        items, error = self._pricing_items(payload)
        if error:
            self.send_json(400, {"error": error})
            return
        chain = clean_text(str(payload.get("chain") or payload.get("butik") or ""))
        if not chain:
            self.send_json(400, {"error": "chain saknas"})
            return
        pantry = payload.get("pantry") if isinstance(payload.get("pantry"), dict) else None
        store_selection = _store_selection_param(payload)
        if paywall.ALL_STORE_BASKETS and paywall.ALL_STORE_BASKETS.blocks(plan):
            # Which chain is Free allowed? The cheapest qualified one for
            # THIS list - decided by the same real comparison, server-side.
            # Anything else answers with a lock, not with data: a paywall
            # that only hides pixels is not a paywall.
            week = grocery_api.price_week(items, None, pantry,
                                          store_selection=store_selection)
            allowed_chain = _free_chain_for(week)
            if chain != allowed_chain:
                self.send_json(403, paywall.ALL_STORE_BASKETS.denial(freeChain=allowed_chain))
                return
        try:
            self.send_json(200, grocery_api.shopping_list(
                items, chain, pantry,
                external_store_id=store_selection.get(chain) if store_selection else None))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            raise
        except Exception:
            logger.exception("Inköpslista misslyckades för %s", chain)
            self.send_json(503, {"error": "Prisdatabasen är inte tillgänglig just nu"})

    # ---- I7: mätningens inkoppling -----------------------------------------
    # Serversidan av produktmätningen. Varje hanterare ovan har EN rad som
    # kallar hit; logiken ligger här så att ingen av dem växer. Allt är
    # best-effort: mätning som fäller en betalning eller en inbjudan är värre
    # än ingen mätning alls, så varje anrop är inneslutet i try/except.

    def _matning(self, event: str, user_id=None):
        try:
            ANALYTICS.record(event, user_id=user_id)
        except Exception:
            logger.exception("Kunde inte räkna händelsen %s", event)

    def _matning_konto_id(self):
        try:
            return ACCOUNT_STORE.user_id_for_token(self._bearer_token())
        except Exception:
            return None

    def _matning_hushall(self, path: str, status: int):
        """Inbjudan skickad respektive accepterad. Alla /api/household-vägar
        går genom _handle_household, så hela hushållsmätningen hakar i på ett
        ställe - hushållstjänstens egen router är orörd.

        Bara 2xx räknas. En inbjudan som nekades på rate limit eller saknat
        hushåll är inte en skickad inbjudan, och ett tal som räknar försök
        ser ut som tillväxt när det är en bugg."""
        if not 200 <= int(status) < 300:
            return
        event = {"/api/household/invite": "inbjudan_skickad",
                 "/api/household/join": "inbjudan_accepterad"}.get(path)
        if event:
            self._matning(event, user_id=self._matning_konto_id())

    def _matning_checkout(self, user_id, plan):
        """Kassan öppnad, och vilken plan som valdes. Planen mäts HÄR och inte
        i klienten: det klienten säger att den valde och det servern skapade en
        session för är inte nödvändigtvis samma sak, och det är serverns
        version som blir en faktura."""
        self._matning("checkout_startad", user_id=user_id)
        vald = {"yearly": "plan_vald_ar", "monthly": "plan_vald_manad"}.get(str(plan or ""))
        if vald:
            self._matning(vald, user_id=user_id)

    def _matning_betalning(self, outcome, event_type, data, customer_id):
        """Betalningen genomförd, och uppsägningen påbörjad.

        Bara `applied` räknas - en duplicerad webhook är samma betalning en
        gång till, och Stripe återlevererar gärna. Uppsägningen sker i Stripes
        portal och syns bara som `cancel_at_period_end`; att räkna en öppnad
        portal som en uppsägning hade räknat varje kortbyte som ett tapp."""
        if outcome != "applied":
            return
        user_id = self._matning_konto_for_kund(customer_id)
        status = data.get("status") if isinstance(data, dict) else None
        if event_type == "customer.subscription.created" and status in ("active", "trialing"):
            self._matning("betalning_genomford", user_id=user_id)
            self._matning("premium_kop", user_id=user_id)
        if isinstance(data, dict) and data.get("cancel_at_period_end"):
            self._matning("uppsagning_paborjad", user_id=user_id)

    @staticmethod
    def _matning_konto_for_kund(customer_id):
        """Kontot bakom en Stripe-kund. Webhooken har ingen session - utan
        det här blir betalningen en anonym rad i analytics_daily och syns
        aldrig i kohorten som betalade."""
        if not customer_id:
            return None
        try:
            with ACCOUNT_STORE.connection as anslutning:
                rad = anslutning.execute(
                    "SELECT id FROM users WHERE stripe_customer_id = ?", (customer_id,)).fetchone()
            return int(rad["id"]) if rad else None
        except Exception:
            return None

    def _handle_analytics_event(self, payload):
        """Product-event counter. A named event increments a per-day counter;
        with a valid session it is ALSO counted per account and day, which
        is what lets the funnel tell "23 people" from "one person, 23
        clicks" and answer whether anyone comes back in week two. Never a
        timestamp finer than the day, never an IP, never free text (the
        OS/Render's own infrastructure logs may still see the request like
        any other, but this handler adds nothing identifying on top of
        that). Never allowed to affect page functionality - the frontend
        always fires this as a best-effort, catch-and-ignore call."""
        event = payload.get("event") if isinstance(payload, dict) else None
        if event not in ANALYTICS_ALLOWED_EVENTS:
            self.send_json(400, {"error": "Okänt event"})
            return
        user_id = None
        try:
            user_id = ACCOUNT_STORE.user_id_for_token(self._bearer_token())
        except Exception:
            logger.exception("Kunde inte slå upp kontot för en händelse")
        try:
            ANALYTICS.record(event, user_id=user_id)
        except Exception:
            logger.exception("Kunde inte räkna händelsen %s", event)
        # J3: samma aktiveringssignal som den prissatta veckan ger, från det
        # andra hållet. Vilken som kommer först spelar ingen roll -
        # mark_first_week är atomär och belönar bara övergången.
        if event == ACTIVATION_EVENT and user_id:
            billing_activation.on_first_week(ACCOUNT_STORE, user_id,
                                             hooks=self.ACTIVATION_HOOKS)
        self.send_json(200, {"ok": True})

    def _handle_campaigns(self, params):
        user = ACCOUNT_STORE.user_for_token(self._bearer_token())
        if not user or not user.get("premium"):
            self.send_json(403, {"error": "Kampanjer kräver Premium"})
            return
        chain = params.get("butik", [""])[0]
        zip_code = clean_text(params.get("zip", [DEFAULT_ZIP])[0]) or DEFAULT_ZIP
        if chain not in CAMPAIGN_CAPABLE_CHAINS or not re.fullmatch(r"\d{5}", zip_code):
            self.send_json(400, {"error": "Kampanjer stöds just nu bara för Coop och Hemköp"})
            return
        cache_key = f"{chain}:{zip_code}"
        cached, cached_at = KV_CACHE.get("campaigns", cache_key)
        if cached is not None and time.time() - cached_at < CAMPAIGN_CACHE_TTL_SECONDS:
            self.send_json(200, {"butik": chain, "kampanjer": cached}, cache_seconds=CAMPAIGN_CACHE_TTL_SECONDS)
            return
        def _scrape():
            found = []
            page = new_scrape_page()
            try:
                for ingredient in CAMPAIGN_SCAN_INGREDIENTS:
                    cached_ingredient, cached_ingredient_at = cached_products(chain, ingredient, zip_code)
                    if cached_ingredient is not None:
                        products = cached_ingredient
                    else:
                        products = fetch_from_primat(chain, ingredient, zip_code)
                        if not products:
                            try:
                                products = scrape_products(page, chain, ingredient, zip_code)
                            except Exception:
                                logger.exception("Campaign scan failed for %s/%s", chain, ingredient)
                                products = []
                        if products:
                            store_products(chain, ingredient, zip_code, products)
                    on_offer = next((product for product in products if product.get("kampanj") and ingredient.lower() in product["produktnamn"].lower()), None)
                    # Same Primat-first/OFF-fallback/local-icon priority as every
                    # other product image in the app - campaign cards were the one
                    # place this wasn't applied, so a Primat-sourced deal (no image
                    # from Primat itself) would silently render with no picture at
                    # all instead of falling through to Open Food Facts.
                    if on_offer:
                        on_offer = fill_missing_image(on_offer)
                    if on_offer:
                        found.append({"ingrediens": ingredient, **on_offer})
            finally:
                page.close()
            return found

        try:
            deals = run_on_scrape_thread(_scrape)
            KV_CACHE.set("campaigns", cache_key, deals)
            self.send_json(200, {"butik": chain, "kampanjer": deals}, cache_seconds=CAMPAIGN_CACHE_TTL_SECONDS)
        except Exception:
            logger.exception("Campaign scan session failed for %s", chain)
            # A stale cached list (of any age, not just within the normal 1h
            # freshness window - see KV_CACHE.get) is a more honest answer
            # than an outright error when a fresh scan just failed: real
            # deals from earlier today, clearly timestamped, beat nothing.
            stale, stale_at = KV_CACHE.get("campaigns", cache_key)
            if stale is not None:
                self.send_json(200, {"butik": chain, "kampanjer": stale, "senastKantPris": True, "uppdaterad": stale_at}, cache_seconds=0)
            else:
                self.send_json(502, {"error": "Butikens webbsida kunde inte läsas"})

    def _handle_products_batch(self, payload):
        chain = payload.get("butik")
        zip_code = clean_text(str(payload.get("zip") or DEFAULT_ZIP)) or DEFAULT_ZIP
        store_key = store_key_param(payload.get("butiksnyckel"))
        # Used by the store-comparison list, which fetches every nearby
        # branch's own price (not just the chain's generic door - see
        # syncBranchComparison) - with a dozen branches that's a dozen calls,
        # and unlike a single pinned branch's list, scraping can't actually
        # answer any of them differently from each other (a scrape has no
        # concept of "this specific store", only Primat's store_key does -
        # see cache_scope's docstring). Falling through to a real Chromium
        # scrape per branch would be pure waste (identical, non-branch-
        # specific results, N times over) and exactly the kind of repeated
        # heavy-scrape load that caused the OOM this endpoint is guarded
        # against elsewhere - so this flag stops at Primat/cache and skips
        # scraping entirely, leaving unanswered branches to their honest
        # static estimate instead.
        primat_only = bool(payload.get("primatOnly"))
        items = payload.get("varor")
        if chain not in STORE_CONFIG or not re.fullmatch(r"\d{5}", zip_code) or not isinstance(items, list) or not items:
            self.send_json(400, {"error": "Ange butik, giltigt postnummer och en lista med varor"})
            return
        seen, queries = set(), []
        for raw in items:
            query = clean_text(str(raw))[:100]
            if 2 <= len(query) <= 100 and query.lower() not in seen:
                seen.add(query.lower())
                queries.append(query)
        queries = queries[:MAX_BATCH_ITEMS]
        if not queries:
            self.send_json(400, {"error": "Inga giltiga varunamn angavs"})
            return
        # LIVEPRISER ÄR PREMIUM - också på servern. Free får sitt riktiga
        # totalpris och sin lista hos den billigaste butiken ur prisdatabasen
        # (99,7 % täckning); per-vara-hämtning från butikssajterna är
        # Premiums "alla butikers riktiga priser". Utan den här spärren kunde
        # Free byta veckoflik till en låst kedja och få dess priser radvis -
        # och varje sådan flik blev tjugo skrapningar mot 30/min-spärren:
        # 429-stormen i produktionsloggen.
        user = ACCOUNT_STORE.user_for_token(self._bearer_token())
        if paywall.LIVE_PRICES and paywall.LIVE_PRICES.blocks(plan_features.plan_for_user(user)):
            self.send_json(403, paywall.LIVE_PRICES.denial())
            return

        cache_zip = cache_scope(zip_code, store_key)
        results, to_scrape = {}, []
        for query in queries:
            cached, cached_at = cached_products(chain, query, cache_zip)
            if cached is not None:
                results[query] = stamp_match(best_match(cached, query), cached_at)
            else:
                to_scrape.append(query)

        # Primat first for anything not already cached - a fast, ordinary
        # HTTPS call (no headless browser), so it runs inline here rather
        # than through run_on_scrape_thread's Playwright-oriented worker
        # pool. Only queries Primat couldn't answer fall through to scraping
        # (see fetch_from_primat's docstring for why "nothing" and
        # "unreachable" are treated the same way). Each query is guarded by
        # its own lock (see _lock_for_product_key) so a second concurrent
        # request for the same (chain, query, cache_zip) waits and reuses
        # this result instead of re-fetching it too.
        still_to_scrape = []
        for query in to_scrape:
            with _lock_for_product_key((chain, query.lower(), cache_zip)):
                cached, cached_at = cached_products(chain, query, cache_zip)
                if cached is not None:
                    results[query] = stamp_match(best_match(cached, query), cached_at)
                    continue
                primat_products = fetch_from_primat(chain, query, zip_code, store_key=store_key)
                if primat_products:
                    store_products(chain, query, cache_zip, primat_products)
                    results[query] = stamp_match(best_match(primat_products, query), time.time())
                else:
                    still_to_scrape.append(query)
        to_scrape = still_to_scrape

        if to_scrape and primat_only:
            for query in to_scrape:
                results[query] = None
            to_scrape = []

        if to_scrape:
            def _scrape():
                page = new_scrape_page()
                try:
                    for query in to_scrape:
                        with _lock_for_product_key((chain, query.lower(), cache_zip)):
                            # Re-check cache - another request may have
                            # scraped (or Primat-fetched) this exact item
                            # while this one waited for the lock.
                            cached, cached_at = cached_products(chain, query, cache_zip)
                            if cached is not None:
                                results[query] = stamp_match(best_match(cached, query), cached_at)
                                continue
                            try:
                                products = scrape_products(page, chain, query, zip_code)
                            except Exception:
                                logger.exception("Batch scrape failed for %s/%s", chain, query)
                                products = []
                            if products:
                                store_products(chain, query, cache_zip, products)
                                results[query] = stamp_match(best_match(products, query), time.time())
                            else:
                                results[query] = None
                finally:
                    page.close()

            try:
                run_on_scrape_thread(_scrape)
            except Exception:
                logger.exception("Batch scrape session failed for %s", chain)
                for query in to_scrape:
                    results.setdefault(query, None)

        # A query that still has no answer (no confident match, or the fetch
        # itself failed) falls back to whatever was last known for it -
        # of any age, not just within the normal freshness window - labeled
        # "senastKantPris" so the frontend shows "Senast känt pris <tid>"
        # rather than silently passing an old number off as current. Real,
        # honestly-aged data beats an empty "Pris saknas" row when one exists.
        for query, result in results.items():
            if result is None:
                stale, stale_at = stale_products(chain, query, cache_zip)
                if stale is not None:
                    matched = best_match(stale, query)
                    if matched:
                        results[query] = {**stamp_match(matched, stale_at), "senastKantPris": True}

        self.send_json(200, {"butik": chain, "produkter": results})


def _close_thread_browser():
    if getattr(_thread_browser, "browser", None) is not None:
        _thread_browser.browser.close()
        _thread_browser.browser = None
    if getattr(_thread_browser, "playwright", None) is not None:
        _thread_browser.playwright.stop()
        _thread_browser.playwright = None


if __name__ == "__main__":
    print(f"Matjakt API kör på http://{HOST}:{PORT}")
    # Launch each scrape worker thread's own browser in the background at
    # startup rather than waiting for the first request on that thread to pay
    # the 1-3s Chromium cold-start cost.
    for _ in range(MAX_CONCURRENT_SCRAPES):
        _scrape_executor.submit(get_shared_browser)
    # Off unless MATJAKT_GROCERY_SCHEDULE_ENABLED is set, so a local dev run
    # never starts fetching from three chains on its own.
    # The recipe bank is built from committed JSON. Without this a deploy
    # comes up with no recipes at all, since recipes.db is not in the image.
    try:
        imported = recipes_api.bootstrap_if_empty()
        if imported:
            logger.warning("Byggde receptbanken från källfilerna: %d recept", imported)
    except Exception:
        logger.exception("Kunde inte bygga receptbanken")
    # Portion prices on the cards come from the price database, so they are
    # recomputed whenever the server comes up - cheap when nothing changed,
    # and the only way a fresh deploy's cards match the shelves.
    try:
        recipe_prices.reprice_in_background("serverstart")
    except Exception:
        logger.exception("Kunde inte starta receptprissättningen")
    # Releasegatens prisaudit mot den här miljöns data, i bakgrunden efter
    # kallstarten - resultatet i /api/health -> pricingAudit.
    try:
        run_pricing_audit_in_background("serverstart")
    except Exception:
        logger.exception("Kunde inte starta prisauditen")

    GROCERY_SCHEDULER.start()
    MAILINGS.start()
    start_billing_watch()
    WEEKLY_PUSH.start()
    # Förvärm prismotorns ordindex i bakgrunden: kallstarten (indexbygge
    # per kedja, ~2-3 s) ska betalas här vid deploy - inte av första kundens
    # första prisanrop.
    def _prewarm():
        try:
            grocery_api.price_week([{"name": "Mjölk", "amount": 1, "unit": "l"}])
            logger.info("Prismotorn förvärmd")
        except Exception:
            logger.exception("Förvärmningen misslyckades - första anropet betalar i stället")
    threading.Thread(target=_prewarm, name="matjakt-prewarm", daemon=True).start()

    # Stripe-konfigurationen kontrolleras vid varje uppstart: ett pris-id som
    # inte finns (fel värde i miljön, pris utbytt i Stripe) syns i loggen och
    # i /api/health i stället för att upptäckas av den första kunden som
    # försöker köpa just den planen.
    threading.Thread(target=verify_stripe_prices, name="matjakt-stripe-check", daemon=True).start()

    # Nattliga, verifierade säkerhetskopior av alla databaser. Persistens är
    # inte backup - se services/backup.py för de ärliga gränserna och
    # återställningsinstruktionen.
    backup_service.start_nightly(DATA_DIR)
    try:
        SERVER = BoundedThreadingHTTPServer(
            (HOST, PORT), ApiHandler, max_connections=MAX_CONNECTIONS,
            on_refused=lambda: METRICS.incr("connections_refused"))
        logger.info("Anslutningstak: %d samtidiga", MAX_CONNECTIONS)
        SERVER.serve_forever()
    finally:
        for _ in range(MAX_CONCURRENT_SCRAPES):
            _scrape_executor.submit(_close_thread_browser)
        _scrape_executor.shutdown(wait=True)
