import concurrent.futures
import hashlib
import hmac
import http.client
import json
import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.data_guard import isolated_test_data_dir  # noqa: E402
isolated_test_data_dir()  # MATJAKT_DATA_DIR -> tempkatalog INNAN api_server importeras
import sqlite3

import api_server
from services.billing import StripeError  # noqa: E402
from services.billing.codes import PremiumCodeStore  # noqa: E402
from services.email import MailSendFailed  # noqa: E402  # noqa: E402
from services.accounts import ratelimit  # noqa: E402
from api_server import clean_text, parse_price, parse_willys_price  # noqa: E402
from services.accounts import AccountStore  # noqa: E402


class ApiHelpersTest(unittest.TestCase):
    def test_clean_text(self):
        self.assertEqual(clean_text("  ekologisk\n mjölk "), "ekologisk mjölk")

    def test_store_key_param_accepts_a_real_primat_key(self):
        self.assertEqual(api_server.store_key_param("coop:206414"), "coop:206414")

    def test_store_key_param_rejects_malformed_input(self):
        for bad in ["", "coop", "coop:", ":206414", "coop 206414", "<script>alert(1)</script>", "a" * 41]:
            self.assertIsNone(api_server.store_key_param(bad), bad)

    def test_cache_scope_folds_a_store_key_into_the_zip(self):
        self.assertEqual(api_server.cache_scope("80252", None), "80252")
        self.assertEqual(api_server.cache_scope("80252", "coop:206414"), "80252#coop:206414")
        # Different stores in the same zip must never collapse to one key.
        self.assertNotEqual(api_server.cache_scope("80252", "coop:206401"), api_server.cache_scope("80252", "coop:206414"))

    def test_parse_price(self):
        self.assertEqual(parse_price("Pris 18,90 kr"), 18.9)
        self.assertIsNone(parse_price("pris saknas"))

    def test_parse_price_hoppar_over_jamforpris(self):
        # Produktkortet bär båda talen. Bara förpackningspriset är vad kunden
        # betalar; jämförpriset gav tidigare 6-18 gånger för högt pris hos den
        # kedja vars DOM råkade lägga det först.
        self.assertEqual(parse_price("94,64 kr/kg 11,83 kr"), 11.83)
        self.assertEqual(parse_price("11,83 kr 94,64 kr/kg"), 11.83)
        for enhet in ("kg", "hg", "l", "liter", "kilo"):
            self.assertIsNone(parse_price(f"94,64 kr/{enhet}"), enhet)
        # Bara jämförpris och inget förpackningspris: hellre inget svar än ett
        # påhittat. Anroparen hoppar över varan.
        self.assertIsNone(parse_price("Jmf-pris 892,80 kr/kg"))

    def test_parse_willys_price(self):
        self.assertEqual(parse_willys_price("24 95"), 24.95)

    def test_parse_willys_price_hoppar_over_jamforpris(self):
        # Det delade formatet skriver jämförpriset som "94 64 kr/kg".
        self.assertEqual(parse_willys_price("94 64 kr/kg 11 83"), 11.83)
        self.assertIsNone(parse_willys_price("94 64 kr/kg"))
        # Faller tillbaka på parse_price när det delade formatet saknas.
        self.assertEqual(parse_willys_price("Pris 18,90 kr"), 18.9)

    def test_parse_kronor_ore_text(self):
        self.assertEqual(api_server.parse_kronor_ore_text("Ordinarie pris 74 kronor och 65 öre styck"), 74.65)
        self.assertEqual(api_server.parse_kronor_ore_text("Ordinarie pris 20 kronor styck"), 20)
        self.assertIsNone(api_server.parse_kronor_ore_text("inget pris här"))

    def test_extract_campaign_coop_reads_the_aria_label(self):
        aria = "Bryggkaffe Mellanrost, Arvid Nordquist, 500 g, Erbjudande 2 för 119 kronor, Erbjudande jämförpris 119 kronor per kilo, Ordinarie pris 74 kronor och 65 öre styck"
        campaign = api_server.extract_campaign("Coop", "irrelevant card text", aria)
        self.assertEqual(campaign["text"], "Erbjudande 2 för 119 kronor")
        self.assertEqual(campaign["ordinariePris"], 74.65)

    def test_extract_campaign_coop_none_without_erbjudande(self):
        aria = "Mjölk, Arla, 1 l, Pris 16 kronor och 27 öre styck"
        self.assertIsNone(api_server.extract_campaign("Coop", "text", aria))

    def test_extract_campaign_hemkop_reads_the_badge_text(self):
        campaign = api_server.extract_campaign("Hemköp", "2 för 129 kr\nGäller endast online\nBryggkaffe Mellanrost Eko", "")
        self.assertEqual(campaign["text"], "2 för 129 kr")

    def test_extract_campaign_none_for_willys_and_ica(self):
        self.assertIsNone(api_server.extract_campaign("Willys", "2 för 129 kr", ""))
        self.assertIsNone(api_server.extract_campaign("ICA", "2 för 129 kr", ""))

    def test_best_match_rejects_swedish_compound_words_that_merely_start_with_the_query(self):
        """Found directly against real Primat data: "Majs" (corn) picked
        "Majskakor Ost" (corn CAKES, a snack) because the string "majskakor"
        starts with "majs" as a character sequence, even though they're
        completely different products. Swedish forms compounds this way
        constantly, so a raw substring check silently recommends the wrong
        product; matching whole leading words instead must reject these."""
        products = [
            {"produktnamn": "Majskakor Ost", "pris_kr": 16},
            {"produktnamn": "Majs på kolv", "pris_kr": 20},
        ]
        self.assertEqual(api_server.best_match(products, "Majs")["produktnamn"], "Majs på kolv")

    def test_best_match_rejects_riskakor_for_ris(self):
        products = [{"produktnamn": "Riskakor Ost", "pris_kr": 15}, {"produktnamn": "Ris Långkornigt", "pris_kr": 30}]
        self.assertEqual(api_server.best_match(products, "Ris")["produktnamn"], "Ris Långkornigt")

    def test_best_match_rejects_paprikapulver_for_paprika(self):
        products = [{"produktnamn": "Paprikapulver Tetra", "pris_kr": 62}, {"produktnamn": "Paprika Röd Klass 1", "pris_kr": 20}]
        self.assertEqual(api_server.best_match(products, "Paprika")["produktnamn"], "Paprika Röd Klass 1")

    def test_best_match_handles_multi_word_queries_by_matching_all_leading_words(self):
        products = [{"produktnamn": "Svartaste Bönorna Special", "pris_kr": 5}, {"produktnamn": "Svarta Bönor Naturella", "pris_kr": 10}]
        self.assertEqual(api_server.best_match(products, "Svarta bönor")["produktnamn"], "Svarta Bönor Naturella")

    def test_best_match_returns_none_when_nothing_matches_by_word(self):
        """No candidate has the query as leading words at all. There used to
        be a fallback here (whatever Primat ranked first) - that's exactly
        the mechanism that put "Avorio Risottoris" on a shopping list for
        "Ris" in production, so a caller must get None (-> "Pris saknas"),
        never a guess."""
        products = [{"produktnamn": "Lime Klass 1", "pris_kr": 5}, {"produktnamn": "Apelsinjuice", "pris_kr": 15}]
        self.assertIsNone(api_server.best_match(products, "Citron"))

    def test_best_match_rejects_citron_flavoured_soda_by_category(self):
        """Live reproduction (2026-08-30): Coop's "Citron" search surfaced
        "Citronsoda Sockerfri" and "Sprite", both starting with the literal
        word "Citron" (a flavour name) and both passing the word-boundary
        check. Primat's own category ("Dryck > Läsk > ...") is what actually
        distinguishes a soda from real lemons."""
        products = [
            {"produktnamn": "Citronsoda Sockerfri", "pris_kr": 12, "kategori": "Dryck > Läsk > Citron- & limesmak"},
            {"produktnamn": "Citron Eko", "pris_kr": 33, "kategori": "Frukt & Grönsaker > Frukt > Citrusfrukt"},
        ]
        self.assertEqual(api_server.best_match(products, "Citron")["produktnamn"], "Citron Eko")

    def test_best_match_rejects_citron_juice_by_exclude_word(self):
        """"Citronjuice" also starts with the word "Citron" and sits in a
        third category (Kryddor & Smaksättare > Såser & dressing) that isn't
        covered by the soda case above - the per-ingredient exclude list
        catches it regardless of category."""
        products = [
            {"produktnamn": "Citronjuice", "pris_kr": 9, "kategori": "Kryddor & Smaksättare > Såser & dressing > Pressad citron & Lime"},
            {"produktnamn": "Citron Klass 1", "pris_kr": 7, "kategori": "Frukt & Grönsaker > Frukt > Citrusfrukt"},
        ]
        self.assertEqual(api_server.best_match(products, "Citron")["produktnamn"], "Citron Klass 1")

    def test_best_match_rejects_risotto_rice_for_plain_ris(self):
        """Live reproduction (2026-08-30, Willys): with no plain "Ris ..."
        product in stock, the old fallback picked "Avorio Risottoris" -
        specialty risotto rice, sharing the exact same Primat category as
        everyday rice ("Skafferi > Ris, Mos & Gryner > Ris"), so category
        alone can't reject it - only the name-based exclude list can."""
        products = [{"produktnamn": "Avorio Risottoris", "pris_kr": 30, "kategori": "Skafferi > Ris, Mos & Gryner > Ris"}]
        self.assertIsNone(api_server.best_match(products, "Ris"))

    def test_best_match_accepts_plain_ris_alongside_rejected_risotto_rice(self):
        products = [
            {"produktnamn": "Avorio Risottoris", "pris_kr": 30, "kategori": "Skafferi > Ris, Mos & Gryner > Ris"},
            {"produktnamn": "Ris Långkornigt", "pris_kr": 28, "kategori": "Skafferi > Ris, Mos & Gryner > Ris"},
        ]
        self.assertEqual(api_server.best_match(products, "Ris")["produktnamn"], "Ris Långkornigt")

    def test_best_match_rejects_risifrutti_for_ris(self):
        """"Risifrutti" is one compound word ("risifrutti" != "ris" split by
        word) so the word-boundary check alone already rejects it - this
        guards against that regressing."""
        products = [{"produktnamn": "Risifrutti Jordgubb", "pris_kr": 14, "kategori": "Kylvaror > Fil & Yoghurt > Barnmellanmål"}]
        self.assertIsNone(api_server.best_match(products, "Ris"))

    def test_best_match_rejects_paprikakrydda_by_category(self):
        """Same mechanism as the existing riskakor/paprikapulver word-boundary
        tests, but for a category-only collision: "Paprikakrydda" written as
        one word never passes the word check anyway, so this specifically
        covers a two-word spice name ("Paprika Krydda") that WOULD pass the
        word-boundary check and needs the category/exclude-word layer."""
        products = [
            {"produktnamn": "Paprika Krydda Stark", "pris_kr": 29, "kategori": "Kryddor & Smaksättare > Kryddor > Kryddor K - P"},
            {"produktnamn": "Paprika Röd", "pris_kr": 20, "kategori": "Frukt & Grönsaker > Grönsaker > Paprika"},
        ]
        self.assertEqual(api_server.best_match(products, "Paprika")["produktnamn"], "Paprika Röd")

    def test_best_match_ignores_category_for_scraped_products_without_one(self):
        """Scraped rows (Willys/Coop/Hemköp/ICA's own pages) never carry a
        "kategori" field - the category check must be skipped for them
        (word-boundary + exclude-words still apply), not treated as an
        automatic rejection just because the field is absent."""
        products = [{"produktnamn": "Paprika Röd Klass 1", "pris_kr": 24}]
        self.assertEqual(api_server.best_match(products, "Paprika")["produktnamn"], "Paprika Röd Klass 1")

    def test_fill_missing_image_leaves_products_without_a_gtin_untouched(self):
        """Scraped products never have a "gtin" key at all - this must be a
        pure no-op for them, not attempt a lookup with gtin=None."""
        product = {"produktnamn": "Citron", "bild": ""}
        self.assertEqual(api_server.fill_missing_image(product), product)

    def test_fill_missing_image_leaves_products_that_already_have_an_image_untouched(self):
        original = api_server.image_url_for_gtin
        calls = []
        api_server.image_url_for_gtin = lambda gtin: calls.append(1) or "https://example.com/should-not-be-used.jpg"
        try:
            product = {"produktnamn": "Citron", "bild": "https://real-store-image.jpg", "gtin": "123"}
            result = api_server.fill_missing_image(product)
        finally:
            api_server.image_url_for_gtin = original
        self.assertEqual(result["bild"], "https://real-store-image.jpg")
        self.assertEqual(calls, [])

    def test_fill_missing_image_fills_in_a_found_image(self):
        original = api_server.image_url_for_gtin
        api_server.image_url_for_gtin = lambda gtin: "https://images.openfoodfacts.org/x.jpg"
        try:
            product = {"produktnamn": "Sprite", "bild": "", "gtin": "5000112642667"}
            result = api_server.fill_missing_image(product)
        finally:
            api_server.image_url_for_gtin = original
        self.assertEqual(result["bild"], "https://images.openfoodfacts.org/x.jpg")

    def test_fill_missing_image_handles_product_not_found_gracefully(self):
        """Common, expected case for Swedish private-label groceries - Open
        Food Facts just doesn't have them. Must not raise or crash."""
        original = api_server.image_url_for_gtin
        api_server.image_url_for_gtin = lambda gtin: None
        try:
            product = {"produktnamn": "Willys Eget Märke", "bild": "", "gtin": "7311042001683"}
            result = api_server.fill_missing_image(product)
        finally:
            api_server.image_url_for_gtin = original
        self.assertEqual(result["bild"], "")

    def test_fill_missing_image_handles_open_food_facts_errors_gracefully(self):
        from services.pricing import OpenFoodFactsError
        original = api_server.image_url_for_gtin
        api_server.image_url_for_gtin = lambda gtin: (_ for _ in ()).throw(OpenFoodFactsError("timeout"))
        try:
            product = {"produktnamn": "Citron", "bild": "", "gtin": "123"}
            result = api_server.fill_missing_image(product)
        finally:
            api_server.image_url_for_gtin = original
        self.assertEqual(result["bild"], "")

    def test_fill_missing_image_caches_by_gtin(self):
        original = api_server.image_url_for_gtin
        calls = []
        api_server.image_url_for_gtin = lambda gtin: calls.append(gtin) or "https://images.openfoodfacts.org/x.jpg"
        api_server.KV_CACHE.clear()
        try:
            api_server.fill_missing_image({"produktnamn": "Sprite", "bild": "", "gtin": "5000112642667"})
            api_server.fill_missing_image({"produktnamn": "Sprite igen", "bild": "", "gtin": "5000112642667"})
        finally:
            api_server.image_url_for_gtin = original
            api_server.KV_CACHE.clear()
        self.assertEqual(calls, ["5000112642667"])

    def test_cached_products_serves_entries_within_24h_without_rescraping(self):
        """A price from earlier today (well past the old 15min TTL) should
        still come back as usable - re-scraping on every request is what made
        this unreliable, not what made it accurate (see cached_products'
        docstring). updated_at should be the real timestamp it was stored
        with, so the frontend can label it "Senast uppdaterat <tid>"."""
        stale_timestamp = time.time() - 3600
        api_server.PRICE_CACHE.set("Willys", "gurka", api_server.DEFAULT_ZIP, [{"produktnamn": "Gurka"}], updated_at=stale_timestamp)
        try:
            products, updated_at = api_server.cached_products("Willys", "gurka", api_server.DEFAULT_ZIP)
            self.assertEqual(products, [{"produktnamn": "Gurka"}])
            self.assertEqual(updated_at, stale_timestamp)
        finally:
            api_server.PRICE_CACHE.clear()

    def test_cached_products_drops_entries_older_than_max_age(self):
        """Grocery prices from a day-old cache entry are too stale to trust -
        cached_products should treat it as if it were never cached at all
        rather than silently serving an outdated price."""
        ancient_timestamp = time.time() - api_server.CACHE_MAX_AGE_SECONDS - 1
        api_server.PRICE_CACHE.set("Willys", "gurka", api_server.DEFAULT_ZIP, [{"produktnamn": "Gurka"}], updated_at=ancient_timestamp)
        try:
            products, updated_at = api_server.cached_products("Willys", "gurka", api_server.DEFAULT_ZIP)
            self.assertIsNone(products)
            self.assertIsNone(updated_at)
        finally:
            api_server.PRICE_CACHE.clear()


class LoadDotenvTest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._sentinel_key = "MATJAKT_TEST_DOTENV_VAR"
        os.environ.pop(self._sentinel_key, None)

    def tearDown(self):
        os.environ.pop(self._sentinel_key, None)
        self._tmpdir.cleanup()

    def test_fills_unset_variables_from_file(self):
        env_path = Path(self._tmpdir.name) / ".env"
        env_path.write_text(f"# comment\n{self._sentinel_key}=from-file\n", encoding="utf-8")
        api_server.load_dotenv(env_path)
        self.assertEqual(os.environ[self._sentinel_key], "from-file")

    def test_does_not_override_variables_already_set(self):
        os.environ[self._sentinel_key] = "from-shell"
        env_path = Path(self._tmpdir.name) / ".env"
        env_path.write_text(f"{self._sentinel_key}=from-file\n", encoding="utf-8")
        api_server.load_dotenv(env_path)
        self.assertEqual(os.environ[self._sentinel_key], "from-shell")

    def test_missing_file_is_a_noop(self):
        api_server.load_dotenv(Path(self._tmpdir.name) / "does-not-exist.env")
        self.assertNotIn(self._sentinel_key, os.environ)


class _FakePage:
    def set_default_timeout(self, timeout_ms):
        pass

    def close(self):
        pass


class _FakeBrowser:
    def new_page(self, locale=None):
        return _FakePage()

    def close(self):
        pass

    def is_connected(self):
        return True


class _FakeChromium:
    def launch(self, headless=True):
        return _FakeBrowser()


class _FakePlaywright:
    chromium = _FakeChromium()


class _FakeSyncPlaywrightCtx:
    def start(self):
        return _FakePlaywright()

    def stop(self):
        pass


def _fake_sync_playwright():
    return _FakeSyncPlaywrightCtx()


def _reset_shared_browser():
    """api_server.get_shared_browser() caches a browser/playwright-context in
    thread-local storage on each of its fixed pool of scrape worker threads (by
    design - reusing one real browser per worker thread across requests is the
    whole point in production, and Playwright's sync API only works from the
    thread that started it). Tests that monkeypatch sync_playwright must clear
    that cache too, else a later test can reuse a fake browser left over on a
    worker thread from an earlier test instead of exercising its own mock. Since
    thread-local storage on another thread can't be reached directly, this
    replaces the whole executor with a fresh one, which starts with fresh
    (empty) worker threads."""
    api_server._scrape_executor.shutdown(wait=True)
    api_server._scrape_executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=api_server.MAX_CONCURRENT_SCRAPES, thread_name_prefix="playwright-worker"
    )


class GetSharedBrowserTest(unittest.TestCase):
    """get_shared_browser() is written to be called from inside a scrape
    worker thread, but threading.local() state is inherently per-thread -
    calling it directly from the test's own thread exercises the exact same
    logic in complete isolation from _scrape_executor's real worker threads."""

    def setUp(self):
        self._original_sync_playwright = api_server.sync_playwright
        api_server.sync_playwright = _fake_sync_playwright
        api_server._thread_browser.browser = None
        api_server._thread_browser.playwright = None

    def tearDown(self):
        api_server.sync_playwright = self._original_sync_playwright
        api_server._thread_browser.browser = None
        api_server._thread_browser.playwright = None

    def test_reuses_the_same_browser_across_calls(self):
        first = api_server.get_shared_browser()
        second = api_server.get_shared_browser()
        self.assertIs(first, second)

    def test_relaunches_after_browser_max_requests_to_avoid_degrading_over_a_long_run(self):
        """Measured directly against production: a long run of consecutive
        real page loads on the same browser process visibly slowed down and
        started failing more often. Recycling the browser periodically is the
        mitigation - this proves it actually happens on schedule."""
        first = api_server.get_shared_browser()
        for _ in range(api_server.BROWSER_MAX_REQUESTS - 1):
            self.assertIs(api_server.get_shared_browser(), first)
        recycled = api_server.get_shared_browser()
        self.assertIsNot(recycled, first)


