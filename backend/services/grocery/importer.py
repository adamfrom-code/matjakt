# -*- coding: utf-8 -*-
"""Runs a collector import inside the running server, in the background.

WHY THIS EXISTS. The Render disk at /app/backend/data persists grocery.db
across deploys and restarts (verified), but nothing ever PUTS anything in it:
backend/data/ is gitignored so no database ships in the image, and the
collectors are CLI scripts that only ever ran on a developer's machine. A
production deploy therefore comes up with an empty, permanently empty price
database - and an empty chain prices a week at 0 kr, which would read as
"cheapest".

A full category walk takes tens of minutes, far longer than any HTTP request
may last, so the trigger starts a background thread and returns immediately.
Progress is readable while it runs.

SAFETY RULES (the same ones the collectors follow):
  - Only ONE import at a time. Two concurrent walks would double the request
    rate against the chains and race on the same SQLite file.
  - A failed or blocked run retains the last published prices and records
    why it stopped.
  - Import is gated by the admin token, never by a user account.
"""

import inspect
import json
import logging
import tempfile
import threading
import time
from dataclasses import asdict

from ..secret_scrub import scrub
from . import api as grocery_api
from . import canary
from . import robots
from .errors import ProviderBlockedError
from .models import RawProduct

# Anropas efter en lyckad import: hook(chain, saved). Servern registrerar
# prisauditen här (services/grocery/audit) - importern kan inte importera
# api_server själv utan cirkel. Ett hook-fel får aldrig fälla importen.
AFTER_IMPORT_HOOKS: list = []

logger = logging.getLogger("matjakt.grocery.importer")

# NATTJOBBETS standardbutiker - INTE en produktbegränsning: start() tar
# store_id som parameter, så vilken svensk butik som helst kan importeras
# (butiksregistret i register.py listar alla ~2 800). Willys/Hemköp är
# nationellt prissatta (verifierat - endpointen ignorerar storeId), så deras
# rad identifierar bara körningen. City Gross prissätter PER BUTIK och 3209
# är TESTMARKNADEN GÄVLES butik - fler CG-butiker importeras efterfrågestyrt
# per användarort när kedjans butiksval släpps i UI:t (prissättningen vägrar
# redan ärligt att visa Gävle-priser under en annan butiks namn, se
# resolve_pricing_store).
DEFAULT_STORES = {
    "Willys": "2132",      # Willys Gävle Gestrike (nationellt pris)
    "Hemköp": "4256",      # Hemköp Uppsala Svava C (nationellt pris)
    "City Gross": "3209",  # City Gross Gävle - testmarknadens butik
}

# ICA can be imported, but ONLY when a person asks for it. Repeated automatic
# fetching trips an AWS WAF challenge, which we do not attempt to solve or
# evade, so ICA is deliberately absent from DEFAULT_STORES (and therefore
# from anything the scheduler can reach) and lives here instead. A run is
# expected to be challenged partway through; only complete runs can change
# the published prices.
#
# Coop och Lidl importeras via Primat-providern (se providers/primat.py för
# hela utredningen: Coops portal är stängd för externa, Lidl publicerar inga
# ordinarie priser). Manuella tills de klarat samma kvalitetsgate som de tre
# befintliga kedjorna - schemaläggaren når dem medvetet inte, och de syns
# inte i appens jämförelse förrän det beslutet fattas separat.
# Även dessa är TESTMARKNADSDEFAULTS, inte begränsningar: admin-endpointen
# tar store_id och Primat-providern listar hela landets butiker.
MANUAL_ONLY_STORES = {
    "ICA": "1003987",      # Maxi ICA Stormarknad Gävle (full täckning hos Primat)
    "Coop": "206403",      # Coop Eken Gävle (full täckning hos Primat)
    "Lidl": "SE0128",      # Lidl Gävle Stiglund (full täckning hos Primat)
}

ALL_STORES = {**DEFAULT_STORES, **MANUAL_ONLY_STORES}

_state = {
    "running": False,
    "chain": None,
    "startedAt": None,
    "finishedAt": None,
    "categoriesDone": 0,
    "categoriesTotal": 0,
    "currentCategory": None,
    "productsSaved": 0,
    "status": "idle",
    "message": None,
}
_lock = threading.Lock()


def status() -> dict:
    with _lock:
        state = dict(_state)
    if state["startedAt"]:
        end = state["finishedAt"] or time.time()
        state["elapsedSeconds"] = round(end - state["startedAt"], 1)
    return state


