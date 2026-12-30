# -*- coding: utf-8 -*-
"""M9: regressioner för svenska familjerecept; provlagning ingår inte."""
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]

# Förväntade matlagningsord för konkreta rättelser, och ord som skapade
# fel (råvara saknades i listan) i tidigare version.
STEG = {
    "biff-a-la-lindstrom": (("genomstekta",), ("senap",)),
    "broccolisoppa": (("fröna över",), ("bröd",)),
    "bruna-bonor-flask": (("färdigkokta",), ()),
    "chili-con-carne": (("under grytans sista koktid",), ("syrad grädde",)),
    "dillkott": (("klumpfri redning", "köttet och grönsakerna"), ("smör",)),
    "fiskbullar-dillsas": (("vätskan från förpackningen eller vatten", "smör"), ("i sin sås",)),
    "fiskgratang-dill": (("i en ugnsform",), ("smord ugnsform",)),
    "fisksoppa-saffran": (("servera soppan varm",), ("aioli", "bröd")),
    "flaskgryta-paprika": (("salt och peppar",), ()),
    "gulaschgryta": (("olja", "lyft upp köttet"), ("socker", "bröd")),
    "hamburgare-klyftpotatis": (("genomstekt även i mitten",), ()),
    "hemmagjord-pizza": (("jäs 30 minuter", "per pizza"), ()),
    "kaldolmar": (("köttfärsen är genomstekt",), ()),
    "kalpudding": (("färsen är helt genomstekt",), ()),
    "korv-med-mos": (("genomvarma",), ()),
    "korvsoppa": (("lite av buljongen",), ("bröd",)),
    "kottbullar-potatismos": (("sätt den att koka", "per omgång"), ()),
    "kottfarslasagne": (("sjuda några minuter", "salt och peppar"), ()),
    "kottfarssoppa": (("timjan och salt",), ("bröd", "peppar")),
    "kottsoppa": (("hackad persilja",), ("bröd",)),
    "kramig-kycklinggryta": (("hacka löken", "helt genomstekt"), ()),
    "kramig-kycklingpasta": (("helt genomstekt", "resten av parmesanen"), ("extra parmesan",)),
    "kyckling-currysas-ris": (("helt genomstekt",), ()),
    "kyckling-ris-mild": (("helt genomstekt",), ()),
    "kycklingcaesar": (("stek kycklingen i olja",), ()),
    "kycklinggratang-broccoli": (("helt genomstekt",), ()),
    "kycklinggryta-paprika": (("helt genomstekt",), ()),
    "kycklingsoppa-ris": (("helt genomstekt",), ()),
    "laxpudding": (("fräs den mjuk i smör", "resten av dillen"), ()),
    "makaronipudding": (("stek den lätt i lite av smöret",), ()),
    "panerad-torsk-potatismos": (("peppra", "genomstekt"), ()),
    "pannbiff-lok": (("helt genomstekta",), ()),
    "pannkakor": (("tiden varierar med pannans storlek",), ()),
    "pasta-carbonara": (("äggen", "kokvatten", "resten av parmesanen"), ("äggulorna",)),
    "sondagsstek": (("15 minuter", "kötttermometer", "mot slutet av stektiden"), ("gelé",)),
    "stekt-flask-loksas": (("en klick smör",), ()),
    "artsoppa-vegetarisk": (("välj grönsaksbuljong", "kontrollera förpackningen"), ()),
}
TID = {
    "hemmagjord-pizza": (40, 20),
    "sondagsstek": (20, 115),
    "pannkakor": (25, 30),
    "kottbullar-potatismos": (20, 35),
    "kottfarslasagne": (30, 45),
    "lasagne-klassisk": (25, 50),
    "potatisgratang-skinka": (15, 60),
    "kalops": (20, 135),
    "gulaschgryta": (20, 135),
}


class VardagsstegM9(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kallor = {r["id"]: r for p in (ROOT / "backend/recipe_sources").glob("*.json")
                      for r in json.loads(p.read_text(encoding="utf-8"))}
        cls.reserv = {r["id"]: r for r in json.loads(
            (ROOT / "frontend/app/data/recipes.json").read_text(encoding="utf-8"))}

    def test_matlagningsregressioner(self):
        for rid, (ska, ska_inte) in STEG.items():
            with self.subTest(recept=rid):
                steg = " ".join(self.kallor[rid]["instructions"]).casefold()
                for ord in ska:
                    self.assertIn(ord, steg)
                for ord in ska_inte:
                    self.assertNotIn(ord, steg)

    def test_tid_inkluderar_jasning_vila_och_stekomgangar(self):
        for rid, (prep, cook) in TID.items():
            with self.subTest(recept=rid):
                recipe = self.kallor[rid]
                self.assertEqual((recipe["prepTime"], recipe["cookTime"]), (prep, cook))
                self.assertEqual(self.reserv[rid]["totalTime"], prep + cook)

    def test_nattens_blotlaggning_ar_inte_inbakad_i_middagstiden(self):
        for rid in ("artsoppa-klassisk", "artsoppa-vegetarisk"):
            with self.subTest(recept=rid):
                self.assertIn("Blötläggning över natten tillkommer", self.kallor[rid]["description"])

    def test_samma_steg_och_text_i_reserven(self):
        self.assertEqual(self.kallor.keys(), self.reserv.keys())
        for rid, source in self.kallor.items():
            with self.subTest(recept=rid):
                self.assertEqual(source["instructions"], self.reserv[rid]["instructions"])
                self.assertEqual(source["description"], self.reserv[rid]["description"])


if __name__ == "__main__":
    unittest.main()