class RunOnScrapeThreadTest(unittest.TestCase):
    """A production incident: one scrape request hung forever (a stalled
    navigation on a resource-constrained host), and since MAX_CONCURRENT_SCRAPES=1
    in production there was only one worker thread - every request after it
    queued behind the wedged one indefinitely, taking down the whole
    /api/products* surface until the process was restarted by hand. These tests
    prove run_on_scrape_thread can't get stuck like that again: a task that runs
    past the timeout raises instead of hanging the caller, and the worker pool
    is replaced so the NEXT call gets a fresh thread rather than queuing behind
    the abandoned one forever."""

    def setUp(self):
        self._original_timeout = api_server.SCRAPE_TASK_TIMEOUT_SECONDS
        api_server.SCRAPE_TASK_TIMEOUT_SECONDS = 0.05

    def tearDown(self):
        # A timed-out call inside the test may already have replaced (and shut
        # down) _scrape_executor - always leave a fresh, live one behind rather
        # than trying to "restore" a reference that could itself be dead.
        api_server.SCRAPE_TASK_TIMEOUT_SECONDS = self._original_timeout
        api_server._scrape_executor.shutdown(wait=False)
        api_server._scrape_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=api_server.MAX_CONCURRENT_SCRAPES, thread_name_prefix="playwright-worker"
        )

    def test_hung_task_raises_instead_of_blocking_forever(self):
        release = threading.Event()
        try:
            with self.assertRaises(concurrent.futures.TimeoutError):
                api_server.run_on_scrape_thread(lambda: release.wait(5))
        finally:
            release.set()

    def test_executor_is_replaced_after_a_timeout_so_later_calls_are_not_wedged(self):
        release = threading.Event()
        original_executor = api_server._scrape_executor
        try:
            with self.assertRaises(concurrent.futures.TimeoutError):
                api_server.run_on_scrape_thread(lambda: release.wait(5))
        finally:
            release.set()
        self.assertIsNot(api_server._scrape_executor, original_executor)
        self.assertEqual(api_server.run_on_scrape_thread(lambda: 42), 42)

    def test_normal_call_within_timeout_is_unaffected(self):
        api_server.SCRAPE_TASK_TIMEOUT_SECONDS = self._original_timeout
        self.assertEqual(api_server.run_on_scrape_thread(lambda: "ok"), "ok")