def _set(**fields):
    with _lock:
        _state.update(fields)


# D9. DOKUMENTERAD RESERVVÄG FÖR DE SKRAPADE KEDJORNA.
#
# Willys, Hemköp och City Gross hämtas från kedjornas egna sidor. Axfood kan
# lägga på samma WAF som ICA redan har, eller skriva ett Disallow i sin
# robots.txt, vilken natt som helst - och då står två av tre släppta kedjor
# still tills någon hinner skriva kod och deploya.
#
# Primat täcker samma kedjor (providers/primat.py: CHAIN_KEYS bär både willys
# och hemkop, och Primat prissätter dem butiksvis). Reservvägen slås på med
# en miljövariabel, utan kodändring och utan deploy:
#
#     MATJAKT_PRIMAT_CHAINS="Willys=2178,Hemköp=4409"
#
# BUTIKS-ID:T MÅSTE STÅ MED, och det är hela poängen med formen: Primats
# butiksregister är en ANNAN nummerrymd än Axfoods. Willys Gävle Gestrike är
# 2132 hos Axfood och något helt annat hos Primat, och ett id ur fel rymd
# hade gett en körning som misslyckas med "butiken finns inte" - en
# reservväg som inte fungerar den natt den behövs. Numret är det Primats
# egen /stores svarar med för kedjan (PrimatProvider.get_stores listar dem,
# med adress och ort, och markerar vilka som har full pristäckning).
#
# Kräver PRIMAT_API_KEY och kostar av dygnskvoten (D5) som varje annan
# Primat-kedja. Avstängd som standard med flit: kedjornas egna sidor är
# gratis och färska, och en reservväg som står påslagen i onödan är en
# kostnad man glömmer att man betalar.
def primat_fallback_stores() -> dict:
    """{"Willys": "2178"} ur MATJAKT_PRIMAT_CHAINS. Tom när den inte är satt."""
    import os
    rå = os.environ.get("MATJAKT_PRIMAT_CHAINS") or ""
    kedjor = {}
    for post in rå.split(","):
        post = post.strip()
        if not post:
            continue
        kedja, _, butik = post.partition("=")
        kedjor[kedja.strip()] = butik.strip()
    return kedjor


def _provider_for(chain: str):
    import os
    reserv = primat_fallback_stores()
    if chain in reserv:
        from .providers.primat import PrimatProvider
        if not os.environ.get("PRIMAT_API_KEY"):
            raise ValueError(f"{chain} är satt till Primat-reservvägen "
                             f"(MATJAKT_PRIMAT_CHAINS) men PRIMAT_API_KEY saknas")
        if not reserv[chain]:
            raise ValueError(f"Primat-reservvägen för {chain} saknar butiks-id. "
                             f"Skriv MATJAKT_PRIMAT_CHAINS=\"{chain}=<primats butiks-id>\" - "
                             f"Primats butiksnummer är inte samma som kedjans egna")
        logger.warning("%s hämtas via Primat-reservvägen (butik %s) i stället för "
                       "kedjans egna sidor - MATJAKT_PRIMAT_CHAINS", chain, reserv[chain])
        return PrimatProvider(chain)
    if chain in ("Coop", "Lidl"):
        # Ingen direktväg finns (Coops portal stängd för externa, Lidl utan
        # publicerade ordinarie priser) - Primat är den utredda och tillåtna
        # källan. Utan nyckel finns ingen väg alls: säg det, gissa inte.
        from .providers.primat import PrimatProvider
        if not os.environ.get("PRIMAT_API_KEY"):
            raise ValueError(f"{chain} importeras via Primat och kräver PRIMAT_API_KEY i miljön")
        return PrimatProvider(chain)
    if chain == "ICA":
        # Primat föredras när nyckeln finns: butiksspecifika priser med GTIN
        # utan att gå i närheten av ICAs WAF. Den gamla skrap-providern
        # lämnas orörd som manuell fallback för miljöer utan nyckel.
        if os.environ.get("PRIMAT_API_KEY"):
            from .providers.primat import PrimatProvider
            return PrimatProvider("ICA")
        from .providers.ica import IcaProvider
        # Butiksuppslag kräver ett postnummer; MANUAL_ONLY_STORES pekar på
        # ICA Kvantum Gävle, så dess postnummer är rätt default. Utan
        # argumentet kraschade varje manuell adminimport med TypeError innan
        # den ens börjat - "started: true" följt av omedelbar failed.
        return IcaProvider(zip_code="80252")
    if chain == "Willys":
        from .providers.willys import WillysProvider
        return WillysProvider()
    if chain == "Hemköp":
        from .providers.hemkop import HemkopProvider
        return HemkopProvider()
    if chain == "City Gross":
        from .providers.citygross import CityGrossProvider
        return CityGrossProvider()
    raise ValueError(f"Ingen importerbar provider för {chain!r}")


