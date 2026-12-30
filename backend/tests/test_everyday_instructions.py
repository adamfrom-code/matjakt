"""M7: regressioner för sju befintliga, vanliga vardagsrecept."""
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "backend/recipe_sources/batch00_migrerade.json"
CLIENT = ROOT / "frontend/app/data/recipes.json"
CANONICAL = ROOT / "backend/services/ingredients/kanoniska.json"
TARGETS = {
    "kottfarssas", "korvstroganoff", "pastagratang", "korvgratang",
    "vegofarsgryta", "tofuwok", "fiskpasta",
}


class EverydayInstructionsTest(unittest.TestCase):
    def setUp(self):
        self.source = {r["id"]: r for r in json.loads(SOURCE.read_text(encoding="utf-8"))}
        self.client = {r["id"]: r for r in json.loads(CLIENT.read_text(encoding="utf-8"))}

    def steps(self, recipe_id):
        return " ".join(self.source[recipe_id]["instructions"]).lower()

    def test_purchased_onions_and_garlic_are_used_in_the_method(self):
        text = self.steps("kottfarssas")
        self.assertIn("löken", text)
        self.assertIn("vitlöken", text)
        self.assertIn("vitlöken", self.steps("tofuwok"))

    def test_stated_pantry_items_are_used_without_unlisted_butter(self):
        for recipe_id in ("korvstroganoff", "pastagratang"):
            with self.subTest(recipe=recipe_id):
                ingredients = [i["name"].lower() for i in self.source[recipe_id]["ingredients"]]
                self.assertNotIn("smör", ingredients)
                self.assertNotIn("smör", self.steps(recipe_id))
        self.assertIn("kryddor", self.steps("korvgratang"))
        self.assertIn("olja", self.steps("korvgratang"))
        self.assertIn("kryddor", self.steps("vegofarsgryta"))

    def test_sesame_is_declared_when_recipe_contains_sesame_seeds(self):
        recipe = self.source["tofuwok"]
        self.assertTrue(any(i["name"] == "Sesamfrön" for i in recipe["ingredients"]))
        self.assertIn("sesam", recipe["allergens"])
        self.assertIn("sesamfröna", self.steps("tofuwok"))

    def test_timing_and_thawing_are_explicit(self):
        sauce = self.source["kottfarssas"]
        self.assertEqual(sauce["prepTime"] + sauce["cookTime"], 30)
        self.assertIn("upptiningstid", self.source["fiskpasta"]["description"])
        self.assertIn("före tillagningen", self.steps("fiskpasta"))

    def test_offline_bank_keeps_same_instructions_and_known_ingredients(self):
        canonical = {i["id"] for i in json.loads(CANONICAL.read_text(encoding="utf-8"))}
        for recipe_id in TARGETS:
            with self.subTest(recipe=recipe_id):
                source, client = self.source[recipe_id], self.client[recipe_id]
                for field in ("description", "instructions", "prepTime", "cookTime", "nutrition"):
                    self.assertEqual(source[field], client[field])
                # Importören sorterar allergener; samma multiset ska bestå.
                self.assertCountEqual(source["allergens"], client["allergens"])
                self.assertEqual(client["totalTime"], source["prepTime"] + source["cookTime"])
                self.assertTrue(all(i["canonicalId"] in canonical for i in client["ingredients"]))
                self.assertEqual(len(client["ingredients"]), len(source["ingredients"]))
                self.assertEqual(
                    [(i["name"], i.get("amount"), i.get("unit")) for i in source["ingredients"]],
                    [(i["name"], i.get("amount"), i.get("unit")) for i in client["ingredients"]],
                )


if __name__ == "__main__":
    unittest.main()