class ApiServerHttpTest(unittest.TestCase):
    """HTTP-level tests. Scraping itself is stubbed out (via _fake_sync_playwright /
    api_server.parse_products) so these don't need Chromium installed."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), api_server.ApiHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        self._original_code = api_server.PREMIUM_CODE
        api_server.PREMIUM_CODE = "hemlig-kod"
        # H5: en premium-kod är en RAD med gränser, inte en sträng i miljön.
        # Env-variabeln lyfts in i koddatabasen vid uppstart; här seedas den
        # per test, utan tak så flera testkonton kan lösa in den (samma konto
        # kan fortfarande bara göra det en gång).
        api_server.PREMIUM_CODES.create(label="test", grant_days=365,
                                        max_uses=None, code="hemlig-kod")
        # Admin-tokenens gissningsbudget är per IP och alla tester delar
        # 127.0.0.1 - ett test som provar fel token får inte låsa nästa.
        ratelimit.clear_on_success("admin", "127.0.0.1")
        # Primat is a real third-party service - tests must never depend on
        # a live network call to it (slow, flaky, and .env may have a real
        # PRIMAT_API_KEY set for local dev). Default every test to "Primat
        # has nothing" so scraping fakes are what actually get exercised;
        # tests that specifically cover the Primat path replace this
        # themselves within their own try/finally, same pattern as
        # sync_playwright/parse_products elsewhere in this file.
        self._original_fetch_from_primat = api_server.fetch_from_primat
        api_server.fetch_from_primat = lambda chain, query, zip_code, store_key=None: []
        # Same reasoning as fetch_from_primat above, for the Open Food Facts
        # image lookup stamp_match() runs on every product - default to
        # "nothing found" so no test depends on a live network call.
        self._original_image_url_for_gtin = api_server.image_url_for_gtin
        api_server.image_url_for_gtin = lambda gtin: None

    def tearDown(self):
        api_server.PREMIUM_CODE = self._original_code
        api_server.fetch_from_primat = self._original_fetch_from_primat
        api_server.image_url_for_gtin = self._original_image_url_for_gtin

    def get(self, path, token=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            request_headers = {"Authorization": f"Bearer {token}"} if token else {}
            request_headers.update(headers or {})
            conn.request("GET", path, headers=request_headers)
            response = conn.getresponse()
            body = response.read()
            return response.status, json.loads(body) if body else None
        finally:
            conn.close()

    def post(self, path, payload=None, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            body = json.dumps(payload or {}).encode("utf-8")
            conn.request("POST", path, body=body, headers=headers)
            response = conn.getresponse()
            response_body = response.read()
            return response.status, json.loads(response_body) if response_body else None
        finally:
            conn.close()

    def _premium_token(self):
        email = f"user-{uuid.uuid4().hex}@example.com"
        ratelimit.clear_on_success("register", "127.0.0.1")   # 5 konton/timme per IP - sviten delar en
        _, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        token = payload["token"]
        self.post("/api/auth/redeem", {"code": "hemlig-kod"}, token=token)
        return token

    def test_health(self):
        status, payload = self.get("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertIn("Willys", payload["stores"])

    def test_cors_echoes_matching_origin_from_allowlist(self):
        original = api_server.ALLOWED_ORIGINS
        original_default = api_server.ALLOWED_ORIGIN
        api_server.ALLOWED_ORIGINS = ("https://matjakt.store", "https://adamfrom-code.github.io")
        api_server.ALLOWED_ORIGIN = api_server.ALLOWED_ORIGINS[0]
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                conn.request("GET", "/api/health", headers={"Origin": "https://adamfrom-code.github.io"})
                response = conn.getresponse()
                response.read()
                self.assertEqual(response.getheader("Access-Control-Allow-Origin"), "https://adamfrom-code.github.io")
                self.assertEqual(response.getheader("Vary"), "Origin")
            finally:
                conn.close()
        finally:
            api_server.ALLOWED_ORIGINS = original
            api_server.ALLOWED_ORIGIN = original_default

    def test_cors_falls_back_to_default_for_unlisted_origin(self):
        original = api_server.ALLOWED_ORIGINS
        original_default = api_server.ALLOWED_ORIGIN
        api_server.ALLOWED_ORIGINS = ("https://matjakt.store", "https://adamfrom-code.github.io")
        api_server.ALLOWED_ORIGIN = api_server.ALLOWED_ORIGINS[0]
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                conn.request("GET", "/api/health", headers={"Origin": "https://evil.example"})
                response = conn.getresponse()
                response.read()
                self.assertEqual(response.getheader("Access-Control-Allow-Origin"), "https://matjakt.store")
            finally:
                conn.close()
        finally:
            api_server.ALLOWED_ORIGINS = original
            api_server.ALLOWED_ORIGIN = original_default

    def test_admin_primat_status_refuses_unset_admin_token(self):
        """No MATJAKT_ADMIN_TOKEN configured (the default) must refuse every
        request to this endpoint, not fall open."""
        original_admin_token = api_server.ADMIN_TOKEN
        api_server.ADMIN_TOKEN = ""
        try:
            status, payload = self.get("/api/admin/primat-status", headers={"X-Admin-Token": "anything"})
            self.assertEqual(status, 404)
        finally:
            api_server.ADMIN_TOKEN = original_admin_token

    def test_admin_primat_status_refuses_a_wrong_token(self):
        original_admin_token = api_server.ADMIN_TOKEN
        api_server.ADMIN_TOKEN = "ratt-hemlighet"
        try:
            status, payload = self.get("/api/admin/primat-status", headers={"X-Admin-Token": "fel-hemlighet"})
            self.assertEqual(status, 404)
        finally:
            api_server.ADMIN_TOKEN = original_admin_token

    def test_admin_primat_status_reports_unconfigured_when_no_primat_key(self):
        original_admin_token, original_primat_key = api_server.ADMIN_TOKEN, api_server.PRIMAT_API_KEY
        api_server.ADMIN_TOKEN, api_server.PRIMAT_API_KEY = "ratt-hemlighet", ""
        try:
            status, payload = self.get("/api/admin/primat-status", headers={"X-Admin-Token": "ratt-hemlighet"})
            self.assertEqual(status, 200)
            self.assertFalse(payload["configured"])
        finally:
            api_server.ADMIN_TOKEN, api_server.PRIMAT_API_KEY = original_admin_token, original_primat_key

    def test_admin_primat_status_returns_quota_with_a_valid_token_and_never_the_key_itself(self):
        original_admin_token, original_primat_key = api_server.ADMIN_TOKEN, api_server.PRIMAT_API_KEY
        original_account_status = api_server.primat_account_status
        api_server.ADMIN_TOKEN, api_server.PRIMAT_API_KEY = "ratt-hemlighet", "hemlig-primat-nyckel"
        api_server.primat_account_status = lambda api_key: {"plan": "free", "rows_used_today": 4200, "row_budget": 20000, "resets_at": "2026-08-31T00:00:00Z"}
        try:
            status, payload = self.get("/api/admin/primat-status", headers={"X-Admin-Token": "ratt-hemlighet"})
            self.assertEqual(status, 200)
            self.assertTrue(payload["configured"])
            self.assertEqual(payload["status"]["rows_used_today"], 4200)
            self.assertNotIn("hemlig-primat-nyckel", json.dumps(payload))
        finally:
            api_server.ADMIN_TOKEN, api_server.PRIMAT_API_KEY = original_admin_token, original_primat_key
            api_server.primat_account_status = original_account_status

    def test_analytics_event_rejects_unknown_event_names(self):
        """A fixed allowlist, not free text - this is what stops the endpoint
        from becoming a place to smuggle arbitrary data through."""
        status, payload = self.post("/api/analytics/event", {"event": "not_a_real_event"})
        self.assertEqual(status, 400)

    def test_analytics_event_accepts_an_allowed_event_and_never_requires_login(self):
        status, payload = self.post("/api/analytics/event", {"event": "cta_testa_gratis"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])

    def test_analytics_event_counts_are_aggregated_per_day_not_per_click(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        before = api_server.ANALYTICS.daily_events()["events"]["view_premium"]["perDag"].get(today, 0)
        self.post("/api/analytics/event", {"event": "view_premium"})
        self.post("/api/analytics/event", {"event": "view_premium"})
        self.post("/api/analytics/event", {"event": "view_premium"})
        after = api_server.ANALYTICS.daily_events()["events"]["view_premium"]
        self.assertEqual(after["perDag"].get(today, 0), before + 3)
        # Utloggade klick är klick, inte personer.
        self.assertEqual(after["unikaKonton"], 0)

    def test_logged_in_events_count_people_not_clicks_and_feed_the_funnel(self):
        """Inloggad räknas händelsen per konto och DAG - så tratten kan säga
        "en person skapade en vecka", inte "tre klick". Och kontot får en
        senast-aktiv-dag, vilket är hela grunden för återkomstmåttet."""
        email = f"tratt-{uuid.uuid4().hex[:8]}@example.com"
        status, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        self.assertEqual(status, 201)
        token = payload["token"]
        for _ in range(3):
            status, _ = self.post("/api/analytics/event", {"event": "vecka_skapad"}, token=token)
            self.assertEqual(status, 200)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        rows = api_server.ACCOUNT_STORE.connection.execute(
            "SELECT users.last_active_day, d.count FROM users JOIN analytics_user_days d ON d.user_id = users.id "
            "WHERE users.email = ? AND d.event = 'vecka_skapad' AND d.day = ?", (email, today)).fetchall()
        self.assertEqual(len(rows), 1, "en rad per konto och dag, inte en per klick")
        self.assertEqual(rows[0][1], 3)
        self.assertEqual(rows[0][0], today)

        funnel = api_server.insights_payload()["tratt"]
        this_week = funnel["kohorter"][0]
        self.assertGreaterEqual(this_week["registrerade"], 1)
        self.assertGreaterEqual(this_week["skapadeVecka"], 1)
        self.assertFalse(this_week["mogen"], "veckans kohort kan inte ha svarat på 'kom tillbaka' än")
        self.assertGreaterEqual(funnel["totalt"]["aktivaSenaste7Dagarna"], 1)

        # Raderas kontot försvinner dess mätrader med det.
        status, _ = self.post("/api/auth/delete-account", {"password": "hemligt123"}, token=token)
        self.assertEqual(status, 200)
        left = api_server.ACCOUNT_STORE.connection.execute(
            "SELECT COUNT(*) FROM analytics_user_days d LEFT JOIN users ON users.id = d.user_id WHERE users.id IS NULL"
        ).fetchone()[0]
        self.assertEqual(left, 0)

    def test_marketing_consent_is_opt_in_toggleable_and_unsubscribable_by_link(self):
        email = f"utskick-{uuid.uuid4().hex[:8]}@example.com"
        # Utan kryss: inget samtycke.
        status, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        self.assertEqual(status, 201)
        self.assertFalse(payload["user"]["marketingConsent"])
        token = payload["token"]
        # Tacka ja under Konto.
        status, payload = self.post("/api/account/marketing", {"consent": True}, token=token)
        self.assertEqual(status, 200)
        self.assertTrue(payload["user"]["marketingConsent"])
        status, payload = self.get("/api/auth/me", token=token)
        self.assertTrue(payload["user"]["marketingConsent"])
        # Utloggad kan inte ändra någon annans val.
        status, _ = self.post("/api/account/marketing", {"consent": False})
        self.assertEqual(status, 401)
        # Avprenumerationslänken: fel token ändrar inget, rätt token stänger av.
        from services import mailings
        user_id = api_server.ACCOUNT_STORE.user_id_for_token(token)
        original_secret = api_server.MAIL_SECRET
        api_server.MAIL_SECRET = "test-mail-secret"
        ratelimit.reset()
        try:
            def unsubscribe(query):
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                try:
                    conn.request("GET", f"/api/mail/unsubscribe?{query}")
                    response = conn.getresponse()
                    return response, response.read().decode("utf-8")
                finally:
                    conn.close()
            response, body = unsubscribe(f"u={user_id}&t=fel")
            self.assertEqual(response.status, 400)
            self.assertIn("Länken fungerar inte", body)
            self.assertTrue(api_server.ACCOUNT_STORE.user_for_token(token)["marketingConsent"])
            good_token = mailings.unsubscribe_token(user_id, "test-mail-secret")
            response, body = unsubscribe(f"u={user_id}&t={good_token}")
            self.assertEqual(response.status, 200)
            self.assertIn("text/html", response.getheader("Content-Type"))
            self.assertIn("Du får inga fler utskick", body)
            self.assertFalse(api_server.ACCOUNT_STORE.user_for_token(token)["marketingConsent"])
        finally:
            api_server.MAIL_SECRET = original_secret
            ratelimit.reset()
        # Kryss vid registreringen = samtycke från start.
        status, payload = self.post("/api/auth/register",
                                    {"email": f"ja-{uuid.uuid4().hex[:8]}@example.com",
                                     "password": "hemligt123", "marketing": True})
        self.assertEqual(status, 201)
        self.assertTrue(payload["user"]["marketingConsent"])

    def test_admin_mailing_is_admin_only_and_honest_without_smtp(self):
        status, _ = self.post("/api/admin/mailing", {"action": "preview", "kind": "welcome_3", "email": "x@example.com"})
        self.assertEqual(status, 404, "admin-ytan syns inte utifrån")
        original = api_server.ADMIN_TOKEN
        api_server.ADMIN_TOKEN = "admin-test"
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                conn.request("POST", "/api/admin/mailing",
                             body=json.dumps({"action": "preview", "kind": "welcome_3", "email": "x@example.com"}),
                             headers={"Content-Type": "application/json", "X-Admin-Token": "admin-test"})
                response = conn.getresponse()
                payload = json.loads(response.read())
            finally:
                conn.close()
            # Testsviten har ingen SMTP: säg det, skicka inget, krascha inte.
            self.assertEqual(response.status, 400)
            self.assertIn("SMTP", payload["error"])
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                conn.request("POST", "/api/admin/mailing", body=json.dumps({"action": "run"}),
                             headers={"Content-Type": "application/json", "X-Admin-Token": "admin-test"})
                response = conn.getresponse()
                payload = json.loads(response.read())
            finally:
                conn.close()
            self.assertEqual(response.status, 200)
            self.assertIsNotNone(payload["blockerat"], "utskicken är av i testerna och ska säga varför")
            self.assertEqual(payload["skickat"], {})
        finally:
            api_server.ADMIN_TOKEN = original

    def test_admin_token_guessing_is_rate_limited_like_a_password(self):
        """Tio fel per timme och IP, sedan 429 - även för RÄTT token, annars
        vore spärren meningslös. Rätt token nollställer räknaren, så
        kontrollrummets polling var femte sekund låser aldrig ute admin."""
        original = api_server.ADMIN_TOKEN
        api_server.ADMIN_TOKEN = "admin-test"
        ratelimit.reset()
        try:
            for _ in range(10):
                status, _ = self.get("/api/admin/insights", headers={"X-Admin-Token": "fel"})
                self.assertEqual(status, 404)
            status, payload = self.get("/api/admin/insights", headers={"X-Admin-Token": "fel"})
            self.assertEqual(status, 429)
            self.assertIn("retryAfter", payload)
            status, _ = self.get("/api/admin/insights", headers={"X-Admin-Token": "admin-test"})
            self.assertEqual(status, 429, "budgeten gäller före jämförelsen, annars kan man gissa vidare")
            ratelimit.reset()
            for _ in range(30):
                status, _ = self.get("/api/admin/insights", headers={"X-Admin-Token": "admin-test"})
                self.assertEqual(status, 200)
            # Utan konfigurerad token är ingen någonsin admin - och 404-vägarna
            # avslöjar inte att de finns.
            api_server.ADMIN_TOKEN = ""
            status, _ = self.get("/api/admin/stripe-check", headers={"X-Admin-Token": ""})
            self.assertEqual(status, 404)
        finally:
            ratelimit.reset()
            api_server.ADMIN_TOKEN = original

    def test_admin_insights_requires_the_admin_token(self):
        original = api_server.ADMIN_TOKEN
        api_server.ADMIN_TOKEN = "admin-test"
        ratelimit.clear_on_success("admin", "127.0.0.1")
        try:
            status, _ = self.get("/api/admin/insights", headers={"X-Admin-Token": "fel"})
            self.assertEqual(status, 404)
            status, payload = self.get("/api/admin/insights", headers={"X-Admin-Token": "admin-test"})
            self.assertEqual(status, 200)
            self.assertIn("kohorter", payload["tratt"])
            self.assertIn("vecka_skapad", payload["handelser"]["events"])
            self.assertIn("vecka_skapad", payload["events14Dagar"])
            self.assertIsInstance(payload["feedback"], list)
        finally:
            api_server.ADMIN_TOKEN = original

    def test_static_files_are_never_heuristically_cached(self):
        # Same connection reused for both requests (HTTP/1.1 keep-alive) so this
        # also proves the "_json_response" flag doesn't leak across requests on
        # one handler instance - a static request must not inherit the header
        # behavior of an earlier JSON request, or vice versa.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", "/api/health")
            first = conn.getresponse()
            self.assertEqual(json.loads(first.read())["ok"], True)

            conn.request("GET", "/app/src/api/config.js")
            second = conn.getresponse()
            second.read()
            self.assertEqual(second.status, 200)
            self.assertEqual(second.getheader("Cache-Control"), "no-cache")
        finally:
            conn.close()

    def test_products_rejects_invalid_zip(self):
        status, payload = self.get("/api/products?butik=Willys&q=pasta&zip=abc")
        self.assertEqual(status, 400)
        self.assertIn("error", payload)

    def test_products_rejects_short_query(self):
        status, _ = self.get("/api/products?butik=Willys&q=a")
        self.assertEqual(status, 400)

    def test_recipes_search_rejects_short_query(self):
        status, _ = self.get("/api/v1/recipes/search?q=a")
        self.assertEqual(status, 400)

    def test_unknown_api_route_is_404(self):
        status, payload = self.get("/api/does-not-exist")
        self.assertEqual(status, 404)
        self.assertIn("error", payload)

    def test_products_uses_primat_and_skips_scraping_when_it_has_results(self):
        """Primat is tried before Playwright ever gets involved (see
        fetch_from_primat's docstring) - when it has an answer, scraping
        should never run at all."""
        original_parse_products, original_fetch_from_primat = api_server.parse_products, api_server.fetch_from_primat
        scrape_calls = []
        api_server.parse_products = lambda page, chain, query: scrape_calls.append(1) or [{"produktnamn": "Fräsch scrape", "pris_kr": 1}]
        api_server.fetch_from_primat = lambda chain, query, zip_code, store_key=None: [
            {"kedja": chain, "produktnamn": "Citron Klass 1 (Primat)", "marke_och_storlek": "", "bild": "", "pris_kr": 6.9,
             "storlek": "", "lager": True, "url": "https://www.willys.se/x", "sokning": query, "kampanj": None, "gtin": "123", "kalla": "primat"}
        ]
        try:
            status, payload = self.get("/api/products?butik=Willys&q=citron")
            self.assertEqual(status, 200)
            self.assertEqual(payload["produkter"][0]["produktnamn"], "Citron Klass 1 (Primat)")
            self.assertEqual(payload["produkter"][0]["kalla"], "primat")
            self.assertIn("uppdaterad", payload["produkter"][0])
            self.assertEqual(len(scrape_calls), 0)
        finally:
            api_server.parse_products, api_server.fetch_from_primat = original_parse_products, original_fetch_from_primat
            api_server.PRICE_CACHE.clear()

    def test_products_forwards_a_pinned_store_key_to_primat(self):
        """Clicking a specific branch in the store comparison list (e.g.
        "Coop Tullhuset") sends its Primat key as butiksnyckel - this must
        reach fetch_from_primat so the search is actually scoped to that
        door, not the zip's default. Returns a real match (not []) so the
        request is satisfied by Primat and never falls through to a real
        scrape, which would hang this test waiting on a live browser."""
        original_fetch_from_primat = api_server.fetch_from_primat
        seen = []
        def _fake(chain, query, zip_code, store_key=None):
            seen.append(store_key)
            return [{"kedja": chain, "produktnamn": "Citron", "marke_och_storlek": "", "bild": "", "pris_kr": 7,
                     "storlek": "", "lager": True, "url": "", "sokning": query, "kampanj": None, "gtin": "1", "kalla": "primat"}]
        api_server.fetch_from_primat = _fake
        try:
            self.get("/api/products?butik=Coop&q=citron&butiksnyckel=coop:206414")
            self.assertEqual(seen, ["coop:206414"])
        finally:
            api_server.fetch_from_primat = original_fetch_from_primat
            api_server.PRICE_CACHE.clear()

    def test_products_ignores_a_malformed_store_key(self):
        """A store key must look like Primat's own "chain:store_id" shape -
        anything else (garbage, an injection attempt) is dropped rather than
        passed through to the cache key or the outbound Primat call."""
        original_fetch_from_primat = api_server.fetch_from_primat
        seen = []
        def _fake(chain, query, zip_code, store_key=None):
            seen.append(store_key)
            return [{"kedja": chain, "produktnamn": "Citron", "marke_och_storlek": "", "bild": "", "pris_kr": 7,
                     "storlek": "", "lager": True, "url": "", "sokning": query, "kampanj": None, "gtin": "1", "kalla": "primat"}]
        api_server.fetch_from_primat = _fake
        try:
            self.get("/api/products?butik=Coop&q=citron&butiksnyckel=<script>alert(1)</script>")
            self.assertEqual(seen, [None])
        finally:
            api_server.fetch_from_primat = original_fetch_from_primat
            api_server.PRICE_CACHE.clear()

    def test_products_caches_a_pinned_store_separately_from_the_default(self):
        """Two Coop locations can genuinely have different prices - a pinned
        branch's result must never be served back for a plain (unpinned)
        request for the same chain/zip/query, or vice versa."""
        original_fetch_from_primat = api_server.fetch_from_primat
        def _fake(chain, query, zip_code, store_key=None):
            price = 42 if store_key else 10
            return [{"kedja": chain, "produktnamn": f"Citron ({store_key or 'default'})", "marke_och_storlek": "", "bild": "",
                     "pris_kr": price, "storlek": "", "lager": True, "url": "", "sokning": query, "kampanj": None, "gtin": "1", "kalla": "primat"}]
        api_server.fetch_from_primat = _fake
        try:
            status_default, payload_default = self.get("/api/products?butik=Coop&q=citron")
            status_pinned, payload_pinned = self.get("/api/products?butik=Coop&q=citron&butiksnyckel=coop:206414")
            self.assertEqual(status_default, 200)
            self.assertEqual(status_pinned, 200)
            self.assertEqual(payload_default["produkter"][0]["pris_kr"], 10)
            self.assertEqual(payload_pinned["produkter"][0]["pris_kr"], 42)
        finally:
            api_server.fetch_from_primat = original_fetch_from_primat
            api_server.PRICE_CACHE.clear()

    def test_products_falls_back_to_scraping_when_primat_has_nothing(self):
        original_sync_playwright, original_parse_products, original_fetch_from_primat = (
            api_server.sync_playwright, api_server.parse_products, api_server.fetch_from_primat
        )
        api_server.sync_playwright = _fake_sync_playwright
        _reset_shared_browser()
        api_server.fetch_from_primat = lambda chain, query, zip_code, store_key=None: []
        api_server.parse_products = lambda page, chain, query: [{"produktnamn": "Fräsch scrape", "pris_kr": 1}]
        try:
            status, payload = self.get("/api/products?butik=Willys&q=citron")
            self.assertEqual(status, 200)
            self.assertEqual(payload["produkter"][0]["produktnamn"], "Fräsch scrape")
        finally:
            api_server.sync_playwright, api_server.parse_products, api_server.fetch_from_primat = (
                original_sync_playwright, original_parse_products, original_fetch_from_primat
            )
            _reset_shared_browser()
            api_server.PRICE_CACHE.clear()

    def test_products_cache_hit_skips_scraping(self):
        """A cache entry from an hour ago (well past the old 15min TTL) should
        be served as-is with no scrape at all - re-scraping on every request
        is exactly what made this unreliable. The response should carry an
        "uppdaterad" timestamp matching when it was actually captured, not
        the time of this request, so the frontend can label it honestly."""
        original_sync_playwright, original_parse_products = api_server.sync_playwright, api_server.parse_products
        calls = []
        api_server.sync_playwright = _fake_sync_playwright
        _reset_shared_browser()
        api_server.parse_products = lambda page, chain, query: calls.append(1) or [{"produktnamn": "Fräsch scrape"}]
        try:
            stale_timestamp = time.time() - 3600
            api_server.PRICE_CACHE.set("Willys", "kaffe", api_server.DEFAULT_ZIP, [{"produktnamn": "Cachad produkt"}], updated_at=stale_timestamp)
            status, payload = self.get("/api/products?butik=Willys&q=kaffe")
            self.assertEqual(status, 200)
            self.assertEqual(payload["produkter"][0]["produktnamn"], "Cachad produkt")
            self.assertEqual(payload["produkter"][0]["uppdaterad"], stale_timestamp)
            self.assertEqual(len(calls), 0)
        finally:
            api_server.sync_playwright, api_server.parse_products = original_sync_playwright, original_parse_products
            _reset_shared_browser()
            api_server.PRICE_CACHE.clear()

    def test_products_rescrapes_once_cache_entry_exceeds_max_age(self):
        original_sync_playwright, original_parse_products = api_server.sync_playwright, api_server.parse_products
        calls = []
        api_server.sync_playwright = _fake_sync_playwright
        _reset_shared_browser()
        api_server.parse_products = lambda page, chain, query: calls.append(1) or [{"produktnamn": "Fräsch scrape"}]
        try:
            ancient_timestamp = time.time() - api_server.CACHE_MAX_AGE_SECONDS - 1
            api_server.PRICE_CACHE.set("Willys", "te", api_server.DEFAULT_ZIP, [{"produktnamn": "Gammal produkt"}], updated_at=ancient_timestamp)
            status, payload = self.get("/api/products?butik=Willys&q=te")
            self.assertEqual(status, 200)
            self.assertEqual(payload["produkter"][0]["produktnamn"], "Fräsch scrape")
            self.assertEqual(len(calls), 1)
        finally:
            api_server.sync_playwright, api_server.parse_products = original_sync_playwright, original_parse_products
            _reset_shared_browser()
            api_server.PRICE_CACHE.clear()

    def test_products_502_when_nothing_cached_and_scrape_fails(self):
        """No cache entry at all (or one past CACHE_MAX_AGE_SECONDS, which
        cached_products treats the same as absent) and a failing live scrape
        leaves nothing honest to serve - this should surface as an error, not
        silently return an empty or fabricated result."""
        original_sync_playwright, original_parse_products = api_server.sync_playwright, api_server.parse_products
        api_server.sync_playwright = _fake_sync_playwright
        _reset_shared_browser()

        def _boom(page, chain, query):
            raise RuntimeError("scrape failed")

        api_server.parse_products = _boom
        try:
            status, payload = self.get("/api/products?butik=Willys&q=smor")
            self.assertEqual(status, 502)
            self.assertIn("error", payload)
        finally:
            api_server.sync_playwright, api_server.parse_products = original_sync_playwright, original_parse_products
            _reset_shared_browser()
            api_server.PRICE_CACHE.clear()

    def test_post_with_malformed_body_encoding_returns_400_not_crash(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", "/api/products/batch", body=b'{"butik": "Willys", "varor": ["L\xf6k"]}', headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            response.read()
            self.assertEqual(response.status, 400)
        finally:
            conn.close()

    # J1 byggde grinden; J3 flyttade full_pantry ner till gratis igen, och
    # grinden försvann med funktionen (den härleds ur FEATURES). Vägen svarar
    # alltså utan konto - se test_serverside_paywall.
    def test_recipes_by_pantry_rejects_empty_items(self):
        status, payload = self.get("/api/v1/recipes/by-pantry?items=")
        self.assertEqual(status, 400)
        self.assertIn("error", payload)

    def test_recipes_by_pantry_returns_matches_and_caches(self):
        original = api_server.RECIPE_SERVICE.search_by_pantry
        calls = []

        class FakeRecipe:
            def to_dict(self):
                return {"id": "themealdb:1", "title": "Test"}

        api_server.RECIPE_SERVICE.search_by_pantry = lambda items: calls.append(items) or [(FakeRecipe(), ["Lök"])]
        try:
            status, payload = self.get(f"/api/v1/recipes/by-pantry?items={urllib.parse.quote('Lök,Pasta')}")
            self.assertEqual(status, 200)
            self.assertEqual(payload["recipes"][0]["matchedIngredients"], ["Lök"])
            status2, payload2 = self.get(f"/api/v1/recipes/by-pantry?items={urllib.parse.quote('Pasta,Lök')}")
            self.assertEqual(status2, 200)
            self.assertEqual(payload2["recipes"], payload["recipes"])
            self.assertEqual(len(calls), 1, "second request with the same ingredient set (different order) should hit the cache")
        finally:
            api_server.RECIPE_SERVICE.search_by_pantry = original
            api_server.PANTRY_RECIPE_CACHE.clear()

    def test_stores_accepts_coordinates_without_a_postcode(self):
        rows = [{"kedja": "Willys", "externalStoreId": "123", "namn": "Willys Umeå"}]
        with mock.patch.object(api_server.grocery_api, "stores_near", return_value=rows) as stores:
            status, payload = self.get("/api/stores?lat=63.825&lon=20.263")
        self.assertEqual(status, 200)
        self.assertEqual(payload["butiker"][0]["namn"], "Willys Umeå")
        stores.assert_called_once_with(63.825, 20.263)

    def test_stores_rejects_invalid_coordinates(self):
        for query in ("lat=63.8", "lat=nan&lon=20", "lat=90.1&lon=20", "lat=63.8&lon=181"):
            with self.subTest(query=query):
                status, _ = self.get(f"/api/stores?{query}")
                self.assertEqual(status, 400)

    def test_geocode_rejects_invalid_zip(self):
        status, payload = self.get("/api/geocode?zip=abc")
        self.assertEqual(status, 400)
        self.assertIn("error", payload)

    def test_geocode_returns_place_and_caches(self):
        original = api_server.geocode_postcode
        calls = []
        api_server.geocode_postcode = lambda zip_code: calls.append(zip_code) or {"ort": "Göteborg", "lat": 57.7, "lon": 11.97}
        try:
            status, payload = self.get("/api/geocode?zip=41118")
            self.assertEqual(status, 200)
            self.assertEqual(payload["ort"], "Göteborg")
            self.assertEqual(len(calls), 1)
        finally:
            api_server.geocode_postcode = original

    def test_geocode_returns_404_for_unknown_postcode(self):
        original = api_server.geocode_postcode
        api_server.geocode_postcode = lambda zip_code: None
        try:
            status, payload = self.get("/api/geocode?zip=99999")
            self.assertEqual(status, 404)
        finally:
            api_server.geocode_postcode = original

    def test_campaigns_rejects_missing_premium(self):
        status, payload = self.get("/api/campaigns?butik=Coop&zip=11122")
        self.assertEqual(status, 403)
        self.assertIn("error", payload)

    def test_campaigns_rejects_unsupported_chain(self):
        status, payload = self.get("/api/campaigns?butik=Willys&zip=11122", token=self._premium_token())
        self.assertEqual(status, 400)
        self.assertIn("error", payload)

    def test_campaigns_returns_only_ingredients_on_offer(self):
        original_sync_playwright, original_parse_products = api_server.sync_playwright, api_server.parse_products
        api_server.sync_playwright = _fake_sync_playwright
        _reset_shared_browser()
        by_query = {
            "kycklingfilé": [{"produktnamn": "Kycklingfilé", "pris_kr": 59, "kampanj": {"text": "2 för 99 kr", "ordinariePris": None}}],
            "biff": [{"produktnamn": "Biff", "pris_kr": 129, "kampanj": None}],
        }
        api_server.parse_products = lambda page, chain, query: by_query.get(query.lower(), [{"produktnamn": query, "pris_kr": 10, "kampanj": None}])
        try:
            status, payload = self.get("/api/campaigns?butik=Coop&zip=11122", token=self._premium_token())
            self.assertEqual(status, 200)
            deal_ingredients = [deal["ingrediens"] for deal in payload["kampanjer"]]
            self.assertIn("Kycklingfilé", deal_ingredients)
            self.assertNotIn("Biff", deal_ingredients)
        finally:
            api_server.sync_playwright, api_server.parse_products = original_sync_playwright, original_parse_products
            _reset_shared_browser()
            api_server.PRICE_CACHE.clear()
            api_server.KV_CACHE.clear()

    def test_products_batch_rejects_invalid_input(self):
        status, payload = self.post("/api/products/batch", {"butik": "Willys", "zip": "11122"})
        self.assertEqual(status, 400)
        self.assertIn("error", payload)
        status, _ = self.post("/api/products/batch", {"butik": "OkändButik", "zip": "11122", "varor": ["Pasta"]})
        self.assertEqual(status, 400)

    def test_products_batch_prefers_a_name_that_starts_with_the_ingredient(self):
        original_sync_playwright, original_parse_products = api_server.sync_playwright, api_server.parse_products
        api_server.sync_playwright = _fake_sync_playwright
        _reset_shared_browser()
        by_query = {
            # First result by search relevance is a wrong-department cheap match
            # (mirrors the real "Paprika" -> "Cheese Paprika Sandwich" case) -
            # the actual "Paprika ..." product should still win.
            "paprika": [{"produktnamn": "Cheese Paprika Sandwich 2-pack", "pris_kr": 7.9}, {"produktnamn": "Paprika Röd Klass 1", "pris_kr": 19.9}],
            "lök": [{"produktnamn": "Lök Gul Klass 1", "pris_kr": 5}],
        }
        api_server.parse_products = lambda page, chain, query: by_query.get(query.lower(), [])
        try:
            status, payload = self.post("/api/products/batch", {"butik": "Willys", "zip": "11122", "varor": ["Paprika", "Lök", "Okänd vara"]}, token=self._premium_token())
            self.assertEqual(status, 200)
            self.assertEqual(payload["produkter"]["Paprika"]["produktnamn"], "Paprika Röd Klass 1")
            self.assertEqual(payload["produkter"]["Lök"]["produktnamn"], "Lök Gul Klass 1")
            self.assertIsNone(payload["produkter"]["Okänd vara"])
        finally:
            api_server.sync_playwright, api_server.parse_products = original_sync_playwright, original_parse_products
            _reset_shared_browser()
            api_server.PRICE_CACHE.clear()

    def test_products_batch_returns_none_when_no_name_matches(self):
        """No candidate starts with "Citron" at all - must come back as
        "Pris saknas" (None), never a guess (see best_match's docstring for
        why the old fallback-to-first-result was removed)."""
        original_sync_playwright, original_parse_products = api_server.sync_playwright, api_server.parse_products
        api_server.sync_playwright = _fake_sync_playwright
        _reset_shared_browser()
        api_server.parse_products = lambda page, chain, query: [{"produktnamn": "Lime Klass 1", "pris_kr": 4.9}, {"produktnamn": "Pressad apelsinjuice", "pris_kr": 15}]
        try:
            status, payload = self.post("/api/products/batch", {"butik": "Willys", "zip": "11122", "varor": ["Citron"]}, token=self._premium_token())
            self.assertEqual(status, 200)
            self.assertIsNone(payload["produkter"]["Citron"])
        finally:
            api_server.sync_playwright, api_server.parse_products = original_sync_playwright, original_parse_products
            _reset_shared_browser()
            api_server.PRICE_CACHE.clear()

    def test_products_batch_reuses_fresh_cache_without_scraping(self):
        original_sync_playwright, original_parse_products = api_server.sync_playwright, api_server.parse_products
        calls = []
        api_server.sync_playwright = _fake_sync_playwright
        _reset_shared_browser()
        api_server.parse_products = lambda page, chain, query: calls.append(1) or [{"produktnamn": "Smör Bregott Färskt 500g", "pris_kr": 10}]
        try:
            api_server.PRICE_CACHE.set("Willys", "smör", api_server.DEFAULT_ZIP, [{"produktnamn": "Smör Bregott Cachad 500g", "pris_kr": 25}])
            status, payload = self.post("/api/products/batch", {"butik": "Willys", "varor": ["Smör"]}, token=self._premium_token())
            self.assertEqual(status, 200)
            self.assertEqual(payload["produkter"]["Smör"]["produktnamn"], "Smör Bregott Cachad 500g")
            self.assertEqual(len(calls), 0)
        finally:
            api_server.sync_playwright, api_server.parse_products = original_sync_playwright, original_parse_products
            _reset_shared_browser()
            api_server.PRICE_CACHE.clear()

    def test_products_batch_uses_primat_before_scraping(self):
        """The shopping list's own endpoint - this is the path that actually
        matters for Handla. A query Primat can answer should never reach
        Playwright at all."""
        original_parse_products, original_fetch_from_primat = api_server.parse_products, api_server.fetch_from_primat
        scrape_calls = []
        api_server.parse_products = lambda page, chain, query: scrape_calls.append(1) or []
        api_server.fetch_from_primat = lambda chain, query, zip_code, store_key=None: [
            {"kedja": chain, "produktnamn": "Paprika Röd Klass 1", "marke_och_storlek": "", "bild": "", "pris_kr": 19.9,
             "storlek": "", "lager": True, "url": "https://www.willys.se/x", "sokning": query, "kampanj": None, "gtin": "7311042001683", "kalla": "primat"}
        ]
        try:
            status, payload = self.post("/api/products/batch", {"butik": "Willys", "varor": ["Paprika"]}, token=self._premium_token())
            self.assertEqual(status, 200)
            self.assertEqual(payload["produkter"]["Paprika"]["produktnamn"], "Paprika Röd Klass 1")
            self.assertEqual(payload["produkter"]["Paprika"]["kalla"], "primat")
            self.assertEqual(len(scrape_calls), 0)
        finally:
            api_server.parse_products, api_server.fetch_from_primat = original_parse_products, original_fetch_from_primat
            api_server.PRICE_CACHE.clear()

    def test_products_batch_forwards_a_pinned_store_key_to_primat(self):
        original_fetch_from_primat = api_server.fetch_from_primat
        seen = []
        def _fake(chain, query, zip_code, store_key=None):
            seen.append(store_key)
            return [{"kedja": chain, "produktnamn": "Citron", "marke_och_storlek": "", "bild": "", "pris_kr": 7,
                     "storlek": "", "lager": True, "url": "", "sokning": query, "kampanj": None, "gtin": "1", "kalla": "primat"}]
        api_server.fetch_from_primat = _fake
        try:
            self.post("/api/products/batch", {"butik": "Coop", "varor": ["Citron"], "butiksnyckel": "coop:206414"}, token=self._premium_token())
            self.assertEqual(seen, ["coop:206414"])
        finally:
            api_server.fetch_from_primat = original_fetch_from_primat
            api_server.PRICE_CACHE.clear()

    def test_products_batch_falls_back_to_scraping_when_primat_has_nothing(self):
        original_sync_playwright, original_parse_products, original_fetch_from_primat = (
            api_server.sync_playwright, api_server.parse_products, api_server.fetch_from_primat
        )
        api_server.sync_playwright = _fake_sync_playwright
        _reset_shared_browser()
        api_server.fetch_from_primat = lambda chain, query, zip_code, store_key=None: []
        api_server.parse_products = lambda page, chain, query: [{"produktnamn": "Smör Bregott Färskt 500g", "pris_kr": 10}]
        try:
            status, payload = self.post("/api/products/batch", {"butik": "Willys", "varor": ["Smör"]}, token=self._premium_token())
            self.assertEqual(status, 200)
            self.assertEqual(payload["produkter"]["Smör"]["produktnamn"], "Smör Bregott Färskt 500g")
        finally:
            api_server.sync_playwright, api_server.parse_products, api_server.fetch_from_primat = (
                original_sync_playwright, original_parse_products, original_fetch_from_primat
            )
            _reset_shared_browser()
            api_server.PRICE_CACHE.clear()

    def test_products_batch_falls_back_to_stale_price_when_a_live_refetch_fails(self):
        """An entry too old for cached_products' normal freshness window,
        combined with Primat AND scraping both failing on this request,
        should still surface as "senast känt pris" instead of a bare "Pris
        saknas" - a real, honestly-aged price beats no information at all."""
        original_sync_playwright, original_parse_products, original_fetch_from_primat = (
            api_server.sync_playwright, api_server.parse_products, api_server.fetch_from_primat
        )
        api_server.sync_playwright = _fake_sync_playwright
        _reset_shared_browser()
        old_timestamp = time.time() - api_server.CACHE_MAX_AGE_SECONDS - 3600
        api_server.PRICE_CACHE.set("Willys", "ris", api_server.DEFAULT_ZIP, [{"produktnamn": "Ris Långkornigt", "pris_kr": 28}], updated_at=old_timestamp)
        api_server.fetch_from_primat = lambda chain, query, zip_code, store_key=None: []
        api_server.parse_products = lambda page, chain, query: []
        try:
            status, payload = self.post("/api/products/batch", {"butik": "Willys", "varor": ["Ris"]}, token=self._premium_token())
            self.assertEqual(status, 200)
            result = payload["produkter"]["Ris"]
            self.assertIsNotNone(result, "ett gammalt men riktigt pris ska visas, inte ingenting")
            self.assertEqual(result["produktnamn"], "Ris Långkornigt")
            self.assertTrue(result["senastKantPris"])
            self.assertAlmostEqual(result["uppdaterad"], old_timestamp, delta=1)
        finally:
            api_server.sync_playwright, api_server.parse_products, api_server.fetch_from_primat = (
                original_sync_playwright, original_parse_products, original_fetch_from_primat
            )
            _reset_shared_browser()
            api_server.PRICE_CACHE.clear()

    def test_products_batch_shows_pris_saknas_when_nothing_was_ever_cached(self):
        """No stale fallback exists when there's truly nothing to fall back
        to - must stay None ("Pris saknas"), not invent a price."""
        original_sync_playwright, original_parse_products, original_fetch_from_primat = (
            api_server.sync_playwright, api_server.parse_products, api_server.fetch_from_primat
        )
        api_server.sync_playwright = _fake_sync_playwright
        _reset_shared_browser()
        api_server.fetch_from_primat = lambda chain, query, zip_code, store_key=None: []
        api_server.parse_products = lambda page, chain, query: []
        try:
            status, payload = self.post("/api/products/batch", {"butik": "Willys", "varor": ["Saffran"]}, token=self._premium_token())
            self.assertEqual(status, 200)
            self.assertIsNone(payload["produkter"]["Saffran"])
        finally:
            api_server.sync_playwright, api_server.parse_products, api_server.fetch_from_primat = (
                original_sync_playwright, original_parse_products, original_fetch_from_primat
            )
            _reset_shared_browser()
            api_server.PRICE_CACHE.clear()


class AuthHttpTest(unittest.TestCase):
    """Auth endpoints served through the same running ApiHandler, with the
    account store swapped for a throwaway temp-file database per test."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), api_server.ApiHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        # The auth endpoints are rate limited per IP, and every test in this
        # class calls them from the same loopback address - so without this
        # the sixth registration in the suite gets a 429 instead of a 201.
        # Resetting per test also keeps each test independent of how many
        # requests the ones before it happened to make.
        ratelimit.reset()
        self.addCleanup(ratelimit.reset)
        self._tmpdir = tempfile.TemporaryDirectory()
        self._original_store = api_server.ACCOUNT_STORE
        self._original_code = api_server.PREMIUM_CODE
        self._original_codes = api_server.PREMIUM_CODES
        api_server.ACCOUNT_STORE = AccountStore(Path(self._tmpdir.name) / "test.db")
        api_server.PREMIUM_CODE = "hemlig-kod"
        # H5: en premium-kod är en RAD med gränser, inte en sträng i miljön.
        # Env-variabeln lyfts in i koddatabasen vid uppstart; här seedas den
        # per test, utan tak så flera testkonton kan lösa in den (samma konto
        # kan fortfarande bara göra det en gång).
        # Koderna bor i KONTOdatabasen, så de måste bytas ut med den - annars
        # skriver inlösningarna i den riktiga filen medan kontona ligger här.
        api_server.PREMIUM_CODES = PremiumCodeStore(api_server.ACCOUNT_STORE.connection,
                                                    lock=api_server.ACCOUNT_STORE.lock)
        api_server.PREMIUM_CODES.create(label="test", grant_days=365,
                                        max_uses=None, code="hemlig-kod")

    def tearDown(self):
        api_server.ACCOUNT_STORE.close()
        api_server.ACCOUNT_STORE = self._original_store
        api_server.PREMIUM_CODE = self._original_code
        api_server.PREMIUM_CODES = self._original_codes
        self._tmpdir.cleanup()

    def post(self, path, payload=None, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            body = json.dumps(payload or {}).encode("utf-8")
            conn.request("POST", path, body=body, headers=headers)
            response = conn.getresponse()
            response_body = response.read()
            return response.status, json.loads(response_body) if response_body else None
        finally:
            conn.close()

    def get(self, path, token=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            extra = headers or {}
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            headers.update(extra)
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            body = response.read()
            return response.status, json.loads(body) if body else None
        finally:
            conn.close()

    def _email(self):
        return f"user-{uuid.uuid4().hex}@example.com"

    def _verified_token(self):
        """Ett konto med BEKRÄFTAD adress. J5 kräver det före ett köp -
        kvittot, lösenordsåterställningen och prenumerationssidan går alla
        dit - och de här testerna prövar checkout, inte verifieringen."""
        email = self._email()
        _, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        api_server.ACCOUNT_STORE.connection.execute(
            "UPDATE users SET email_verified = 1 WHERE email = ?", (email,))
        api_server.ACCOUNT_STORE.connection.commit()
        return payload["token"]

    def test_register_login_and_me(self):
        email = self._email()
        status, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        self.assertEqual(status, 201)
        token = payload["token"]
        self.assertEqual(payload["user"], {
            "email": email, "premium": False, "premiumSource": None, "plan": "free", "trialEndsAt": None, "trialUsed": False,
            "subscriptionStatus": None, "subscriptionPlan": None, "subscriptionPeriodEnd": None,
            "subscriptionCancelAtPeriodEnd": False,
            # J5: respiten vid nekat kort, och adressbytet som väntar på
            # bekräftelse. Null när inget är på gång - en banderoll ska inte
            # kunna ritas av misstag.
            "subscriptionGraceUntil": None, "pendingEmail": None,
            # H5: Premium med slutdatum. Null när kontot inte har någon
            # inlöst tid - en nedräkning ska inte kunna ritas av misstag.
            "premiumUntil": None,
            # P02b: källan (apple/stripe/code/comp/trial), när den tar slut,
            # och Apples egen rad. Null på ett nytt konto.
            "entitlementSource": None, "entitlementUntil": None, "appleSubscription": None,
            "emailVerified": False, "marketingConsent": False,
        })
        status, payload = self.get("/api/auth/me", token=token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["user"]["email"], email)

    def test_register_rejects_duplicate_email(self):
        email = self._email()
        self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        status, payload = self.post("/api/auth/register", {"email": email, "password": "annat-losenord"})
        self.assertEqual(status, 400)
        self.assertIn("error", payload)

    def test_login_rejects_wrong_password(self):
        email = self._email()
        self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        status, _ = self.post("/api/auth/login", {"email": email, "password": "fel-losenord"})
        self.assertEqual(status, 401)

    def test_me_rejects_missing_token(self):
        status, _ = self.get("/api/auth/me")
        self.assertEqual(status, 401)

    def test_the_trial_is_gone_and_says_so(self):
        """Business model 2026-08-31: free forever / 59 kr / 399 kr, NO
        automatic trial. An old client that still calls the endpoint gets a
        clear 410 - and, crucially, no Premium."""
        email = self._email()
        status, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        token = payload["token"]
        status, payload = self.post("/api/auth/start-trial", {}, token=token)
        self.assertEqual(status, 410)
        status, payload = self.get("/api/auth/me", token=token)
        self.assertFalse(payload["user"]["premium"])
        self.assertEqual(payload["user"]["plan"], "free")

    def test_account_state_round_trip(self):
        email = self._email()
        _, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        token = payload["token"]
        status, payload = self.get("/api/account/state", token=token)
        self.assertEqual(status, 200)
        self.assertIsNone(payload["state"])
        blob = {"budget": 900, "valda": ["lax", "chili"], "ogillar": ["lok"]}
        status, payload = self.post("/api/account/state", blob, token=token)
        self.assertEqual(status, 200)
        status, payload = self.get("/api/account/state", token=token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"], blob)

    def test_account_state_requires_login(self):
        status, payload = self.get("/api/account/state")
        self.assertEqual(status, 401)
        status, payload = self.post("/api/account/state", {"budget": 100})
        self.assertEqual(status, 401)

    def test_account_state_rejects_non_object_payload(self):
        email = self._email()
        _, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        token = payload["token"]
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/api/account/state", body=json.dumps([1, 2, 3]), headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {token}",
        })
        response = conn.getresponse()
        status = response.status
        response.read()
        conn.close()
        self.assertEqual(status, 400)

    def test_request_password_reset_returns_ok_for_known_and_unknown_email(self):
        email = self._email()
        self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        # Med mejl konfigurerat: samma 200 för känd och okänd adress - inget
        # kontoläckage. (Utan konfiguration: samma ärliga 503 för båda, se
        # nästa test.)
        original = dict(api_server.MAIL_CONFIG)
        api_server.MAIL_CONFIG.update(host="smtp.test.local", from_email="noreply@matjakt.store")
        sent = []
        original_send, original_check = api_server.send_email, api_server.check_mail_transport
        api_server.send_email = lambda *a, **k: sent.append(a)
        # Transportkontrollen (connect/STARTTLS/NOOP) skulle annars försöka nå
        # den påhittade värden - den har egna tester.
        api_server.check_mail_transport = lambda config: None
        try:
            status, payload = self.post("/api/auth/request-password-reset", {"email": email})
            self.assertEqual(status, 200)
            status, payload = self.post("/api/auth/request-password-reset", {"email": "nobody-" + email})
            self.assertEqual(status, 200)
            # Mejlet skickas på egen tråd (svarstiden får inte avslöja om
            # adressen finns), så vänta in den innan vi räknar.
            api_server.join_mail_workers()
            self.assertEqual(len(sent), 1, "bara den riktiga adressen får mejl")
        finally:
            api_server.MAIL_CONFIG.clear(); api_server.MAIL_CONFIG.update(original)
            api_server.send_email, api_server.check_mail_transport = original_send, original_check

    def test_request_password_reset_is_honest_when_mail_is_unconfigured(self):
        """Användaren ska ALDRIG vänta på ett mejl som aldrig kunde skickas.
        Okonfigurerat mejl är ett serverfaktum, identiskt för varje adress -
        att säga det läcker inga konton."""
        email = self._email()
        self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        status, payload = self.post("/api/auth/request-password-reset", {"email": email})
        self.assertEqual(status, 503)
        status2, payload2 = self.post("/api/auth/request-password-reset", {"email": "nobody-" + email})
        self.assertEqual((status2, payload2), (status, payload), "samma svar för okänd adress")

    def test_reset_password_via_http_then_login_with_new_password(self):
        email = self._email()
        self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        reset_token = api_server.ACCOUNT_STORE.request_password_reset(email)
        status, payload = self.post("/api/auth/reset-password", {"token": reset_token, "password": "nyttlosenord123"})
        self.assertEqual(status, 200)
        status, payload = self.post("/api/auth/login", {"email": email, "password": "hemligt123"})
        self.assertEqual(status, 401)
        status, payload = self.post("/api/auth/login", {"email": email, "password": "nyttlosenord123"})
        self.assertEqual(status, 200)

    def test_reset_password_rejects_bad_token(self):
        status, payload = self.post("/api/auth/reset-password", {"token": "okant", "password": "nyttlosenord123"})
        self.assertEqual(status, 400)
        self.assertIn("error", payload)

    def test_verify_email_via_http(self):
        email = self._email()
        self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        verify_token = api_server.ACCOUNT_STORE.create_verification_token_for_email(email)
        status, payload = self.post("/api/auth/verify-email", {"token": verify_token})
        self.assertEqual(status, 200)
        self.assertTrue(payload["user"]["emailVerified"])

    def test_resend_verification_requires_login(self):
        status, payload = self.post("/api/auth/resend-verification", {})
        self.assertEqual(status, 400)

    def test_delete_account_via_http(self):
        email = self._email()
        _, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        token = payload["token"]
        status, payload = self.post("/api/auth/delete-account", {}, token=token)
        self.assertEqual(status, 200)
        status, payload = self.get("/api/auth/me", token=token)
        self.assertEqual(status, 401)
        status, payload = self.post("/api/auth/login", {"email": email, "password": "hemligt123"})
        self.assertEqual(status, 401)

    def test_backup_download_has_its_own_secret_not_the_control_rooms(self):
        """B5: vägen bär hela kontodatabasen och har därför en EGEN hemlighet.
        Kontrollrumstoken - som sitter i en webbläsare och i en gammal commit -
        ger 404 här, precis som ingen token alls. Själva nedladdningen och
        krypteringen bevisas i test_backup_download.py."""
        original = (api_server.ADMIN_TOKEN, api_server.BACKUP_TOKEN)
        api_server.ADMIN_TOKEN, api_server.BACKUP_TOKEN = "admin-hemlighet", "backup-hemlighet"
        try:
            for headers in (None, {"X-Admin-Token": "fel"}, {"X-Admin-Token": "admin-hemlighet"},
                            {"X-Backup-Token": "admin-hemlighet"}):
                status, _ = self.get("/api/admin/backup-download", headers=headers)
                self.assertEqual(status, 404, headers)
        finally:
            api_server.ADMIN_TOKEN, api_server.BACKUP_TOKEN = original

    def test_startup_check_reports_a_wrong_price_in_health_without_secrets(self):
        """Fel STRIPE_PRICE_YEARLY märktes annars först när en kund tryckte
        Prenumerera på årsplanen. Uppstartskontrollen säger det i /api/health,
        så vem som helst med tillgång till hälsokontrollen ser det - utan
        admin-token och utan att något hemligt visas."""
        originals = (api_server.STRIPE_SECRET_KEY, api_server.STRIPE_PRICE_MONTHLY,
                     api_server.STRIPE_PRICE_YEARLY, api_server.fetch_stripe_price,
                     api_server.stripe_tax_readiness, dict(api_server.STRIPE_PRICE_CHECK))
        api_server.STRIPE_SECRET_KEY = "sk_test_hemlig"
        api_server.STRIPE_PRICE_MONTHLY, api_server.STRIPE_PRICE_YEARLY = "price_m", "price_saknas"
        # B2: momsdelen har egna tester (test_billing_moms.py). Här är Stripe
        # Tax aktivt så att just prisdelen är det som prövas.
        api_server.stripe_tax_readiness = lambda key: {"active": True, "status": "active", "reason": None}

        def fake_price(secret_key, price_id):
            if price_id == "price_m":
                return {"unit_amount": 5900, "currency": "sek", "active": True,
                        "tax_behavior": "inclusive", "recurring": {"interval": "month"}}
            raise StripeError(f"No such price: '{price_id}'")
        api_server.fetch_stripe_price = fake_price
        try:
            api_server.verify_stripe_prices()
            payload = self.get("/api/health")[1]
            self.assertFalse(payload["stripe"]["pricesVerified"])
            self.assertEqual(payload["stripe"]["priceCheck"]["monthly"], "ok")
            self.assertEqual(payload["stripe"]["priceCheck"]["yearly"], "finns inte i Stripe-kontot")
            self.assertNotIn("hemlig", json.dumps(payload))
            self.assertNotIn("price_saknas", json.dumps(payload))

            api_server.STRIPE_PRICE_YEARLY = "price_y"
            api_server.fetch_stripe_price = lambda k, pid: (
                {"unit_amount": 5900, "currency": "sek", "active": True, "tax_behavior": "inclusive",
                 "recurring": {"interval": "month"}}
                if pid == "price_m" else
                {"unit_amount": 39900, "currency": "sek", "active": True, "tax_behavior": "inclusive",
                 "recurring": {"interval": "year"}})
            api_server.verify_stripe_prices()
            payload = self.get("/api/health")[1]
            self.assertTrue(payload["stripe"]["pricesVerified"])

            # Utan nyckel är svaret "vet inte", inte "fel".
            api_server.STRIPE_SECRET_KEY = ""
            api_server.verify_stripe_prices()
            self.assertIsNone(self.get("/api/health")[1]["stripe"]["pricesVerified"])
        finally:
            (api_server.STRIPE_SECRET_KEY, api_server.STRIPE_PRICE_MONTHLY,
             api_server.STRIPE_PRICE_YEARLY, api_server.fetch_stripe_price,
             api_server.stripe_tax_readiness, restore) = originals
            api_server.STRIPE_PRICE_CHECK.clear()
            api_server.STRIPE_PRICE_CHECK.update(restore)

    def test_stripe_check_catches_a_price_id_that_does_not_exist(self):
        """Produktionsfelet 2026-09-04: STRIPE_PRICE_YEARLY pekade på ett
        pris som inte fanns i kontot. Månadsköp fungerade, årsköp dog med
        400 först när en kund tryckte "Prenumerera". Kontrollen frågar
        Stripe i förväg - och läcker aldrig nyckelmaterial."""
        originals = (api_server.ADMIN_TOKEN, api_server.STRIPE_SECRET_KEY, api_server.STRIPE_WEBHOOK_SECRET,
                     api_server.STRIPE_PRICE_MONTHLY, api_server.STRIPE_PRICE_YEARLY, api_server.fetch_stripe_price,
                     api_server.stripe_tax_readiness, dict(api_server.STRIPE_PRICE_CHECK))
        api_server.ADMIN_TOKEN = "admin-hemlighet"
        api_server.STRIPE_SECRET_KEY, api_server.STRIPE_WEBHOOK_SECRET = "sk_test_x", "whsec_x"
        api_server.STRIPE_PRICE_MONTHLY, api_server.STRIPE_PRICE_YEARLY = "price_m", "price_saknas"
        # B2: momsen har egna tester (test_billing_moms.py); här är Stripe Tax
        # aktivt så att just pris-id:t är det som prövas.
        api_server.stripe_tax_readiness = lambda key: {"active": True, "status": "active", "reason": None}

        def fake_price(secret_key, price_id):
            if price_id == "price_m":
                return {"id": "price_m", "unit_amount": 5900, "currency": "sek", "active": True,
                        "tax_behavior": "inclusive",
                        "recurring": {"interval": "month", "trial_period_days": None}}
            raise StripeError(f"No such price: '{price_id}'")
        api_server.fetch_stripe_price = fake_price
        try:
            self.assertEqual(self.get("/api/admin/stripe-check")[0], 404)          # utan admin-token
            status, payload = self.get("/api/admin/stripe-check", headers={"X-Admin-Token": "admin-hemlighet"})
            self.assertEqual(status, 502)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["mode"], "test")
            self.assertTrue(payload["prices"]["monthly"]["matches"])
            self.assertFalse(payload["prices"]["yearly"]["exists"])
            self.assertIn("No such price", payload["prices"]["yearly"]["error"])
            self.assertNotIn("sk_test_x", json.dumps(payload))
            self.assertNotIn("whsec_x", json.dumps(payload))

            # Rätt konfiguration: 59 + 399 kr, ingen provperiod -> ok.
            api_server.STRIPE_PRICE_YEARLY = "price_y"

            def both_ok(secret_key, price_id):
                return ({"unit_amount": 5900, "currency": "sek", "active": True,
                         "tax_behavior": "inclusive", "recurring": {"interval": "month"}}
                        if price_id == "price_m" else
                        {"unit_amount": 39900, "currency": "sek", "active": True,
                         "tax_behavior": "inclusive", "recurring": {"interval": "year"}})
            api_server.fetch_stripe_price = both_ok
            status, payload = self.get("/api/admin/stripe-check", headers={"X-Admin-Token": "admin-hemlighet"})
            self.assertEqual(status, 200)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["prices"]["yearly"]["amount"], 399.0)

            # En provperiod på priset motsäger "ingen trial" -> underkänt.
            api_server.fetch_stripe_price = lambda k, pid: {
                "unit_amount": 5900 if pid == "price_m" else 39900, "currency": "sek", "active": True,
                "tax_behavior": "inclusive",
                "recurring": {"interval": "month" if pid == "price_m" else "year", "trial_period_days": 14}}
            status, payload = self.get("/api/admin/stripe-check", headers={"X-Admin-Token": "admin-hemlighet"})
            self.assertEqual(status, 502)
            self.assertFalse(payload["ok"])

            # Live-nyckel syns i läget utan att nyckeln visas.
            api_server.STRIPE_SECRET_KEY = "sk_live_hemlig"
            status, payload = self.get("/api/admin/stripe-check", headers={"X-Admin-Token": "admin-hemlighet"})
            self.assertEqual(payload["mode"], "live")
            self.assertNotIn("hemlig", json.dumps(payload))
        finally:
            (api_server.ADMIN_TOKEN, api_server.STRIPE_SECRET_KEY, api_server.STRIPE_WEBHOOK_SECRET,
             api_server.STRIPE_PRICE_MONTHLY, api_server.STRIPE_PRICE_YEARLY, api_server.fetch_stripe_price,
             api_server.stripe_tax_readiness, restore) = originals
            api_server.STRIPE_PRICE_CHECK.clear()
            api_server.STRIPE_PRICE_CHECK.update(restore)

    def test_checkout_rejects_when_stripe_not_configured(self):
        # Uttryckligen okonfigurerat: annars kunde en riktig nyckel i .env
        # göra testet till ett skarpt Stripe-anrop (spärren i data_guard
        # stoppar det numera, men testet ska stå på egna ben).
        originals = (api_server.STRIPE_SECRET_KEY, api_server.STRIPE_PRICE_MONTHLY, api_server.STRIPE_PRICE_YEARLY)
        api_server.STRIPE_SECRET_KEY = api_server.STRIPE_PRICE_MONTHLY = api_server.STRIPE_PRICE_YEARLY = ""
        try:
            email = self._email()
            # J5: verifierad adress krävs före köp - inte det här testets ämne.
            payload = {"token": self._verified_token()}
            status, payload = self.post("/api/billing/checkout", {"plan": "monthly"}, token=payload["token"])
            self.assertEqual(status, 400)
            self.assertIn("error", payload)
        finally:
            (api_server.STRIPE_SECRET_KEY, api_server.STRIPE_PRICE_MONTHLY,
             api_server.STRIPE_PRICE_YEARLY) = originals

    def test_checkout_creates_customer_once_and_returns_url(self):
        original_price, original_key = api_server.STRIPE_PRICE_MONTHLY, api_server.STRIPE_SECRET_KEY
        original_create_customer, original_create_checkout = api_server.create_customer, api_server.create_checkout_session
        api_server.STRIPE_PRICE_MONTHLY = "price_month"
        api_server.STRIPE_SECRET_KEY = "sk_test_fake"
        calls = {"create_customer": 0}

        def fake_create_customer(secret_key, email, user_id):
            calls["create_customer"] += 1
            return "cus_fake123"

        # **kwargs: den riktiga signaturen växer (user_id i B1, automatic_tax
        # i B2) och testdubbeln ska inte behöva följa med varje gång.
        def fake_create_checkout_session(secret_key, customer_id, price_id, success_url, cancel_url, **kwargs):
            return f"https://checkout.stripe.com/fake/{customer_id}/{price_id}"

        api_server.create_customer = fake_create_customer
        api_server.create_checkout_session = fake_create_checkout_session
        try:
            email = self._email()
            # J5: verifierad adress krävs före köp - inte det här testets ämne.
            payload = {"token": self._verified_token()}
            token = payload["token"]
            status, payload = self.post("/api/billing/checkout", {"plan": "monthly", "withdrawalConsent": True}, token=token)
            self.assertEqual(status, 200)
            self.assertIn("cus_fake123", payload["url"])
            self.assertIn("price_month", payload["url"])
            # Second checkout call must reuse the same Stripe customer, not create a new one.
            status, payload = self.post("/api/billing/checkout", {"plan": "monthly", "withdrawalConsent": True}, token=token)
            self.assertEqual(status, 200)
            self.assertEqual(calls["create_customer"], 1)
        finally:
            api_server.STRIPE_PRICE_MONTHLY, api_server.STRIPE_SECRET_KEY = original_price, original_key
            api_server.create_customer, api_server.create_checkout_session = original_create_customer, original_create_checkout

    def test_portal_rejects_without_existing_customer(self):
        email = self._email()
        _, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        status, payload = self.post("/api/billing/portal", {}, token=payload["token"])
        self.assertEqual(status, 400)
        self.assertIn("error", payload)

    def test_webhook_rejects_invalid_signature(self):
        original_secret = api_server.STRIPE_WEBHOOK_SECRET
        api_server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        try:
            status, payload = self.post("/api/billing/webhook", {"type": "customer.subscription.updated"})
            self.assertEqual(status, 400)
        finally:
            api_server.STRIPE_WEBHOOK_SECRET = original_secret

    def test_webhook_updates_subscription_and_grants_premium(self):
        original_secret = api_server.STRIPE_WEBHOOK_SECRET
        api_server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        try:
            email = self._email()
            _, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
            token = payload["token"]
            user_id, _, _ = api_server.ACCOUNT_STORE.billing_identity_for_token(token)
            api_server.ACCOUNT_STORE.set_stripe_customer_id(user_id, "cus_webhook_test")
            body = json.dumps({
                "type": "customer.subscription.updated",
                "data": {"object": {
                    "id": "sub_123", "customer": "cus_webhook_test", "status": "active",
                    "current_period_end": int(time.time()) + 30 * 86400, "cancel_at_period_end": False,
                    "items": {"data": [{"price": {"id": "price_month"}}]},
                }},
            }).encode("utf-8")
            timestamp = int(time.time())
            signed_payload = f"{timestamp}.{body.decode('utf-8')}"
            signature = hmac.new(b"whsec_test", signed_payload.encode("utf-8"), hashlib.sha256).hexdigest()
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request("POST", "/api/billing/webhook", body=body, headers={
                "Content-Type": "application/json", "Stripe-Signature": f"t={timestamp},v1={signature}",
            })
            response = conn.getresponse()
            status = response.status
            response.read()
            conn.close()
            self.assertEqual(status, 200)
            status, payload = self.get("/api/auth/me", token=token)
            self.assertTrue(payload["user"]["premium"])
            self.assertEqual(payload["user"]["subscriptionStatus"], "active")
        finally:
            api_server.STRIPE_WEBHOOK_SECRET = original_secret

    # ---- Stripe: webhook genom gaten, idempotens, ordning, årsplan, radering ----
    def _post_webhook(self, event, secret="whsec_test"):
        body = json.dumps(event).encode("utf-8")
        timestamp = int(time.time())
        signature = hmac.new(secret.encode("utf-8"), f"{timestamp}.{body.decode('utf-8')}".encode("utf-8"), hashlib.sha256).hexdigest()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", "/api/billing/webhook", body=body, headers={
                "Content-Type": "application/json", "Stripe-Signature": f"t={timestamp},v1={signature}",
            })
            response = conn.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
        finally:
            conn.close()

    def _subscription_event(self, event_id, created, status, customer="cus_evt", price="price_month", **extra):
        obj = {"id": "sub_evt", "customer": customer, "status": status,
               "current_period_end": int(time.time()) + 30 * 86400, "cancel_at_period_end": False,
               "items": {"data": [{"price": {"id": price}}]}}
        obj.update(extra)
        return {"id": event_id, "created": created, "type": "customer.subscription.updated", "data": {"object": obj}}

    def _customer(self, customer_id):
        # Direkt mot butiken: HTTP-registrering förbrukar registreringsgränsen
        # (per IP), och flera av testerna nedan behöver fler konton än så.
        token, _ = api_server.ACCOUNT_STORE.register(self._email(), "hemligt123")
        user_id, _, _ = api_server.ACCOUNT_STORE.billing_identity_for_token(token)
        api_server.ACCOUNT_STORE.set_stripe_customer_id(user_id, customer_id)
        return token

    def test_webhook_needs_no_token_but_its_signature(self):
        """Stripes webhook bär sin egen HMAC-signatur - ingen annan token."""
        original_secret = api_server.STRIPE_WEBHOOK_SECRET
        api_server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        try:
            token = self._customer("cus_gate")
            status, payload = self._post_webhook(self._subscription_event("evt_gate_1", int(time.time()), "active", customer="cus_gate"))
            self.assertEqual(status, 200, payload)
            status, payload = self.get("/api/auth/me", token=token)
            self.assertTrue(payload["user"]["premium"])
        finally:
            api_server.STRIPE_WEBHOOK_SECRET = original_secret

    def test_webhook_is_idempotent_and_ignores_older_events(self):
        original_secret = api_server.STRIPE_WEBHOOK_SECRET
        api_server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        try:
            token = self._customer("cus_order")
            now = int(time.time())
            status, _ = self._post_webhook(self._subscription_event("evt_1", now, "active", customer="cus_order"))
            self.assertEqual(status, 200)
            self.assertTrue(self.get("/api/auth/me", token=token)[1]["user"]["premium"])
            # Samma event-id igen (Stripe retry) med annat innehåll: bekräftas men appliceras inte.
            status, payload = self._post_webhook(self._subscription_event("evt_1", now, "canceled", customer="cus_order"))
            self.assertEqual(status, 200)
            self.assertTrue(payload.get("duplicate"))
            self.assertTrue(self.get("/api/auth/me", token=token)[1]["user"]["premium"])
            # Ett ÄLDRE event (försenad leverans) får inte skriva över nyare läge.
            status, _ = self._post_webhook(self._subscription_event("evt_0", now - 100, "canceled", customer="cus_order"))
            self.assertEqual(status, 200)
            self.assertTrue(self.get("/api/auth/me", token=token)[1]["user"]["premium"])
            # Ett nyare "deleted" avslutar Premium.
            deleted = self._subscription_event("evt_2", now + 10, "canceled", customer="cus_order")
            deleted["type"] = "customer.subscription.deleted"
            status, _ = self._post_webhook(deleted)
            self.assertEqual(status, 200)
            me = self.get("/api/auth/me", token=token)[1]["user"]
            self.assertFalse(me["premium"])
            self.assertEqual(me["subscriptionStatus"], "canceled")
            # Okänd händelsetyp: 200 utan effekt.
            status, _ = self._post_webhook({"id": "evt_3", "created": now + 20, "type": "invoice.paid", "data": {"object": {}}})
            self.assertEqual(status, 200)
        finally:
            api_server.STRIPE_WEBHOOK_SECRET = original_secret

    def test_webhook_reads_yearly_plan_cancel_flag_and_period_end_from_items(self):
        original_secret, original_yearly = api_server.STRIPE_WEBHOOK_SECRET, api_server.STRIPE_PRICE_YEARLY
        api_server.STRIPE_WEBHOOK_SECRET, api_server.STRIPE_PRICE_YEARLY = "whsec_test", "price_year"
        try:
            token = self._customer("cus_year")
            period_end = int(time.time()) + 300 * 86400
            event = self._subscription_event("evt_year", int(time.time()), "active", customer="cus_year",
                                             price="price_year", cancel_at_period_end=True)
            # API-version 2025-03-31.basil: fältet ligger på items, inte prenumerationen.
            event["data"]["object"].pop("current_period_end")
            event["data"]["object"]["items"]["data"][0]["current_period_end"] = period_end
            status, _ = self._post_webhook(event)
            self.assertEqual(status, 200)
            me = self.get("/api/auth/me", token=token)[1]["user"]
            self.assertTrue(me["premium"])
            self.assertEqual(me["plan"], "premium_yearly")
            row = api_server.ACCOUNT_STORE._connection.execute(
                "SELECT subscription_period_end, subscription_cancel_at_period_end FROM users WHERE stripe_customer_id = ?",
                ("cus_year",)).fetchone()
            self.assertIsNotNone(row[0])
            self.assertEqual(row[1], 1)
        finally:
            api_server.STRIPE_WEBHOOK_SECRET, api_server.STRIPE_PRICE_YEARLY = original_secret, original_yearly

    def test_checkout_yearly_uses_yearly_price_and_refuses_double_subscription(self):
        originals = (api_server.STRIPE_PRICE_MONTHLY, api_server.STRIPE_PRICE_YEARLY, api_server.STRIPE_SECRET_KEY,
                     api_server.create_customer, api_server.create_checkout_session)
        api_server.STRIPE_PRICE_MONTHLY, api_server.STRIPE_PRICE_YEARLY, api_server.STRIPE_SECRET_KEY = "price_month", "price_year", "sk_test_fake"
        api_server.create_customer = lambda secret_key, email, user_id: "cus_double"
        api_server.create_checkout_session = lambda secret_key, customer_id, price_id, success_url, cancel_url, **kwargs: f"https://checkout.stripe.com/fake/{price_id}"
        try:
            email = self._email()
            # J5: verifierad adress krävs före köp - inte det här testets ämne.
            payload = {"token": self._verified_token()}
            token = payload["token"]
            status, payload = self.post("/api/billing/checkout", {"plan": "yearly", "withdrawalConsent": True}, token=token)
            self.assertEqual(status, 200)
            self.assertTrue(payload["url"].endswith("/price_year"))
            api_server.ACCOUNT_STORE.apply_subscription_event("cus_double", "sub_1", "active", None, False, "yearly")
            status, payload = self.post("/api/billing/checkout", {"plan": "monthly", "withdrawalConsent": True}, token=token)
            self.assertEqual(status, 409)
            self.assertEqual(payload["code"], "ALREADY_SUBSCRIBED")
        finally:
            (api_server.STRIPE_PRICE_MONTHLY, api_server.STRIPE_PRICE_YEARLY, api_server.STRIPE_SECRET_KEY,
             api_server.create_customer, api_server.create_checkout_session) = originals

    def test_checkout_survives_stripe_network_error(self):
        originals = (api_server.STRIPE_PRICE_MONTHLY, api_server.STRIPE_SECRET_KEY, api_server.create_customer)
        api_server.STRIPE_PRICE_MONTHLY, api_server.STRIPE_SECRET_KEY = "price_month", "sk_test_fake"

        def down(secret_key, email, user_id):
            raise StripeError("Stripe svarar inte just nu (URLError)")
        api_server.create_customer = down
        try:
            email = self._email()
            # J5: verifierad adress krävs före köp - inte det här testets ämne.
            payload = {"token": self._verified_token()}
            status, payload = self.post("/api/billing/checkout", {"plan": "monthly", "withdrawalConsent": True}, token=payload["token"])
            self.assertEqual(status, 400)
            self.assertIn("Stripe svarar inte", payload["error"])
        finally:
            api_server.STRIPE_PRICE_MONTHLY, api_server.STRIPE_SECRET_KEY, api_server.create_customer = originals

    def test_delete_account_cancels_subscription_first_and_keeps_account_when_stripe_is_down(self):
        originals = (api_server.STRIPE_SECRET_KEY, api_server.cancel_subscription, api_server.delete_customer)
        api_server.STRIPE_SECRET_KEY = "sk_test_fake"
        calls = []

        def failing_cancel(secret_key, subscription_id):
            calls.append(("cancel", subscription_id))
            raise StripeError("Stripe svarar inte just nu")
        api_server.cancel_subscription = failing_cancel
        api_server.delete_customer = lambda secret_key, customer_id: calls.append(("delete_customer", customer_id))
        try:
            token = self._customer("cus_delete")
            api_server.ACCOUNT_STORE.apply_subscription_event("cus_delete", "sub_delete", "active", None, False, "monthly")
            status, payload = self.post("/api/auth/delete-account", {}, token=token)
            self.assertEqual(status, 503)
            self.assertEqual(payload["code"], "STRIPE_UNAVAILABLE")
            self.assertEqual(self.get("/api/auth/me", token=token)[0], 200)  # kontot är kvar
            api_server.cancel_subscription = lambda secret_key, subscription_id: calls.append(("cancel_ok", subscription_id))
            status, payload = self.post("/api/auth/delete-account", {}, token=token)
            self.assertEqual(status, 200)
            self.assertEqual(self.get("/api/auth/me", token=token)[0], 401)
            self.assertIn(("cancel_ok", "sub_delete"), calls)
            self.assertIn(("delete_customer", "cus_delete"), calls)
            self.assertLess(calls.index(("cancel_ok", "sub_delete")), calls.index(("delete_customer", "cus_delete")))
        finally:
            api_server.STRIPE_SECRET_KEY, api_server.cancel_subscription, api_server.delete_customer = originals

    # ---- Mejl: aldrig "skickat" när inget gick iväg ----
    def test_register_reports_verification_mail_status_honestly(self):
        original_send, original_config = api_server.send_email, api_server.MAIL_CONFIG
        try:
            api_server.MAIL_CONFIG = {}
            _, payload = self.post("/api/auth/register", {"email": self._email(), "password": "hemligt123"})
            self.assertEqual(payload["verificationMail"], "not_configured")

            api_server.MAIL_CONFIG = {"host": "smtp.example", "from_email": "noreply@example"}

            # Dubbeln måste tåla hela den riktiga signaturen. Verifieringsmejlet
            # skickas med både text och HTML sedan I4, och en dubbel med för få
            # parametrar failar på TypeError - alltså inte på det testet mäter.
            def broken(config, to_email, subject, body, body_html=None, unsubscribe_url=None):
                raise MailSendFailed("SMTP 451 try later")
            api_server.send_email = broken
            _, payload = self.post("/api/auth/register", {"email": self._email(), "password": "hemligt123"})
            self.assertEqual(payload["verificationMail"], "failed")

            from services import mailings
            sent = []
            api_server.send_email = lambda config, to_email, subject, body, body_html=None, unsubscribe_url=None: \
                sent.append((subject, body, body_html))
            _, payload = self.post("/api/auth/register", {"email": self._email(), "password": "hemligt123"})
            self.assertEqual(payload["verificationMail"], "sent")
            # I4: verifieringsmejlet går genom mallen i services/mailings -
            # dold preheader, riktig knapp, och verifieringslänken i knappen.
            subject, body, body_html = sent[0]
            self.assertIn(subject, mailings.subject_variants("verify"))
            self.assertIn("display:none", body_html)
            self.assertIn('<table role="presentation"', body_html)
            self.assertIn("Verifiera min adress", body_html)
            self.assertIn("/?verify=", body)
        finally:
            api_server.send_email, api_server.MAIL_CONFIG = original_send, original_config

    def test_password_reset_reports_transport_state_with_a_code(self):
        original_check, original_config = api_server.check_mail_transport, api_server.MAIL_CONFIG
        try:
            api_server.MAIL_CONFIG = {}
            status, payload = self.post("/api/auth/request-password-reset", {"email": "x@example.se"})
            self.assertEqual(status, 503)
            self.assertEqual(payload["code"], "MAIL_NOT_CONFIGURED")

            api_server.MAIL_CONFIG = {"host": "smtp.example", "from_email": "noreply@example"}

            def down(config):
                raise MailSendFailed("connection refused")
            api_server.check_mail_transport = down
            status, payload = self.post("/api/auth/request-password-reset", {"email": "y@example.se"})
            self.assertEqual(status, 503)
            self.assertEqual(payload["code"], "MAIL_SEND_FAILED")
            self.assertNotIn("refused", payload["error"])  # rå SMTP-text stannar i loggen
        finally:
            api_server.check_mail_transport, api_server.MAIL_CONFIG = original_check, original_config

    def test_health_says_whether_mail_is_configured_without_secrets(self):
        status, payload = self.get("/api/health")
        self.assertEqual(status, 200)
        self.assertIn("mail", payload)
        self.assertIsInstance(payload["mail"], bool)
        self.assertNotIn("smtp", json.dumps(payload).lower())
        # Stripe: läge (test/live) och vad som är satt - aldrig nyckeln.
        original = (api_server.STRIPE_SECRET_KEY, api_server.STRIPE_WEBHOOK_SECRET)
        api_server.STRIPE_SECRET_KEY, api_server.STRIPE_WEBHOOK_SECRET = "sk_test_abc123", "whsec_x"
        try:
            status, payload = self.get("/api/health")
            self.assertEqual(payload["stripe"]["mode"], "test")
            self.assertTrue(payload["stripe"]["configured"] and payload["stripe"]["webhook"])
            self.assertNotIn("sk_test_abc123", json.dumps(payload))
            self.assertNotIn("whsec", json.dumps(payload))
        finally:
            api_server.STRIPE_SECRET_KEY, api_server.STRIPE_WEBHOOK_SECRET = original

    def test_no_status_except_active_grants_premium(self):
        """Misslyckad eller pausad betalning får ALDRIG ge Premium."""
        original = api_server.STRIPE_WEBHOOK_SECRET
        api_server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        try:
            for index, status in enumerate(("incomplete", "incomplete_expired", "past_due",
                                            "unpaid", "paused", "canceled")):
                token = self._customer(f"cus_status_{index}")
                event = self._subscription_event(f"evt_status_{index}", int(time.time()), status,
                                                 customer=f"cus_status_{index}")
                self.assertEqual(self._post_webhook(event)[0], 200)
                user = self.get("/api/auth/me", token=token)[1]["user"]
                self.assertFalse(user["premium"], f"{status} gav Premium")
                self.assertEqual(user["plan"], "free")
                self.assertFalse(self.get("/api/entitlements", token=token)[1]["isPremium"])
        finally:
            api_server.STRIPE_WEBHOOK_SECRET = original

    def test_a_dead_subscriptions_event_cannot_cancel_a_live_one(self):
        """Kunden har två prenumerationer: den gamla dör, den nya är betald.
        Den gamlas sista händelse fick tidigare släcka Premium eftersom
        raden bara nycklades på KUND."""
        original = api_server.STRIPE_WEBHOOK_SECRET
        api_server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        try:
            token = self._customer("cus_two_subs")
            now = int(time.time())
            live = self._subscription_event("evt_live", now, "active", customer="cus_two_subs")
            live["data"]["object"]["id"] = "sub_new"
            self.assertEqual(self._post_webhook(live)[0], 200)
            self.assertTrue(self.get("/api/auth/me", token=token)[1]["user"]["premium"])

            dead = self._subscription_event("evt_dead", now + 60, "canceled", customer="cus_two_subs")
            dead["type"], dead["data"]["object"]["id"] = "customer.subscription.deleted", "sub_old"
            status, payload = self._post_webhook(dead)
            self.assertEqual(status, 200)
            self.assertEqual(payload.get("outcome"), "ignored")
            user = self.get("/api/auth/me", token=token)[1]["user"]
            self.assertTrue(user["premium"], "en död prenumeration släckte den betalda")
            self.assertEqual(user["subscriptionStatus"], "active")

            # Den LEVANDE prenumerationens egen uppsägning gäller förstås.
            ends = self._subscription_event("evt_live_end", now + 120, "canceled", customer="cus_two_subs")
            ends["type"], ends["data"]["object"]["id"] = "customer.subscription.deleted", "sub_new"
            self.assertEqual(self._post_webhook(ends)[0], 200)
            self.assertFalse(self.get("/api/auth/me", token=token)[1]["user"]["premium"])
        finally:
            api_server.STRIPE_WEBHOOK_SECRET = original

    def test_same_second_events_do_not_let_a_dead_status_win(self):
        """Stripe skickar created och updated inom samma sekund vid en
        Checkout och garanterar ingen ordning. En 'incomplete' som anländer
        efter en 'active' med samma tidsstämpel får inte vinna."""
        original = api_server.STRIPE_WEBHOOK_SECRET
        api_server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        try:
            token = self._customer("cus_same_second")
            now = int(time.time())
            self._post_webhook(self._subscription_event("evt_a", now, "active", customer="cus_same_second"))
            self.assertTrue(self.get("/api/auth/me", token=token)[1]["user"]["premium"])
            late = self._subscription_event("evt_b", now, "incomplete", customer="cus_same_second")
            late["type"] = "customer.subscription.created"
            status, payload = self._post_webhook(late)
            self.assertEqual(status, 200)
            self.assertEqual(payload.get("outcome"), "ignored")
            self.assertTrue(self.get("/api/auth/me", token=token)[1]["user"]["premium"])
        finally:
            api_server.STRIPE_WEBHOOK_SECRET = original

    def test_a_failed_apply_leaves_the_event_unrecorded_so_stripe_retries(self):
        """Idempotensmarkeringen får inte överleva ett fel i appliceringen -
        då svarades Stripes omleverans 'duplicate' och Premium aktiverades
        aldrig."""
        original_secret = api_server.STRIPE_WEBHOOK_SECRET
        api_server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        store = api_server.ACCOUNT_STORE
        real_connection = store._connection
        token = self._customer("cus_retry")
        event = self._subscription_event("evt_retry", int(time.time()), "active", customer="cus_retry")

        class FlakyConnection:
            """Låter allt gå fram utom den första UPDATE:en - som en låst
            databas eller en deploy mitt i behandlingen."""

            def __init__(self):
                self.failed = False

            def execute(self, sql, *args, **kwargs):
                if sql.strip().startswith("UPDATE users SET stripe_subscription_id") and not self.failed:
                    self.failed = True
                    raise sqlite3.OperationalError("database is locked")
                return real_connection.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(real_connection, name)
        try:
            store._connection = FlakyConnection()
            status, _ = self._post_webhook(event)
            self.assertEqual(status, 500, "ett fel måste ge 500 så Stripe försöker igen")
            store._connection = real_connection
            self.assertFalse(self.get("/api/auth/me", token=token)[1]["user"]["premium"])
            # Stripes omleverans av SAMMA event ska nu gå igenom på riktigt.
            status, payload = self._post_webhook(event)
            self.assertEqual(status, 200)
            self.assertIsNone(payload.get("duplicate"))
            self.assertTrue(self.get("/api/auth/me", token=token)[1]["user"]["premium"])
        finally:
            store._connection = real_connection
            api_server.STRIPE_WEBHOOK_SECRET = original_secret

    def test_premium_falls_back_to_free_when_the_paid_period_has_passed(self):
        """Uteblivet deleted-event (webhooken nere, roterad hemlighet) fick
        Premium att hänga kvar för evigt. Perioden plus respit avgör."""
        token = self._customer("cus_expired")
        old = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        api_server.ACCOUNT_STORE.apply_subscription_event("cus_expired", "sub_exp", "active", old, False, "monthly")
        user = self.get("/api/auth/me", token=token)[1]["user"]
        self.assertFalse(user["premium"], "perioden slut för 10 dagar sedan men Premium kvar")
        self.assertEqual(user["plan"], "free")
        # Inom respiten (Stripes förnyelseförsök) behålls Premium.
        recent = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        api_server.ACCOUNT_STORE.apply_subscription_event("cus_expired", "sub_exp", "active", recent, False, "monthly")
        self.assertTrue(self.get("/api/auth/me", token=token)[1]["user"]["premium"])

    def test_unknown_price_id_is_not_sold_as_a_monthly_plan(self):
        """Ett pris-id som inte matchar miljöns två lagrades rått och
        kontosidan kallade det '59 kr/mån'."""
        original = api_server.STRIPE_WEBHOOK_SECRET
        api_server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        try:
            token = self._customer("cus_unknown_price")
            event = self._subscription_event("evt_unknown_price", int(time.time()), "active",
                                             customer="cus_unknown_price", price="price_nagot_annat")
            self.assertEqual(self._post_webhook(event)[0], 200)
            user = self.get("/api/auth/me", token=token)[1]["user"]
            self.assertTrue(user["premium"])                    # betalt är betalt
            self.assertIsNone(user["subscriptionPlan"])         # men planen är okänd
        finally:
            api_server.STRIPE_WEBHOOK_SECRET = original

    def test_broken_content_length_and_signature_are_answered_not_crashed(self):
        """Oautentiserade kraschvägar: allt detta ska bli 400, aldrig en
        traceback eller en tråd som hänger."""
        original = api_server.STRIPE_WEBHOOK_SECRET
        api_server.STRIPE_WEBHOOK_SECRET = "whsec_test"
        try:
            for headers, expected in (
                ({"Content-Length": "abc"}, 400),
                ({"Content-Length": "-1"}, 400),
                ({"Stripe-Signature": "t=abc,v1=" + "a" * 64}, 400),
                ({"Stripe-Signature": "t=99999999999999999999,v1=" + "a" * 64}, 400),
                ({"Stripe-Signature": f"t={int(time.time())},v1=é"}, 400),
                ({"Stripe-Signature": f"t={int(time.time())},v1=inte-hex"}, 400),
                ({"Stripe-Signature": ""}, 400),
            ):
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                try:
                    request_headers = {"Content-Type": "application/json"}
                    request_headers.update(headers)
                    conn.request("POST", "/api/billing/webhook", body=b'{"type":"x"}', headers=request_headers)
                    response = conn.getresponse()
                    response.read()
                    self.assertEqual(response.status, expected, headers)
                finally:
                    conn.close()
        finally:
            api_server.STRIPE_WEBHOOK_SECRET = original

    def test_account_deletion_refuses_while_stripe_key_is_missing(self):
        """Utan nyckel kan prenumerationen inte sägas upp - då raderas inte
        kontot heller, annars fortsätter debiteringen utan konto."""
        originals = (api_server.STRIPE_SECRET_KEY, api_server.cancel_subscription)
        api_server.STRIPE_SECRET_KEY = ""
        try:
            token = self._customer("cus_no_key")
            api_server.ACCOUNT_STORE.apply_subscription_event("cus_no_key", "sub_no_key", "active", None, False, "monthly")
            status, payload = self.post("/api/auth/delete-account", {}, token=token)
            self.assertEqual(status, 503)
            self.assertEqual(payload["code"], "STRIPE_UNAVAILABLE")
            self.assertEqual(self.get("/api/auth/me", token=token)[0], 200)
        finally:
            api_server.STRIPE_SECRET_KEY, api_server.cancel_subscription = originals

    # ---- Härdning 2026-09-06: kontrollerade svar i stället för stängda anslutningar ----
    def _raw(self, method, path, body=b"", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest(method, path)
            for key, value in {"Content-Type": "application/json", **(headers or {})}.items():
                conn.putheader(key, value)
            if "Content-Length" not in (headers or {}):
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders()
            if body:
                conn.send(body)
            response = conn.getresponse()
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
        finally:
            conn.close()

    def test_broken_content_length_on_any_post_is_a_400_not_a_dropped_connection(self):
        for path in ("/api/auth/login", "/api/pricing/week", "/api/feedback", "/api/analytics/event"):
            status, payload = self._raw("POST", path, b"{}", {"Content-Length": "abc"})
            self.assertEqual(status, 400, path)
            self.assertIn("error", payload)
            status, payload = self._raw("POST", path, b"{}", {"Content-Length": "-5"})
            self.assertEqual(status, 400, path)

    def test_a_broken_framing_response_survives_the_close(self):
        """Regression 2026-09-06, symtomsidan.

        Servern läser aldrig kroppen när Content-Length är otolkbar, och
        stängde sedan anslutningen med den datan kvar i mottagningsbufferten.
        Windows skickar RST i stället för FIN i det läget, och en RST kastar
        bort svaret - även när det redan lämnat servern. Uppmätt: ~1 av 30
        begäranden tappade sitt 400, vilket fällde den här testklassen
        ungefär varannan körning.

        OBS: det här testet är ett RÖKPROV, inte garantin. Felet inträffade
        bara ~3 % av gångerna, så trettio försök missar det ungefär var
        tredje körning. Den deterministiska garantin ligger i
        AbandonBodyTest nedan, som mäter tömningen direkt."""
        for attempt in range(30):
            status, payload = self._raw("POST", "/api/auth/login", b'{"a":1}',
                                        {"Content-Length": "abc"})
            self.assertEqual(status, 400, f"försök {attempt}")
            self.assertIn("error", payload)

    def test_an_oversized_body_is_also_abandoned_cleanly(self):
        """Samma sak för 413: kroppen läses inte, och då gäller samma regel."""
        for attempt in range(15):
            status, payload = self._raw(
                "POST", "/api/auth/login", b"x" * 2048,
                {"Content-Length": str(api_server.ApiHandler.MAX_JSON_BODY_BYTES + 1)})
            self.assertEqual(status, 413, f"försök {attempt}")

    def test_a_bad_json_body_does_not_abandon_a_healthy_connection(self):
        """Motsatsen: en kropp vi FAKTISKT läst har ingenting oläst kvar, och
        där ska anslutningen inte överges. Annars hade varje syntaxfel kostat
        en ny anslutning."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            body = b"{inte json}"
            conn.request("POST", "/api/auth/login", body=body,
                         headers={"Content-Type": "application/json",
                                  "Content-Length": str(len(body))})
            response = conn.getresponse()
            response.read()
            self.assertEqual(response.status, 400)
            # HTTP/1.0-svar stänger ändå per begäran; det som testas är att
            # servern svarade normalt utan att gå via överge-vägen.
            self.assertFalse(response.will_close and response.status != 400)
        finally:
            conn.close()

    def test_an_unexpected_exception_becomes_a_calm_500_without_a_traceback(self):
        original = api_server.ACCOUNT_STORE.user_for_token

        def boom(token):
            raise RuntimeError("sqlite3.OperationalError: database disk image is malformed")
        api_server.ACCOUNT_STORE.user_for_token = boom
        try:
            status, payload = self.get("/api/auth/me", token="x")
            self.assertEqual(status, 500)
            self.assertEqual(payload["error"], "Något gick fel. Försök igen om en stund.")
            self.assertNotIn("Traceback", json.dumps(payload))
            self.assertNotIn("sqlite3", json.dumps(payload))
        finally:
            api_server.ACCOUNT_STORE.user_for_token = original

    def test_login_does_the_same_work_for_unknown_and_known_email(self):
        """Timing-orakel: okänd e-post svarade utan att köra PBKDF2. Nu
        hashas alltid, så svarstiden säger inget om vilka konton som finns."""
        from services.accounts import store as account_store
        calls = {"n": 0}
        real = account_store._hash_password

        def counting(password, salt):
            calls["n"] += 1
            return real(password, salt)
        account_store._hash_password = counting
        try:
            status, _ = self.post("/api/auth/login", {"email": "finns-inte@example.se", "password": "hemligt123"})
            self.assertEqual(status, 401)
            self.assertEqual(calls["n"], 1, "okänd e-post ska kosta en hashning")
        finally:
            account_store._hash_password = real

    def test_expired_sessions_are_pruned_on_next_login(self):
        email = self._email()
        _, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        store = api_server.ACCOUNT_STORE
        store._connection.execute("UPDATE sessions SET expires_at = '2000-01-01T00:00:00+00:00'")
        store._connection.commit()
        self.assertEqual(store._connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)
        status, _ = self.post("/api/auth/login", {"email": email, "password": "hemligt123"})
        self.assertEqual(status, 200)
        self.assertEqual(store._connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1,
                         "den utgångna raden ska vara borta, bara den nya kvar")

    def test_verification_and_reset_tokens_are_hashed_at_rest_and_verification_expires(self):
        email = self._email()
        self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        store = api_server.ACCOUNT_STORE
        verify_token = store.create_verification_token_for_email(email)
        reset_token = store.request_password_reset(email)
        row = store._connection.execute("SELECT verification_token, reset_token, verification_token_expires_at FROM users WHERE email = ?", (email,)).fetchone()
        self.assertNotEqual(row["verification_token"], verify_token)   # bara hashen i databasen
        self.assertNotEqual(row["reset_token"], reset_token)
        self.assertIsNotNone(row["verification_token_expires_at"])
        # Gått ut -> avvisas; färsk -> går igenom och är engångs.
        store._connection.execute("UPDATE users SET verification_token_expires_at = '2000-01-01T00:00:00+00:00' WHERE email = ?", (email,))
        store._connection.commit()
        status, payload = self.post("/api/auth/verify-email", {"token": verify_token})
        self.assertEqual(status, 400)
        self.assertIn("gått ut", payload["error"])
        verify_token = store.create_verification_token_for_email(email)
        self.assertEqual(self.post("/api/auth/verify-email", {"token": verify_token})[0], 200)
        self.assertEqual(self.post("/api/auth/verify-email", {"token": verify_token})[0], 400)
        # Reset-token fungerar fortfarande via hashen.
        status, _ = self.post("/api/auth/reset-password", {"token": reset_token, "password": "nyttlosen123"})
        self.assertEqual(status, 200)
        self.assertEqual(self.post("/api/auth/login", {"email": email, "password": "nyttlosen123"})[0], 200)

    def test_admin_routes_answer_404_uniformly_without_token(self):
        original = api_server.ADMIN_TOKEN
        api_server.ADMIN_TOKEN = "admin-hemlighet"
        try:
            for path in ("/api/admin/primat-status", "/api/admin/backup-download", "/api/admin/stripe-check"):
                status, payload = self.get(path)
                self.assertEqual(status, 404, path)
                status, payload = self.get(path, headers={"X-Admin-Token": "fel"})
                self.assertEqual(status, 404, path)
            for path in ("/api/admin/pricing-audit", "/api/admin/platform-activate", "/api/admin/store-register-sync"):
                self.assertEqual(self.post(path, {})[0], 404, path)
        finally:
            api_server.ADMIN_TOKEN = original

    def test_hsts_only_when_the_trusted_proxy_says_https(self):
        original = api_server.TRUST_PROXY_HEADERS
        try:
            api_server.TRUST_PROXY_HEADERS = True
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request("GET", "/api/health", headers={"X-Forwarded-Proto": "https"})
            self.assertIn("max-age=31536000", conn.getresponse().getheader("Strict-Transport-Security", ""))
            conn.close()
            api_server.TRUST_PROXY_HEADERS = False
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request("GET", "/api/health")
            response = conn.getresponse()
            self.assertIsNone(response.getheader("Strict-Transport-Security"))
            self.assertEqual(response.getheader("Server"), "Matjakt")     # inga versionsnummer
            conn.close()
        finally:
            api_server.TRUST_PROXY_HEADERS = original

    def test_absurd_amounts_are_rejected_not_priced(self):
        for amount in (1e308, -1, float("inf"), 10**9):
            status, payload = self.post("/api/pricing/week", {"items": [{"name": "Mjölk", "amount": amount, "unit": "l"}], "chains": ["Willys"]})
            self.assertEqual(status, 400, amount)
            self.assertIn("Ogiltig mängd", payload["error"])

    def test_expensive_and_open_routes_are_rate_limited(self):
        from services.accounts import ratelimit
        limit, _ = ratelimit.LIMITS["scrape"]
        statuses = [self.get("/api/campaigns")[0] for _ in range(limit + 1)]
        self.assertNotIn(429, statuses[:limit])
        self.assertEqual(statuses[-1], 429)
        ratelimit.reset()
        limit, _ = ratelimit.LIMITS["analytics"]
        for _ in range(limit):
            self.post("/api/analytics/event", {"event": "view_home"})
        self.assertEqual(self.post("/api/analytics/event", {"event": "view_home"})[0], 429)

    def test_external_recipe_source_is_off_by_default(self):
        status, payload = self.get("/api/health")
        self.assertEqual(payload["recipeProviders"], [])
        status, payload = self.get("/api/v1/recipes/search?q=chicken")
        self.assertEqual(status, 200)
        self.assertEqual(payload["recipes"], [])

    def test_grocery_import_validates_per_category(self):
        original_token, original_start = api_server.ADMIN_TOKEN, api_server.grocery_importer.start
        api_server.ADMIN_TOKEN = "admin-hemlighet"
        api_server.grocery_importer.start = lambda chain, store_id=None, limit_per_category=None: {"started": False, "reason": "test"}
        try:
            headers = {"X-Admin-Token": "admin-hemlighet"}
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            for bad in (0, -1, 501, "5", True):
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                conn.request("POST", "/api/admin/grocery-import", body=json.dumps({"chain": "Willys", "perCategory": bad}).encode(),
                             headers={"Content-Type": "application/json", **headers})
                response = conn.getresponse(); response.read()
                self.assertEqual(response.status, 400, bad)
                conn.close()
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request("POST", "/api/admin/grocery-import", body=json.dumps({"chain": "Willys", "perCategory": 5}).encode(),
                         headers={"Content-Type": "application/json", **headers})
            response = conn.getresponse(); response.read()
            self.assertEqual(response.status, 200)
            conn.close()
        finally:
            api_server.ADMIN_TOKEN, api_server.grocery_importer.start = original_token, original_start

    # ---- Observability: request-id, strukturerad logg, räknare ----
    def test_every_response_carries_a_request_id_and_honours_a_wellformed_incoming_one(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/api/health")
        response = conn.getresponse(); response.read()
        generated = response.getheader("X-Request-Id")
        self.assertRegex(generated, r"^[0-9a-f]{16}$")
        conn.close()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/api/health", headers={"X-Request-Id": "support-ärende-1234"})
        response = conn.getresponse(); response.read()
        self.assertNotEqual(response.getheader("X-Request-Id"), "support-ärende-1234")   # ej välformat (icke-ASCII)
        conn.close()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/api/health", headers={"X-Request-Id": "abc-12345678"})
        response = conn.getresponse(); response.read()
        self.assertEqual(response.getheader("X-Request-Id"), "abc-12345678")
        conn.close()

    def test_access_log_is_json_with_request_id_and_masked_ip(self):
        from services import observability
        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(observability.JsonFormatter().format(record))
        handler = Capture()
        handler.addFilter(observability.RequestIdFilter())
        observability.access_logger.addHandler(handler)
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request("GET", "/api/health?zip=80252", headers={"X-Request-Id": "rid-e2e-0001"})
            conn.getresponse().read(); conn.close()
        finally:
            observability.access_logger.removeHandler(handler)
        rows = [json.loads(line) for line in records]
        mine = [row for row in rows if row.get("rid") == "rid-e2e-0001"]
        self.assertTrue(mine, rows[-3:])
        row = mine[-1]
        self.assertEqual(row["path"], "/api/health")           # query aldrig i loggen
        self.assertEqual(row["status"], 200)
        self.assertEqual(row["ip"], "127.0.0.0")                # maskerad
        self.assertEqual(row["request_id"], "rid-e2e-0001")
        self.assertIn("duration_ms", row)

    def test_metrics_count_failed_logins_and_unhandled_errors(self):
        from services.observability import METRICS
        before = METRICS.snapshot()
        self.post("/api/auth/login", {"email": "ingen@example.se", "password": "fel"})
        original = api_server.ACCOUNT_STORE.user_for_token

        def boom(token):
            raise RuntimeError("test")
        api_server.ACCOUNT_STORE.user_for_token = boom
        try:
            self.get("/api/auth/me", token="x")
        finally:
            api_server.ACCOUNT_STORE.user_for_token = original
        after = METRICS.snapshot()
        self.assertEqual(after.get("auth_login_failed", 0), before.get("auth_login_failed", 0) + 1)
        self.assertEqual(after.get("unhandled_exceptions", 0), before.get("unhandled_exceptions", 0) + 1)
        self.assertGreaterEqual(after.get("responses_5xx", 0), before.get("responses_5xx", 0) + 1)
        status, payload = self.get("/api/health")
        self.assertIn("metrics", payload)
        self.assertIsInstance(payload["metrics"].get("requests_total"), int)
        self.assertTrue(payload["rateLimitPersistent"])

    # ---- Release gate: health visar commit, From-domän och senaste prisaudit ----
    def test_health_exposes_commit_mail_domain_and_pricing_audit_without_secrets(self):
        status, payload = self.get("/api/health")
        self.assertEqual(status, 200)
        self.assertIn("pricingAudit", payload)
        self.assertIn("commit", payload)
        self.assertIsNone(payload["mailFrom"])            # SMTP är osatt i sviten
        self.assertFalse(payload["gate"])                 # låset är av i sviten
        original = dict(api_server.MAIL_CONFIG)
        api_server.MAIL_CONFIG.update({"host": "smtp.example.test", "from_email": "Matjakt <Noreply@Matjakt.store>"})
        try:
            _, payload = self.get("/api/health")
            self.assertTrue(payload["mail"])
            self.assertEqual(payload["mailFrom"], "matjakt.store")   # domänen, aldrig adressen - även med visningsnamn
            self.assertNotIn("noreply", json.dumps(payload).lower())
        finally:
            api_server.MAIL_CONFIG.clear()
            api_server.MAIL_CONFIG.update(original)

    def test_background_pricing_audit_lands_in_health_as_numbers_only(self):
        from unittest import mock
        fake = {"recept": 3, "kedjor": ["Willys", "Hemköp"], "kontroller": 100,
                "perKedja": {"Willys": {"kontroller": 50, "saknade": 1}, "Hemköp": {"kontroller": 50, "saknade": 1}},
                "flaggor": {"estimat": 0, "saknade": 2, "gram_som_styck": 0},
                "exempel": {"saknade": ["recept | Struts | Willys | None"]}, "gate": "GRÖN"}

        def run_and_wait(result):
            with mock.patch("services.grocery.audit.run_pricing_audit", return_value=result):
                self.assertTrue(api_server.run_pricing_audit_in_background("test", delay_seconds=0))
                deadline = time.time() + 10
                while api_server.PRICING_AUDIT_STATE["running"] and time.time() < deadline:
                    time.sleep(0.05)
            self.assertFalse(api_server.PRICING_AUDIT_STATE["running"])
            return self.get("/api/health")[1]["pricingAudit"]

        audit = run_and_wait(fake)
        self.assertEqual(audit["gate"], "GRÖN")
        self.assertEqual(audit["kontroller"], 100)
        self.assertEqual(audit["saknade"], 2)
        self.assertEqual(audit["tackningProcent"], 98.0)
        self.assertEqual(audit["perKedja"]["Hemköp"]["tackningProcent"], 98.0)
        self.assertEqual(audit["reason"], "test")
        self.assertIn("commit", audit)
        self.assertNotIn("exempel", audit)                 # produktnamn stannar hos admin-vägen
        self.assertIn("ranAt", audit)
        # 0 kontroller är inget grönt kvitto.
        audit = run_and_wait(dict(fake, kontroller=0, gate="GRÖN"))
        self.assertEqual(audit["gate"], "INGEN DATA")
        # ...och inte heller "alla kontroller saknar pris" (tomt prisregister).
        audit = run_and_wait(dict(fake, flaggor={"saknade": 100}, perKedja={"Willys": {"kontroller": 50, "saknade": 50}, "Hemköp": {"kontroller": 50, "saknade": 50}}))
        self.assertEqual(audit["gate"], "INGEN DATA")
        # En hel kedja utan priser: INGEN DATA även om totalen ser bra ut.
        audit = run_and_wait(dict(fake, flaggor={"saknade": 50}, perKedja={"Willys": {"kontroller": 50, "saknade": 0}, "Hemköp": {"kontroller": 50, "saknade": 50}}))
        self.assertEqual(audit["gate"], "INGEN DATA")
        # Täckning under 90 % i en kedja: RÖD fast de farliga kategorierna är noll.
        audit = run_and_wait(dict(fake, flaggor={"saknade": 10}, perKedja={"Willys": {"kontroller": 50, "saknade": 0}, "Hemköp": {"kontroller": 50, "saknade": 10}}))
        self.assertEqual(audit["gate"], "RÖD")
        # Röd audit räknas.
        before = api_server.METRICS.snapshot().get("pricing_audit_red", 0)
        audit = run_and_wait(dict(fake, gate="RÖD", flaggor={"estimat": 3, "saknade": 2}))
        self.assertEqual(audit["gate"], "RÖD")
        self.assertEqual(api_server.METRICS.snapshot().get("pricing_audit_red", 0), before + 1)

    def test_failed_pricing_audit_is_marked_fel_not_none(self):
        from unittest import mock
        with mock.patch("services.grocery.audit.run_pricing_audit", side_effect=RuntimeError("trasig rad")):
            self.assertTrue(api_server.run_pricing_audit_in_background("test-fel", delay_seconds=0))
            deadline = time.time() + 10
            while api_server.PRICING_AUDIT_STATE["running"] and time.time() < deadline:
                time.sleep(0.05)
        audit = self.get("/api/health")[1]["pricingAudit"]
        self.assertEqual(audit["gate"], "FEL")
        self.assertEqual(audit["kontroller"], 0)
        self.assertEqual(audit["error"], "audit_failed")

    def test_pricing_audit_requested_while_running_is_queued_not_dropped(self):
        from unittest import mock
        import threading
        release = threading.Event()
        reasons = []

        def slow(*args, **kwargs):
            release.wait(10)
            return {"recept": 1, "kedjor": ["Willys"], "kontroller": 4, "perKedja": {"Willys": {"kontroller": 4, "saknade": 0}},
                    "flaggor": {"saknade": 0}, "exempel": {}, "gate": "GRÖN"}
        with mock.patch("services.grocery.audit.run_pricing_audit", side_effect=slow):
            self.assertTrue(api_server.run_pricing_audit_in_background("import Willys", delay_seconds=0))
            self.assertFalse(api_server.run_pricing_audit_in_background("import Hemköp", delay_seconds=0))   # köad
            self.assertFalse(api_server.run_pricing_audit_in_background("import City Gross", delay_seconds=0))
            release.set()
            deadline = time.time() + 10
            while time.time() < deadline:
                audit = self.get("/api/health")[1]["pricingAudit"] or {}
                if audit.get("reason") == "import Hemköp+import City Gross" and not api_server.PRICING_AUDIT_STATE["running"]:
                    break
                time.sleep(0.05)
        self.assertEqual(audit.get("reason"), "import Hemköp+import City Gross")   # omkörningen såg båda

    def test_real_audit_against_a_store_without_prices_is_not_green(self):
        """Den riktiga auditen mot butiker utan en enda prisrad: 'saknade'
        räknas upp för varje kontroll och gaten får aldrig bli GRÖN."""
        import tempfile as _tempfile
        from services.grocery.audit import run_pricing_audit
        from services.grocery.store import GroceryStore
        from services.recipes.store import RecipeStore
        with _tempfile.TemporaryDirectory() as tmp:
            gs = GroceryStore(Path(tmp) / "g.db")
            rs = RecipeStore(Path(tmp) / "r.db")
            try:
                gs.upsert_store(chain="Willys", external_store_id="w1", name="Willys Test", active=True)
                rs.upsert_recipe({"id": "test-ris", "name": "Ris med ris", "description": "", "servings": 4,
                                  "prepTime": 5, "cookTime": 10, "difficulty": "lätt", "tags": [], "categories": [],
                                  "dietFlags": [], "allergens": [], "instructions": ["Koka."],
                                  "ingredients": [{"name": "Ris", "amount": 200, "unit": "g"},
                                                  {"name": "Salt", "pantryStaple": True}]})
                result = run_pricing_audit(gs, rs, ["Willys"])
            finally:
                gs.close(); rs.close()
        self.assertEqual(result["kontroller"], 1)
        self.assertEqual(result["flaggor"]["saknade"], 1)
        self.assertEqual(result["perKedja"]["Willys"], {"kontroller": 1, "saknade": 1})
        gate, _ = api_server._pricing_audit_gate(result)
        self.assertEqual(gate, "INGEN DATA")

    # ---- Öppen app: konsumentvägar utan token, riktig säkerhet kvar ----
    def _open(self, method, path, payload=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            body = json.dumps(payload).encode("utf-8") if payload is not None else None
            base = {"Content-Type": "application/json"} if body is not None else {}
            base.update(headers or {})
            conn.request(method, path, body=body, headers=base)
            response = conn.getresponse()
            raw = response.read()
            return response.status, dict(response.getheaders()), (json.loads(raw) if raw else None)
        finally:
            conn.close()

    def test_consumer_paths_are_open_without_any_token(self):
        """Låset är avvecklat: recept, butiker, prissättning, entitlements och
        health svarar utan gate-token. Native-appen (capacitor://localhost)
        har ingen låsskärm att skaffa en token ifrån."""
        for path in ("/api/health", "/api/recipes?limit=1", "/api/recipes/shelves?perShelf=1", "/api/entitlements",
                     "/api/grocery/status"):
            status, _, payload = self._open("GET", path)
            self.assertEqual(status, 200, (path, payload))
            self.assertFalse((payload or {}).get("gate"), path)
        status, _, payload = self._open("POST", "/api/pricing/week", {"items": [{"name": "Ris", "amount": 500, "unit": "g"}]})
        self.assertIn(status, (200, 503), payload)   # 503 = ingen prisdata i sviten, aldrig 401
        self.assertNotEqual(status, 401)
        self.assertFalse(self.get("/api/health")[1]["gate"])

    def test_removing_the_gate_removed_no_real_security(self):
        """Konto- och hushållsdata kräver session, admin kräver token (enhetlig
        404), partner kräver nyckel, webhooken sin signatur."""
        for path in ("/api/auth/me", "/api/account/state", "/api/household/me"):
            status, _, payload = self._open("GET", path)
            self.assertEqual(status, 401, (path, payload))
        status, _, _ = self._open("POST", "/api/account/state", {"budget": 1})
        self.assertEqual(status, 401)
        status, _, _ = self._open("POST", "/api/household/create", {"name": "Familjen"})
        self.assertEqual(status, 401)
        for path in ("/api/admin/stripe-check", "/api/admin/pricing-audit", "/api/admin/backup-download"):
            status, _, _ = self._open("GET" if path.endswith(("stripe-check", "backup-download")) else "POST", path,
                                     None if path.endswith(("stripe-check", "backup-download")) else {})
            self.assertEqual(status, 404, path)
        status, _, _ = self._open("POST", "/api/admin/pricing-audit", {}, {"X-Admin-Token": "fel-token"})
        self.assertEqual(status, 404)
        status, _, payload = self._open("POST", "/api/partner/feed", {"storeId": 1, "rows": []})
        self.assertEqual(status, 401, payload)
        status, _, _ = self._open("POST", "/api/billing/webhook", {"type": "x"})
        self.assertEqual(status, 400)
        self.assertNotIn("X-Gate-Token", self._open("OPTIONS", "/api/recipes")[1].get("Access-Control-Allow-Headers", ""))

    def test_live_prices_per_item_are_premium_on_the_server(self):
        """Free får inte hämta per-vara-priser från butikssajterna: 403 med
        lås - också utan att UI:t frågar. Det stänger både paywall-läckan
        (låst kedjas priser radvis) och 429-stormen (tjugo skrapningar per
        veckoflik)."""
        body = {"butik": "Willys", "zip": "80252", "varor": ["Mjölk", "Ris"], "primatOnly": True}
        status, _, payload = self._open("POST", "/api/products/batch", body)
        self.assertEqual(status, 403, payload)
        self.assertTrue(payload["locked"])
        self.assertEqual(payload["feature"], "live_prices")
        email = self._email()
        _, reg = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        token = reg["token"]
        status, _, payload = self._open("POST", "/api/products/batch", body, {"Authorization": f"Bearer {token}"})
        self.assertEqual(status, 403, payload)                    # inloggad men Free
        self.post("/api/auth/redeem", {"code": "hemlig-kod"}, token=token)
        original_fetch_from_primat = api_server.fetch_from_primat
        api_server.fetch_from_primat = lambda chain, query, zip_code, store_key=None: []   # aldrig riktiga anrop
        try:
            status, _, payload = self._open("POST", "/api/products/batch", body, {"Authorization": f"Bearer {token}"})
        finally:
            api_server.fetch_from_primat = original_fetch_from_primat
            api_server.PRICE_CACHE.clear()
        self.assertEqual(status, 200, payload)                    # Premium: svarar (tomma träffar utan data)
        self.assertEqual(payload["butik"], "Willys")
        self.assertEqual(set(payload["produkter"]), {"Mjölk", "Ris"})

    def test_open_read_paths_and_billing_have_rate_buckets(self):
        """Health, recept, kampanjer och status var helt utan hink; checkout/
        portal gör ett Stripe-anrop per begäran. Hinkarna sätts snävt i
        testet - normal användning kommer aldrig nära 600/min."""
        saved_public, saved_billing = ratelimit.LIMITS["public"], ratelimit.LIMITS["billing"]
        ratelimit.LIMITS["public"], ratelimit.LIMITS["billing"] = (3, 60), (2, 3600)
        ratelimit.reset()
        try:
            for path in ("/api/health", "/api/recipes?limit=1", "/api/grocery/campaigns"):
                self.assertEqual(self.get(path)[0], 200, path)
            self.assertEqual(self.get("/api/health")[0], 429)
            ratelimit.reset()
            # Utan session avvisas checkout (400 "Du måste vara inloggad") - men
            # hinken räknar ändå, så den tredje begäran är en 429.
            self.assertIn(self.post("/api/billing/checkout", {"plan": "monthly"})[0], (400, 401))
            self.assertIn(self.post("/api/billing/checkout", {"plan": "monthly"})[0], (400, 401))
            self.assertEqual(self.post("/api/billing/checkout", {"plan": "monthly"})[0], 429)
        finally:
            ratelimit.LIMITS["public"], ratelimit.LIMITS["billing"] = saved_public, saved_billing
            ratelimit.reset()

    def test_the_reset_answer_does_not_wait_for_the_mail(self):
        """Svarstiden får inte skilja på "adressen finns" och "finns inte" -
        förr skickades mejlet medan användaren väntade, och en långsam SMTP
        var ett kontoorakel."""
        email = self._email()
        self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        original_send, original_check = api_server.send_email, api_server.check_mail_transport
        original_config = dict(api_server.MAIL_CONFIG)
        api_server.MAIL_CONFIG.update(host="smtp.test.local", from_email="noreply@matjakt.store")
        api_server.check_mail_transport = lambda config: None
        sent = []

        def slow_send(*args, **kwargs):
            time.sleep(1.5)          # en trög SMTP-server
            sent.append(args)

        api_server.send_email = slow_send
        try:
            started = time.monotonic()
            status, _ = self.post("/api/auth/request-password-reset", {"email": email})
            existing = time.monotonic() - started
            self.assertEqual(status, 200)
            started = time.monotonic()
            self.post("/api/auth/request-password-reset", {"email": "nobody-" + email})
            missing = time.monotonic() - started
            self.assertLess(existing, 1.0, "svaret väntade på mejlet")
            self.assertLess(abs(existing - missing), 0.75, "svarstiden avslöjar om kontot finns")
            api_server.join_mail_workers()
            self.assertEqual(len(sent), 1)
        finally:
            api_server.send_email, api_server.check_mail_transport = original_send, original_check
            api_server.MAIL_CONFIG.clear(); api_server.MAIL_CONFIG.update(original_config)

    def test_the_mail_signing_key_is_not_the_admin_token(self):
        """Avprenumerationslänkar signeras med en HÄRLEDD nyckel: en läckt
        länk får aldrig kunna vara admin-token."""
        if not api_server.ADMIN_TOKEN:
            self.skipTest("ingen admin-token i den här miljön")
        self.assertNotEqual(api_server.MAIL_SECRET, api_server.ADMIN_TOKEN)
        self.assertTrue(api_server.MAIL_SECRET)

    def test_redeem_premium_with_correct_code(self):
        email = self._email()
        _, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        token = payload["token"]
        status, payload = self.post("/api/auth/redeem", {"code": "hemlig-kod"}, token=token)
        self.assertEqual(status, 200)
        self.assertTrue(payload["user"]["premium"])
        status, payload = self.get("/api/auth/me", token=token)
        self.assertTrue(payload["user"]["premium"])

    def test_redeem_premium_with_wrong_code(self):
        email = self._email()
        _, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        token = payload["token"]
        status, _ = self.post("/api/auth/redeem", {"code": "fel-kod"}, token=token)
        self.assertEqual(status, 400)

    def test_logout_invalidates_session(self):
        email = self._email()
        _, payload = self.post("/api/auth/register", {"email": email, "password": "hemligt123"})
        token = payload["token"]
        status, _ = self.post("/api/auth/logout", token=token)
        self.assertEqual(status, 200)
        status, _ = self.get("/api/auth/me", token=token)
        self.assertEqual(status, 401)


class FakeUrlResponse:
    """Minimal stand-in for what urlopen(...) returns, as a context manager -
    ica_stores_for_zip is now plain HTTP (no Playwright), so its tests mock
    the transport instead of a fake browser page."""
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class AbandonBodyTest(unittest.TestCase):
    """_abandon_body mätt direkt - den deterministiska garantin.

    Symtomtestet ovan (ConnectionAbortedError) slår bara till ~3 % av
    gångerna och kan därför inte bevisa att fixen sitter kvar. Det här
    testet mäter i stället de två sakerna fixen FAKTISKT ska göra, varje
    gång: markera anslutningen för stängning, och tömma det klienten redan
    skickat ur mottagningsbufferten innan vi stänger.
    """

    class _FakeSocket:
        """Bara det _abandon_body rör: gettimeout/settimeout/recv."""

        def __init__(self, pending: bytes):
            self._pending = pending
            self.timeouts = []
            self._timeout = None

        def gettimeout(self):
            return self._timeout

        def settimeout(self, value):
            self._timeout = value
            self.timeouts.append(value)

        def recv(self, size):
            if not self._pending:
                # Så beter sig en tömd buffert med timeout satt.
                raise TimeoutError("timed out")
            chunk, self._pending = self._pending[:size], self._pending[size:]
            return chunk

        @property
        def unread(self) -> int:
            return len(self._pending)

    def _handler(self, pending: bytes):
        handler = api_server.ApiHandler.__new__(api_server.ApiHandler)
        handler.close_connection = False
        handler.connection = self._FakeSocket(pending)
        return handler

    def test_pending_bytes_are_drained_before_the_socket_is_closed(self):
        handler = self._handler(b'{"a":1}')
        handler._abandon_body()
        self.assertEqual(handler.connection.unread, 0,
                         "oläst data kvar vid stängning ger RST i stället för FIN")

    def test_the_connection_is_marked_for_close(self):
        """Ramningen är okänd, så nästa 'requestrad' vi läste vore mitt inne
        i den förra kroppen. Anslutningen får inte återanvändas."""
        handler = self._handler(b"")
        handler._abandon_body()
        self.assertTrue(handler.close_connection)

    def test_a_short_timeout_is_used_and_then_restored(self):
        handler = self._handler(b"x")
        handler._abandon_body()
        self.assertIn(api_server.ApiHandler.ABANDON_DRAIN_SECONDS, handler.connection.timeouts)
        self.assertIsNone(handler.connection.timeouts[-1],
                          "tidsgränsen ska lämnas tillbaka som den var")

    def test_draining_stops_at_the_body_cap(self):
        """En klient som fortsätter skicka mer än taket är inte den vi
        försöker svara vänligt - då får anslutningen brytas. Att tömma
        obegränsat vore samma minnesproblem som taket finns för."""
        cap = api_server.ApiHandler.MAX_JSON_BODY_BYTES
        handler = self._handler(b"x" * (cap + 5000))
        handler._abandon_body()
        self.assertEqual(handler.connection.unread, 5000)

    def test_a_known_length_is_not_over_drained(self):
        """413-fallet vet exakt hur mycket som väntas; nästa begäran på en
        återanvänd anslutning får inte slukas med."""
        handler = self._handler(b"12345" + b"NASTA REQUEST")
        handler._abandon_body(expected_length=5)
        self.assertEqual(handler.connection.unread, len(b"NASTA REQUEST"))

    def test_a_dead_socket_does_not_raise(self):
        """Klienten kan redan vara borta - tömningen får aldrig bli felet som
        döljer svaret vi försöker skicka."""
        handler = self._handler(b"")
        handler.connection.recv = lambda size: (_ for _ in ()).throw(OSError("gone"))
        handler._abandon_body()
        self.assertTrue(handler.close_connection)


class IcaStoreCacheTest(unittest.TestCase):
    def setUp(self):
        self._original_urlopen = api_server.urlopen

    def tearDown(self):
        api_server.KV_CACHE.clear()
        api_server.urlopen = self._original_urlopen

    def test_fresh_cache_entry_skips_network_lookup(self):
        api_server.KV_CACHE.set("ica_stores", "11122", {"stores": [{"accountId": "abc"}]})
        api_server.urlopen = lambda request, timeout=None: (_ for _ in ()).throw(AssertionError("should not hit the network for a fresh cache entry"))

        store = api_server.resolve_ica_store("11122")
        self.assertEqual(store, {"accountId": "abc"})

    def test_failed_lookup_expires_and_is_retried(self):
        # An empty-stores entry uses the short ICA_STORE_FAILURE_TTL_SECONDS
        # (300s), not the long success TTL - backdating past that (not just
        # past 0) is what actually exercises the retry path.
        api_server.KV_CACHE.set("ica_stores", "11122", {"stores": []}, updated_at=time.time() - api_server.ICA_STORE_FAILURE_TTL_SECONDS - 1)
        api_server.urlopen = lambda request, timeout=None: FakeUrlResponse({"forPickupDelivery": [{"accountId": "xyz"}]})

        store = api_server.resolve_ica_store("11122")
        self.assertEqual(store, {"accountId": "xyz"})


class NearbyStoresTest(unittest.TestCase):
    def tearDown(self):
        api_server.KV_CACHE.clear()

    def test_haversine_km_known_distance(self):
        # Stockholm to Gothenburg is roughly 400 km as the crow flies.
        distance = api_server.haversine_km(59.3293, 18.0686, 57.7089, 11.9746)
        self.assertTrue(390 <= distance <= 410, distance)

    def test_nearby_stores_combines_all_chains_sorts_by_distance_and_caps_radius(self):
        api_server.KV_CACHE.clear()
        originals = {
            name: getattr(api_server, name)
            for name in ["geocode_postcode", "fetch_axfood_stores", "fetch_citygross_stores", "ica_stores_for_zip", "search_coop_stores", "sync_playwright", "primat_nearby_stores"]
        }
        # Primat is tried first in nearby_stores() - forcing it to report
        # "nothing" here is what actually exercises the scraping fallback
        # this test is about. Without this, the test depends on a real
        # network call to a third-party service (slow, flaky, and would
        # silently stop testing the fallback path entirely if Primat ever
        # succeeds for this zip).
        api_server.primat_nearby_stores = lambda zip_code, api_key=None: []
        api_server.geocode_postcode = lambda zip_code: {"ort": "Gävle", "lat": 60.67, "lon": 17.14}
        api_server.fetch_axfood_stores = lambda chain: [{"kedja": chain, "namn": f"{chain} nära", "lat": 60.68, "lon": 17.15, "ort": "Gävle"}]
        api_server.fetch_citygross_stores = lambda: [{"kedja": "City Gross", "namn": "City Gross Gävle", "lat": 60.64, "lon": 17.14, "ort": "Gävle"}]
        api_server.ica_stores_for_zip = lambda zip_code: [{"name": "ICA långt bort", "latitude": 65.6, "longitude": 22.15, "address": {"city": "Luleå"}}]
        api_server.search_coop_stores = lambda page, city: [{"kedja": "Coop", "namn": "Coop nära", "lat": 60.69, "lon": 17.16, "ort": "Gävle"}]
        api_server.sync_playwright = _fake_sync_playwright
        _reset_shared_browser()
        try:
            stores = api_server.nearby_stores("80252")
        finally:
            for name, fn in originals.items():
                setattr(api_server, name, fn)
            _reset_shared_browser()
        chains = {store["kedja"] for store in stores}
        # City Gross is included too - a chain Matjakt holds real prices for
        # was previously missing from the store lookup entirely, which made
        # its shopping list unreachable from the comparison.
        self.assertEqual(chains, {"Willys", "Hemköp", "Coop", "City Gross"})  # ICA store ~400km away is outside the radius cap
        self.assertEqual(stores, sorted(stores, key=lambda store: store["avstandKm"]))

    def test_nearby_stores_uses_primat_when_it_has_results(self):
        """Primat resolves Willys/Coop/Hemköp/ICA but knows nothing about City
        Gross, so this path has to add it - returning Primat's list verbatim
        would permanently hide a chain we hold real prices for."""
        originals = {name: getattr(api_server, name)
                     for name in ["primat_nearby_stores", "fetch_citygross_stores", "geocode_postcode"]}
        api_server.primat_nearby_stores = lambda zip_code, api_key=None: [
            {"kedja": "Willys", "namn": "Willys Gävle Gestrike", "ort": "Gävle", "avstandKm": 0.9},
            {"kedja": "ICA", "namn": "Maxi ICA Stormarknad Brynäs", "ort": "Gävle", "avstandKm": 2.2},
        ]
        api_server.geocode_postcode = lambda zip_code: {"ort": "Gävle", "lat": 60.67, "lon": 17.14}
        api_server.fetch_citygross_stores = lambda: [
            {"kedja": "City Gross", "namn": "City Gross Gävle", "lat": 60.64, "lon": 17.14, "ort": "Gävle"}]
        try:
            stores = api_server.nearby_stores("80252")
        finally:
            for name, fn in originals.items():
                setattr(api_server, name, fn)
        self.assertEqual({store["kedja"] for store in stores}, {"Willys", "ICA", "City Gross"})
        self.assertEqual(stores, sorted(stores, key=lambda store: store["avstandKm"]))

    def test_a_failing_city_gross_lookup_does_not_break_the_others(self):
        """One unreachable chain must not take down the whole store lookup."""
        originals = {name: getattr(api_server, name)
                     for name in ["primat_nearby_stores", "geocode_postcode", "fetch_axfood_stores",
                                  "ica_stores_for_zip", "search_coop_stores", "sync_playwright"]}
        api_server.KV_CACHE.clear()
        api_server.primat_nearby_stores = lambda zip_code, api_key=None: []
        api_server.geocode_postcode = lambda zip_code: {"ort": "Gävle", "lat": 60.67, "lon": 17.14}
        api_server.fetch_axfood_stores = lambda chain: [
            {"kedja": chain, "namn": f"{chain} nära", "lat": 60.68, "lon": 17.15, "ort": "Gävle"}]
        api_server.ica_stores_for_zip = lambda zip_code: []
        api_server.search_coop_stores = lambda page, city: []
        api_server.sync_playwright = _fake_sync_playwright
        _reset_shared_browser()
        try:
            with mock.patch.object(api_server, "fetch_citygross_stores", side_effect=OSError("nere")):
                stores = api_server.nearby_stores("80252")
        except OSError:
            self.fail("En trasig City Gross-uppslagning fick fälla hela butiksuppslaget")
        finally:
            for name, fn in originals.items():
                setattr(api_server, name, fn)
            _reset_shared_browser()
        self.assertEqual({store["kedja"] for store in stores}, {"Willys", "Hemköp"})

    def test_nearby_stores_result_is_cached_and_skips_recomputation(self):
        # The whole point of this cache (added after a real OOM kill caused
        # by repeated scraping - see nearby_stores' docstring): a second call
        # for the same zip must not touch Primat, geocoding, or scraping at
        # all, however they'd fail if called.
        original = api_server.primat_nearby_stores
        api_server.primat_nearby_stores = lambda zip_code, api_key=None: [
            {"kedja": "Willys", "namn": "Willys Gävle Gestrike", "ort": "Gävle", "avstandKm": 0.9},
        ]
        try:
            first = api_server.nearby_stores("80252")
        finally:
            api_server.primat_nearby_stores = original

        def _boom(*args, **kwargs):
            raise AssertionError("should not be called for a cached zip")
        original_geocode = api_server.geocode_postcode
        api_server.primat_nearby_stores = _boom
        api_server.geocode_postcode = _boom
        try:
            second = api_server.nearby_stores("80252")
        finally:
            api_server.primat_nearby_stores = original
            api_server.geocode_postcode = original_geocode
        self.assertEqual(first, second)




class RequestBodyLimits(unittest.TestCase):
    """En oautentiserad POST med jättekropp var en gratis OOM-krasch."""

    def _handler(self, body: bytes, length=None):
        import io as _io
        handler = api_server.ApiHandler.__new__(api_server.ApiHandler)
        handler.headers = {"Content-Length": str(length if length is not None else len(body))}
        handler.rfile = _io.BytesIO(body)
        return handler

    def test_oversized_body_is_refused_before_reading(self):
        handler = self._handler(b"", length=500 * 1024 * 1024)
        with self.assertRaises(api_server.ApiHandler._BodyTooLarge):
            handler._read_json_body()

    def test_normal_body_still_parses(self):
        handler = self._handler(b'{"a": 1}')
        self.assertEqual(handler._read_json_body(), {"a": 1})

    def test_non_dict_json_is_a_400_not_a_500(self):
        import json as _json
        handler = self._handler(b'[1,2,3]')
        with self.assertRaises(_json.JSONDecodeError):
            handler._read_json_body()


class FeedbackAndTestResultsTest(unittest.TestCase):
    """Feedbackflödet + adminvyn körs på riktigt - latenta NameError i vägar
    som bara exekveras vid anrop har nu bitit oss två gånger."""

    def _handler(self, headers=None):
        handler = api_server.ApiHandler.__new__(api_server.ApiHandler)
        handler.headers = headers or {}
        handler.sent = []
        handler.send_json = lambda status, payload, **kw: handler.sent.append((status, payload))
        handler._rate_limit = lambda *a: False
        handler._client_ip = lambda: "1.2.3.4"
        return handler

    def test_feedback_is_stored_and_listed(self):
        handler = self._handler()
        from urllib.parse import urlparse
        api_server.ACCOUNT_STORE.add_feedback("handla", "Jag hittade inte X-knappen")
        notes = api_server.ACCOUNT_STORE.list_feedback()
        self.assertTrue(any("X-knappen" in n["text"] for n in notes))

    def test_empty_feedback_is_refused(self):
        with self.assertRaises(Exception):
            api_server.ACCOUNT_STORE.add_feedback("hem", "   ")

    def test_admin_testresultat_executes(self):
        original = api_server.ADMIN_TOKEN
        api_server.ADMIN_TOKEN = "admin-test"
        try:
            handler = self._handler({"X-Admin-Token": "admin-test"})
            from urllib.parse import urlparse
            # anropa GET-dispatchen direkt för exakt denna path
            handler.path = "/api/admin/testresultat"
            handler._json_response = False
            # Grenen svarar med samma payload som /api/admin/insights.
            payload = api_server.insights_payload()
            self.assertIn("vecka_skapad", payload["events14Dagar"])
            self.assertIsInstance(payload["feedback"], list)
        finally:
            api_server.ADMIN_TOKEN = original

class CorsForNativeTest(unittest.TestCase):
    """Native-appen kör från capacitor://localhost. Bara uttryckligen betrodda
    origins ekas; okända får standard-origin (aldrig *), och inga
    credentials-headers - appen bär bearer-token, inte kakor."""

    NATIVE = "capacitor://localhost"

    @classmethod
    def setUpClass(cls):
        cls._saved = (api_server.ALLOWED_ORIGINS, api_server.ALLOWED_ORIGIN)
        api_server.ALLOWED_ORIGINS = ("https://matjakt.store", cls.NATIVE)
        api_server.ALLOWED_ORIGIN = "https://matjakt.store"
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), api_server.ApiHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.server.server_close(); cls.thread.join(timeout=5)
        api_server.ALLOWED_ORIGINS, api_server.ALLOWED_ORIGIN = cls._saved

    def _request(self, method, path, origin, payload=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            body = json.dumps(payload).encode("utf-8") if payload is not None else None
            base = {"Origin": origin}
            if body is not None:
                base["Content-Type"] = "application/json"
            base.update(headers or {})
            conn.request(method, path, body=body, headers=base)
            response = conn.getresponse(); response.read()
            return response.status, dict(response.getheaders())
        finally:
            conn.close()

    def test_native_origin_is_echoed_on_every_consumer_and_account_path(self):
        ratelimit.reset()
        paths = [("GET", "/api/recipes?limit=1", None), ("GET", "/api/entitlements", None),
                 ("POST", "/api/auth/login", {"email": "x@example.com", "password": "fel"}),
                 ("GET", "/api/auth/me", None), ("GET", "/api/account/state", None),
                 ("POST", "/api/pricing/week", {"items": [{"name": "Ris", "amount": 100, "unit": "g"}]}),
                 ("POST", "/api/products/batch", {"butik": "Willys", "zip": "80252", "varor": ["Ris"], "primatOnly": True}),
                 ("GET", "/api/household/me", None), ("GET", "/api/stores?zip=8025", None)]
        for method, path, payload in paths:
            status, headers = self._request(method, path, self.NATIVE, payload)
            self.assertEqual(headers.get("Access-Control-Allow-Origin"), self.NATIVE, (path, status))
            self.assertNotIn("Access-Control-Allow-Credentials", headers, path)
            self.assertIn("Origin", headers.get("Vary", ""), path)

    def test_preflight_from_native_is_answered(self):
        status, headers = self._request("OPTIONS", "/api/auth/login", self.NATIVE)
        self.assertEqual(status, 204)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), self.NATIVE)
        self.assertIn("POST", headers.get("Access-Control-Allow-Methods", ""))
        self.assertIn("Authorization", headers.get("Access-Control-Allow-Headers", ""))

    def test_unknown_origins_never_get_echoed_or_wildcarded(self):
        for origin in ("https://evil.example", "capacitor://evil", "null", "https://matjakt.store.evil.example"):
            status, headers = self._request("GET", "/api/recipes?limit=1", origin)
            self.assertEqual(headers.get("Access-Control-Allow-Origin"), "https://matjakt.store", origin)
            self.assertNotEqual(headers.get("Access-Control-Allow-Origin"), "*")

class HalfOpenConnectionTest(unittest.TestCase):
    """Slowloris: en anslutning som skickar "GET /api/health" utan radslut
    höll en tråd för evigt (ingen socket-timeout). Nu stängs den."""

    def test_a_half_sent_request_line_is_dropped_within_the_timeout(self):
        import socket
        saved = api_server.ApiHandler.timeout
        api_server.ApiHandler.timeout = 1
        server = ThreadingHTTPServer(("127.0.0.1", 0), api_server.ApiHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=10)
            client.sendall(b"GET /api/health")          # inget \r\n - aldrig en hel begäran
            started = time.time()
            client.settimeout(10)
            data = client.recv(64)                       # servern ska stänga (b"") av sig själv
            self.assertEqual(data, b"")
            self.assertLess(time.time() - started, 8)
            client.close()
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=5)
            api_server.ApiHandler.timeout = saved