def start(chain: str, store_id: str | None = None, limit_per_category: int | None = None) -> dict:
    """Starts an import. Returns immediately; poll status() for progress."""
    with _lock:
        if _state["running"]:
            # One import at a time across ALL chains, not one per chain. Two
            # concurrent walks would write to the same SQLite file and would
            # also double our outbound request rate; the jobs are minutes
            # apart by design, so queuing is not a real cost.
            return {"started": False, "reason": "already_running", "state": dict(_state)}
        _state.update(running=True, chain=chain, startedAt=time.time(), finishedAt=None,
                      categoriesDone=0, categoriesTotal=0, currentCategory=None,
                      productsSaved=0, status="running", message=None)

    thread = threading.Thread(target=_run, args=(chain, store_id, limit_per_category),
                              name=f"grocery-import-{chain}", daemon=True)
    thread.start()
    return {"started": True, "chain": chain}


class _CatalogueRejected(Exception):
    """Abort the catalogue transaction while keeping the result for the run log."""


def _save_store(db, store):
    from .register import CHAIN_PRICE_PROVIDER, CHAIN_PRICING_SCOPE

    known = db.get_store(chain=store.chain, external_store_id=store.external_store_id)
    return db.upsert_store(
        chain=store.chain, external_store_id=store.external_store_id, name=store.name,
        city=store.city or (known.city if known else None),
        postal_code=store.postal_code or (known.postal_code if known else None),
        address=store.address or (known.address if known else None),
        latitude=store.latitude if store.latitude is not None else (known.latitude if known else None),
        longitude=store.longitude if store.longitude is not None else (known.longitude if known else None),
        active=store.active, provider=CHAIN_PRICE_PROVIDER.get(store.chain),
        pricing_scope=CHAIN_PRICING_SCOPE.get(store.chain))


def _save_direct_store_register(db, priced_store, stores):
    # The source already returned these stores during the import. Reuse
    # their geography when the national Primat register is unavailable.
    registered = {" ".join(row.name.casefold().split()): row.external_store_id
                  for row in db.list_stores(chain=priced_store.chain)}
    for store in stores:
        if store.chain != priced_store.chain or store.external_store_id == priced_store.external_store_id:
            continue
        if store.latitude is None or store.longitude is None or not store.name.strip():
            continue
        if not (55 <= store.latitude <= 70 and 10 <= store.longitude <= 25):
            continue
        name = " ".join(store.name.casefold().split())
        if registered.get(name, store.external_store_id) == store.external_store_id:
            _save_store(db, store)
            registered[name] = store.external_store_id


def _publish_catalogue(db, run_id, store, source, incoming, found, *, partial, stores):
    from .publish import publish_run

    chain = store.chain
    try:
        # Keep network waits outside SQLite's write lock. Once the source
        # has finished, commit the product identities, prices and run
        # status in the same transaction.
        with db.bulk_transaction():
            db_store = _save_store(db, store)
            if source.split(":", 1)[0].casefold() in {"willys", "hemköp", "citygross", "city gross"}:
                _save_direct_store_register(db, store, stores)
            db.connection.execute("UPDATE grocery_collector_runs SET store_id = ? WHERE id = ?",
                                  (db_store.id, run_id))
            for line in incoming:
                raw = RawProduct(**json.loads(line))
                if raw.chain != chain or str(raw.store_id) != store.external_store_id:
                    raise ValueError(f"Källans prisrad tillhör en annan butik än {chain} {store.external_store_id}")
                product = db.find_or_create_product(raw)
                db.stage_price(
                    run_id=run_id, store_id=db_store.id, product_id=product.id,
                    regular_price=raw.regular_price, campaign_price=raw.campaign_price,
                    member_price=raw.member_price, multibuy_price=raw.multibuy_price,
                    unit_price=raw.unit_price, currency=raw.currency,
                    source_url=raw.source_url, source=source,
                    valid_to=raw.campaign_valid_to, fetched_at=raw.fetched_at)

            outcome = publish_run(db, run_id, db_store.id, chain, source=source, partial=partial)
            if not outcome["published_ok"]:
                raise _CatalogueRejected
            db.finish_collector_run(run_id, status="success", products_found=found,
                                    prices_updated=outcome["published"])
    except _CatalogueRejected:
        db.record_run_gate(run_id, rows_staged=outcome["staged"], gate_percent=outcome["gatePercent"],
                           published=False, message=outcome["message"])
        db.finish_collector_run(run_id, status="failed", products_found=found,
                                errors=1, error_message=outcome["message"])
    return outcome


