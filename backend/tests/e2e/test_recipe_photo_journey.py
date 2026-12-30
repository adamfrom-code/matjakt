"""Recipe bank, API, built browser images and visible fallbacks."""

import json
import re
import unittest
from pathlib import Path

from services.data_guard import test_mode_active

if test_mode_active():
    from tests.e2e.test_consumer_journey import HAVE_PLAYWRIGHT, _Server, _skip_reason

    if HAVE_PLAYWRIGHT:
        from playwright.sync_api import Error, expect, sync_playwright


class RecipePhotoDelivery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if reason := _skip_reason():
            raise unittest.SkipTest(reason)
        cls.server = _Server()
        cls.addClassCleanup(cls.server.close)
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        try:
            cls.browser = cls.playwright.chromium.launch(headless=True)
        except Error as error:
            raise unittest.SkipTest(f"Chromium kunde inte startas: {str(error)[:120]}") from error
        cls.addClassCleanup(cls.browser.close)

    def visit(self, suffix=""):
        context = self.browser.new_context(
            viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
            locale="sv-SE", service_workers="block")
        self.addCleanup(context.close)
        context.route(re.compile(r"^https?://(?!127\.0\.0\.1:)"), lambda route: route.abort())
        page = context.new_page()
        page.add_init_script('localStorage.setItem("matjakt-state", JSON.stringify({onboardingComplete: true, postnummer: ""}));')
        return page, f"{self.server.base}/app/{suffix}"

    def test_all_new_and_improved_images_are_in_api_and_decode(self):
        page, url = self.visit()
        page.goto(url)
        recipes = Path(__file__).resolve().parents[2] / "recipe_sources"
        expected = json.loads((recipes / "batch13_vardagsmiddagar.json").read_text())
        ids = [row["id"] for row in expected] + ["blodpudding-lingon", "korvgryta-curry", "torsk-aggsas"]
        self.assertEqual(len(ids), 15)
        for rid in ids:
            with self.subTest(recipe=rid):
                response = page.request.get(f"{self.server.base}/api/recipes/{rid}")
                self.assertTrue(response.ok)
                recipe = response.json()["recipe"]
                image = f"assets/recipes/{rid}-matjakt.jpg"
                self.assertEqual(recipe["image"], image)
                self.assertTrue(recipe["imageAlt"])
                self.assertEqual(recipe["imageStatus"], "ok")
                self.assertEqual(recipe["servings"], 4)
                self.assertTrue(recipe["ingredients"])
                self.assertGreaterEqual(len(recipe["instructions"]), 3)
                file_response = page.request.get(f"{url}{image}")
                self.assertTrue(file_response.ok)
                self.assertIn("image/jpeg", file_response.headers["content-type"])
                width = page.evaluate("""
                    async url => {
                      const image = new Image();
                      image.src = url;
                      await image.decode();
                      return image.naturalWidth;
                    }
                """, image)
                self.assertGreaterEqual(width, 800)

    def test_matjakt_illustrations_are_delivered_with_provenance(self):
        page, url = self.visit()
        page.goto(url)
        ids = ("flaskpannkaka", "kaldolmar", "korvsoppa", "bonsoppa-tomat",
               "dillkott", "morotsbiffar-tzatziki", "lax-i-ugn-fetaost",
               "torskrygg-ortstekt", "krispiga-kikartor-bowl", "stekt-flask-loksas",
               "bruna-bonor-flask", "flaskkotlett-artor", "kycklingklubbor-klyftpotatis",
               "fiskbullar-dillsas", "pitepalt", "kottbullar-potatismos",
               "makaroner-kottbullar", "raggmunk", "krogarens-makaroner", "laxpoke",
                    "wallenbergare", "tacos-kottfars", "kottfarslimpa-graddsas", "korvgratang")
        for rid in ids:
            with self.subTest(recipe=rid):
                response = page.request.get(f"{self.server.base}/api/recipes/{rid}")
                self.assertTrue(response.ok)
                recipe = response.json()["recipe"]
                path = f"assets/recipes/{rid}-matjakt.jpg"
                self.assertEqual(recipe["image"], path)
                self.assertEqual(recipe["imageStatus"], "ok")
                self.assertIn("AI-genererad illustration: Matjakt", recipe["imageAlt"])
                file_response = page.request.get(f"{url}{path}")
                self.assertTrue(file_response.ok)
                self.assertIn("image/jpeg", file_response.headers["content-type"])
                width = page.evaluate("""
                    async url => {
                      const image = new Image();
                      image.src = url;
                      await image.decode();
                      return image.naturalWidth;
                    }
                """, path)
                self.assertGreaterEqual(width, 640)

    def test_new_recipe_visible_in_card_detail_and_week(self):
        page, url = self.visit()
        page.goto(url)
        page.locator('.bottom-nav-item[data-view="recipes"]').click()
        page.locator("#recipeSearch").fill("mujaddara")
        card = page.locator('#recipeScroll [data-details="mojardara-med-linser"]')
        expect(card).to_be_visible()
        image = card.locator("img.recipe-photo")
        expect(image).to_be_visible()
        self.assertTrue(image.evaluate("async image => { await image.decode(); return image.naturalWidth > 0; }"))
        card.click()
        hero = page.locator("#recipePage figure img")
        expect(hero).to_be_visible()
        self.assertTrue(hero.evaluate("async image => { await image.decode(); return image.naturalWidth > 0; }"))
        expect(page.locator("#recipePage .ingrrad").filter(has_text="Gröna linser")).to_contain_text("110")
        page.locator("#recipePage [data-recipe-add]").click()
        expect(page.locator("#recipePage [data-recipe-add]")).to_contain_text("Tillagd i veckan")

    def test_existing_recipe_survives_corrupt_image_and_missing_image(self):
        recipe_without_image = "kebabgryta"
        for recipe_id, has_image in (("torsk-aggsas", True), (recipe_without_image, False)):
            with self.subTest(recipe=recipe_id):
                page, url = self.visit(f"?recept={recipe_id}")
                if has_image:
                    page.route("**/torsk-aggsas-matjakt.jpg", lambda route: route.fulfill(
                        status=200, content_type="image/jpeg", body="corrupt"))
                else:
                    # Emulera samma API-kontrakt som en källrad utan bild.
                    def without_image(route):
                        upstream = route.fetch()
                        data = upstream.json()
                        rows = data.get("recipes", [])
                        if "recipe" in data:
                            rows = [data["recipe"]]
                        for row in rows:
                            if row.get("id") == recipe_without_image:
                                row.update(image=None, imageAlt=None, imageStatus="needs_image")
                        route.fulfill(response=upstream, json=data)
                    # Bara katalogen och receptet i det här provet behöver
                    # manipuleras. Låt övriga detaljer passera utan fetch.
                    pattern = re.compile(
                        rf"/api/(?:v1/)?recipes(?:/{re.escape(recipe_without_image)})?(?:\?.*)?$")
                    page.route(pattern, without_image)
                    # Vänta på aktiva route-callbacks innan context.close.
                    # Annars kan ett korrekt prov falla i teardown.
                    self.addCleanup(page.unroute_all, behavior="wait")
                page.goto(url)
                recipe = page.request.get(f"{self.server.base}/api/recipes/{recipe_id}").json()["recipe"]
                expect(page.locator("#recipePage h1")).to_have_text(recipe["name"])
                fallback = page.locator("#recipePage figure .reservkort")
                expect(fallback).to_be_visible()
                expect(fallback).to_have_attribute("aria-label", f"Foto saknas – {recipe['name']}")
                expect(fallback).to_have_class(re.compile("reservkort--utan-namn"))
                expect(page.locator("#recipePage .steg").first).to_be_visible()
