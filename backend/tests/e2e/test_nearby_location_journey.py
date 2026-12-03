"""Location permissions and the actual nearby-store endpoint in the built app."""

import re
import unittest

from services.data_guard import test_mode_active

if test_mode_active():
    import api_server
    from services.grocery import api as grocery_api
    from tests.e2e.test_consumer_journey import HAVE_PLAYWRIGHT, _Server, _skip_reason

    if HAVE_PLAYWRIGHT:
        from playwright.sync_api import Error, expect, sync_playwright


CITIES = {
    "Stockholm": ("11120", 59.332, 18.066),
    "Umeå": ("90326", 63.826, 20.263),
    "Gävle": ("80320", 60.674, 17.141),
    "Sandviken": ("81130", 60.620, 16.775),
}
STORE_ROUTE = re.compile(r"/api/stores\?")


class NearbyLocation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if reason := _skip_reason():
            raise unittest.SkipTest(reason)
        cls.server = _Server()
        cls.addClassCleanup(cls.server.close)
        store = grocery_api.open_store()
        try:
            for index, (city, (zip_code, lat, lon)) in enumerate(CITIES.items()):
                for distance, delta in (("nära", 0.0001), ("längre bort", 0.006)):
                    store.upsert_store(chain="Willys", external_store_id=f"t11-{index}-{distance[0]}",
                                       name=f"Willys {city} {distance}", city=city, postal_code=zip_code,
                                       latitude=lat + delta, longitude=lon, pricing_scope="NATIONAL")
                api_server.KV_CACHE.set("geocode", zip_code, {"ort": city, "lat": lat, "lon": lon})
        finally:
            store.close()
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        try:
            cls.browser = cls.playwright.chromium.launch(headless=True)
        except Error as error:
            raise unittest.SkipTest(f"Chromium kunde inte startas: {str(error)[:120]}") from error
        cls.addClassCleanup(cls.browser.close)

    def visit(self, *, mobile=False, city=None, unavailable=False):
        permissions = ["geolocation"] if city else []
        viewport = {"width": 390, "height": 844} if mobile else {"width": 1280, "height": 900}
        context = self.browser.new_context(
            viewport=viewport, is_mobile=mobile, has_touch=mobile, permissions=permissions,
            locale="sv-SE", service_workers="block")
        self.addCleanup(context.close)
        context.route(re.compile(r"^https?://(?!127\.0\.0\.1:)"), lambda route: route.abort())
        if city:
            self.move(context, city)
        page = context.new_page()
        page.add_init_script("""
            localStorage.setItem("matjakt-state", JSON.stringify({ onboardingComplete: true, postnummer: "" }));
        """)
        if unavailable:
            page.add_init_script('Object.defineProperty(navigator, "geolocation", { value: undefined });')
        if not city and not unavailable:
            page.add_init_script("""
                window.denyCalls = 0;
                navigator.geolocation.getCurrentPosition = (_success, error) => {
                    window.denyCalls += 1;
                    queueMicrotask(() => error({ code: 1 }));
                };
            """)
        return context, page

    @staticmethod
    def move(context, city):
        _, lat, lon = CITIES[city]
        context.set_geolocation({"latitude": lat, "longitude": lon, "accuracy": 30})

    def assert_city(self, page, response, city):
        self.assertTrue(response.ok, response.url)
        stores = response.json()["butiker"]
        self.assertEqual(stores[0]["namn"], f"Willys {city} nära")
        self.assertLess(stores[0]["avstandKm"], stores[-1]["avstandKm"])
        expect(page.locator("#locationHint")).to_contain_text(f"Närmast: Willys {city} nära")
        expect(page.locator("#locateBtn, #obLocate")).to_have_count(0)

    def test_auto_location_in_four_cities(self):
        for city in CITIES:
            for mobile in (False, True):
                with self.subTest(city=city, mobile=mobile):
                    context, page = self.visit(mobile=mobile, city=city)
                    with page.expect_response(STORE_ROUTE) as response:
                        page.goto(f"{self.server.base}/app/")
                    self.assert_city(page, response.value, city)
                    context.close()

    def test_resume_uses_new_coordinates(self):
        context, page = self.visit(mobile=True, city="Stockholm")
        with page.expect_response(STORE_ROUTE):
            page.goto(f"{self.server.base}/app/")
        self.move(context, "Umeå")
        with page.expect_response(STORE_ROUTE) as response:
            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.assert_city(page, response.value, "Umeå")

    def test_denied_unsupported_and_manual_postcode(self):
        for unavailable in (False, True):
            with self.subTest(unavailable=unavailable):
                context, page = self.visit(mobile=True, unavailable=unavailable)
                page.goto(f"{self.server.base}/app/")
                if not unavailable:
                    self.assertEqual(page.evaluate("window.denyCalls"), 1)
                page.locator('.bottom-nav-item[data-view="basket"]').click()
                page.locator("#basketPostcodePrompt").click()
                expect(page.locator("#locationHint")).to_contain_text("Ange ditt postnummer")
                with page.expect_response(re.compile(r"/api/stores\?zip=81130")) as response:
                    page.locator("#postcodeInput").fill("81130")
                self.assert_city(page, response.value, "Sandviken")
                context.grant_permissions(["geolocation"])
                self.move(context, "Stockholm")
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                expect(page.locator("#locationHint")).to_contain_text("Willys Sandviken nära")
                if not unavailable:
                    self.assertEqual(page.evaluate("window.denyCalls"), 1)
                context.close()