def _run(chain: str, store_id: str | None, limit_per_category: int | None):
    try:
        provider = _provider_for(chain)
        # Reservvägens butiks-id vinner över kedjans eget: numren kommer ur
        # olika register (se primat_fallback_stores). Ett uttryckligt
        # store_id från anroparen vinner över båda.
        store_id = store_id or primat_fallback_stores().get(chain) or ALL_STORES.get(chain)
        if not store_id:
            raise ValueError(f"Ingen butik angiven för {chain!r}")

        db = grocery_api.open_store()
        run_record = db.start_collector_run(chain=chain)
        blocked_message = None
        saved = 0
        found = 0
        try:
            # D9. ROBOTS.TXT FÖRST, FÖRE ETT ENDA PRODUKTANROP.
            # Kontrollen ligger här och inte i providern därför att det är
            # HÄR körningen finns: ett förbud ska bli en körning med status
            # och orsak, inte ett undantag som ingen ser. Hämtningen loggas
            # varje gång, också när svaret är ja - det är den loggen som
            # svarar på "vad sa deras robots.txt den natten?".
            robots.ensure_allowed(provider)
            stores = provider.get_stores()
            store = next((s for s in stores if s.external_store_id == str(store_id)), None)
            if store is None:
                raise ValueError(f"Butik {store_id!r} finns inte hos {chain}")
            source = f"{getattr(provider, 'name', chain.lower())}:{store.external_store_id}"
            with tempfile.SpooledTemporaryFile(max_size=1 << 20, mode="w+t", encoding="utf-8") as incoming:
                def buffer_batch(batch):
                    nonlocal found
                    for raw in batch:
                        incoming.write(json.dumps(asdict(raw)) + "\n")
                        found += 1
                    _set(productsSaved=found)

                try:
                    leftover = _collect(provider, str(store_id), limit_per_category, buffer_batch)
                except ProviderBlockedError as blocked:
                    blocked_message = scrub(str(blocked))[:300] or "Källan avbröt importen"
                    leftover = blocked.partial_products
                if leftover:
                    buffer_batch(leftover)

                failed_categories = list(getattr(provider, "failed_categories", None) or [])
                if failed_categories and not blocked_message:
                    blocked_message = (f"{len(failed_categories)} kategori(er) kunde inte hämtas: "
                                       f"{', '.join(failed_categories[:3])}{'…' if len(failed_categories) > 3 else ''}")
                if blocked_message:
                    logger.warning("%s: %s", chain, blocked_message)
                    db.record_run_gate(run_record.id, rows_staged=0, gate_percent=None,
                                       published=False, message=blocked_message)
                    db.finish_collector_run(run_record.id, status="blocked", products_found=found,
                                            errors=1, error_message=blocked_message)
                    _set(running=False, finishedAt=time.time(), productsSaved=0,
                         status="blocked", message=blocked_message)
                    return

                incoming.seek(0)
                outcome = _publish_catalogue(db, run_record.id, store, source, incoming, found,
                                             partial=limit_per_category is not None, stores=stores)

            saved = outcome["published"]
            status_text = "done" if outcome["published_ok"] else "failed"
            gate_message = outcome["message"]
            if outcome["published_ok"] and saved:
                # D10. KANARIEFÅGELN, DIREKT EFTER PUBLICERINGEN.
                # Gaten har räknat rader och medianpris; ingen av dem har
                # tittat på en vara någon känner igen. Kollen läser den
                # publicerade prisbilden - alltså det kunderna får - och
                # loggar. Den fäller ALDRIG körningen: vi vet att varan ser
                # fel ut, inte vilken av de två siffrorna som är sann, och
                # att kasta en hel natts katalog på en enda rad vore att
                # göra mer skada än fyndet är värt. Larmet går via
                # driftkollen (alerts.evaluate).
                try:
                    canary.log_result(canary.check(db, chain))
                except Exception:
                    logger.exception("Kanariekollen för %s kunde inte köras", chain)
        except robots.RobotsDisallowedError as förbud:
            # D9. ETT NEJ ÄR ETT SVAR, INTE EN KRASCH.
            # Kedjan har sagt ifrån i sin robots.txt. Körningen avslutas som
            # misslyckad med regeln som orsak - ingen traceback, inget
            # publiceringsförsök, ingenting hämtat. Att det blir "failed" och
            # inte "blocked" är avsiktligt: blocked är ett förväntat och
            # hanterat utfall som med flit INTE larmar (se
            # api.FAILED_ATTEMPT_STATUSES), och ett förbud måste nå en
            # människa samma morgon.
            logger.error("%s: %s", chain, förbud)
            db.finish_collector_run(run_record.id, status="failed",
                                    products_found=0, prices_updated=0, errors=1,
                                    error_message=scrub(str(förbud))[:300])
            try:
                db.clear_staging(run_record.id)
            except Exception:
                logger.exception("Kunde inte städa staging för körning %s", run_record.id)
            _set(running=False, finishedAt=time.time(), productsSaved=0, status="failed",
                 message=str(förbud)[:300])
            return
        except Exception as error:
            # Utan denna hoppade varje oväntad krasch (get_stores-fel, okänd
            # butik, providerbugg) över finish_collector_run och lämnade
            # raden som evig fantom-"running" i adminpanelen, med lastRun
            # olöst för alltid. ProviderBlockedError fångas redan i den inre
            # hanteringen; det här är allt annat.
            logger.exception("%s-importen kraschade", chain)
            db.finish_collector_run(run_record.id, status="failed",
                                    products_found=found, errors=1, error_message=scrub(str(error))[:300])
            try:
                db.clear_staging(run_record.id)   # staging städas även på kraschvägen
            except Exception:
                logger.exception("Kunde inte städa staging för körning %s", run_record.id)
            grocery_api.clear_cache()
            _set(running=False, finishedAt=time.time(), productsSaved=0, status="failed",
                 message=str(error)[:300])
            return
        finally:
            db.close()

        # New prices must be visible immediately, not after the read cache TTL.
        grocery_api.clear_cache()
        _set(running=False, finishedAt=time.time(), productsSaved=saved,
             status=status_text, message=gate_message)
        logger.info("Import klar för %s: %d produkter", chain, saved)
        if saved:
            # Fresh shelf prices should reach the recipe cards without a
            # redeploy. Guarded: the grocery stack must work even where the
            # recipes service is absent, and a reprice failure is a stale
            # card, never a failed import.
            try:
                from ..recipes import prices as recipe_prices
                recipe_prices.reprice_in_background(f"import {chain}")
            except Exception:
                logger.exception("Kunde inte starta receptprissättningen")
            for hook in list(AFTER_IMPORT_HOOKS):
                try:
                    hook(chain, saved)
                except Exception:
                    logger.exception("Efter-import-hook misslyckades för %s", chain)
    except Exception as error:
        logger.exception("Import misslyckades för %s", chain)
        _set(running=False, finishedAt=time.time(), productsSaved=0, status="failed", message=str(error))


def streams_products(provider) -> bool:
    """True om providerns get_products kan lämna produkter vidare löpande.

    Frågan ställs till signaturen och inte till en lista med kedjenamn:
    en ny provider som tar `on_products` får streaming utan att någon
    kommer ihåg att ändra här, och en som inte gör det får det gamla
    beteendet i stället för ett TypeError."""
    try:
        return "on_products" in inspect.signature(provider.get_products).parameters
    except (TypeError, ValueError):   # C-funktion, mock utan signatur
        return False


def _collect(provider, store_id: str, limit_per_category: int | None, on_products=None):
    """Category walk where the provider supports one, term search otherwise.

    Returns whatever was NOT already handed to on_products - an empty list
    for a streaming category walk, and the full list for a provider that can
    only return everything at once."""
    if not hasattr(provider, "get_products_by_category"):
        # D7. City Gross och Primat byggde hela katalogen i minnet och
        # lämnade den på slutet; nu tar de emot samma on_products som
        # Axfood-vägen och stagear löpande. Utan callback (eller mot en
        # provider som inte kan strömma) är beteendet oförändrat.
        if on_products is not None and streams_products(provider):
            return provider.get_products(store_id, on_products=on_products) or []
        return provider.get_products(store_id)

    categories = provider.get_categories()
    _set(categoriesTotal=len(categories))

    def on_category(category, _count=[0]):
        _count[0] += 1
        _set(categoriesDone=_count[0], currentCategory=category.get("path") or category.get("slug"))

    return provider.get_products_by_category(
        store_id, categories, limit_per_category=limit_per_category,
        on_category=on_category, on_products=on_products)
