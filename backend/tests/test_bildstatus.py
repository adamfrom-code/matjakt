# -*- coding: utf-8 -*-
"""P09a: bildstatus är genererad ur källorna och varje dom bär sitt bevis."""
import hashlib
import importlib.util
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.data_guard import isolated_test_data_dir  # noqa: E402
isolated_test_data_dir()

ROOT = Path(__file__).resolve().parents[2]
SKRIPT = ROOT / "backend" / "scripts" / "bildstatus.py"


def _ladda():
    spec = importlib.util.spec_from_file_location("bildstatus", SKRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class Bildstatus(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = _ladda()
        cls.rader = json.loads((ROOT / "docs" / "bildstatus.json").read_text(encoding="utf-8"))
        cls.kall_ids = {r["id"] for r in cls.m._källor()}

    def test_genererad_ur_dagens_kallor(self):
        """--check är offline: Wikimedia läses ur den committade cachen."""
        self.assertEqual(self.m.main(["--check"]), 0,
                         "docs/bildstatus.* stämmer inte med källorna - kör backend/scripts/bildstatus.py")

    def test_varje_recept_exakt_en_gang(self):
        ids = [r["id"] for r in self.rader]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), self.kall_ids)

    def test_statusarna_ar_ur_det_stangda_forradet(self):
        for r in self.rader:
            self.assertIn(r["status"], self.m.STATUSAR, r["id"])

    def test_missing_ar_exakt_recepten_utan_bild(self):
        utan = {r["id"] for r in self.m._källor() if not r.get("image")}
        self.assertEqual({r["id"] for r in self.rader if r["status"] == "MISSING"}, utan)

    def test_rejected_och_exact_bar_bevis(self):
        for r in self.rader:
            if r["status"] in ("REJECTED", "EXACT-KANDIDAT"):
                b = r["bevis"]
                self.assertTrue(b.get("fotografens_titel") or b.get("fil") or b.get("lokal_fil")
                                or "olika huvudprotein" in r["skal"],
                                f"{r['id']}: {r['status']} utan bevis")

    def test_ett_delat_foto_ar_aldrig_exact(self):
        for r in self.rader:
            if r["delas_med"]:
                self.assertNotEqual(r["status"], "EXACT-KANDIDAT", f"{r['id']} delar foto och kan inte vara EXACT")

    def test_de_kanda_fallen(self):
        d = {r["id"]: r for r in self.rader}
        # Verkliga kvarvarande felbilder; de åtgärdade rätterna nedan får
        # inte låsa fast sin gamla felklassificering för all framtid.
        self.assertEqual(d["tacobonor"]["status"], "REJECTED")
        self.assertNotEqual(d["biffmatvetesallad"]["status"], "EXACT-KANDIDAT")

    def test_klassificerar_fel_motiv_och_saknad_bild(self):
        rader = self.m.klassificera([
            {"id": "test-kottbullar", "name": "Köttbullar med potatismos",
             "image": "assets/recipes/test-fel.jpg", "imageSource": "Pexels",
             "imageSourceUrl": "https://www.pexels.com/photo/fried-meat-cutlet-served-with-boiled-potatoes-and-salad-123/"},
            {"id": "test-utan-bild", "name": "Palt", "image": None},
        ], {})
        self.assertEqual([r["status"] for r in rader], ["REJECTED", "MISSING"])

    def test_matjakts_illustrationer_ar_unika_och_markerade(self):
        # Bildbatchens filer ska finnas kvar, visas och bära motivbeskrivning.
        expected = {"flaskpannkaka", "kaldolmar", "korvsoppa", "bonsoppa-tomat",
                    "dillkott", "morotsbiffar-tzatziki", "lax-i-ugn-fetaost",
                    "torskrygg-ortstekt", "krispiga-kikartor-bowl", "stekt-flask-loksas",
                    "bruna-bonor-flask", "flaskkotlett-artor", "kycklingklubbor-klyftpotatis",
                    "fiskbullar-dillsas", "pitepalt", "kottbullar-potatismos",
                    "makaroner-kottbullar", "raggmunk", "krogarens-makaroner", "laxpoke",
                    "wallenbergare", "tacos-kottfars", "kottfarslimpa-graddsas", "korvgratang"}
        d = {r["id"]: r for r in self.rader}
        seen_hashes = set()
        for rid in sorted(expected):
            row = d[rid]
            self.assertEqual(row["status"], "EXACT-KANDIDAT", rid)
            self.assertFalse(row["delas_med"], rid)
            self.assertEqual(row["bevis"]["lokal_fil"], f"assets/recipes/{rid}-matjakt.jpg", rid)
            path = ROOT / "frontend" / "app" / row["bevis"]["lokal_fil"]
            data = path.read_bytes()
            self.assertTrue(data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"), rid)
            digest = hashlib.sha256(data).hexdigest()
            self.assertNotIn(digest, seen_hashes, rid)
            seen_hashes.add(digest)
            alt = self.m.alt_text(row)
            self.assertIn("AI-genererad illustration: Matjakt", alt, rid)
            self.assertNotIn("(foto:", alt, rid)
            self.assertTrue(row["bevis"]["beskrivning"], rid)

    def test_alt_texten_anvands_inte_som_bevis(self):
        src = SKRIPT.read_text(encoding="utf-8")
        self.assertNotIn('r.get("imageAlt")', src.split("def klassificera")[1])

    def test_beskrivningen_ar_text_utan_klartextlankar(self):
        """Commons skickar HTML, ibland escapad. Cachen ska bära text: inga
        taggar, inga entiteter, och ingen http-adress - klartextvakten
        fäller annars hela repot för en fotografs hemsida."""
        m = self.m
        self.assertEqual(m.ren_text('&lt;a href="http://x.example/" rel="nofollow"&gt;Namn&lt;/a&gt; <b>fet</b>'), "Namn fet")
        self.assertEqual(m.ren_text("se  http://x.example/ &amp; mer"), "se https://x.example/ & mer")
        self.assertEqual(m.ren_text(None), "")
        cache = json.loads((ROOT / "docs" / "bildstatus-wikimedia.json").read_text(encoding="utf-8"))
        for titel, meta in cache["meta"].items():
            b = meta.get("beskrivning") or ""
            self.assertNotIn("http://", b, titel)
            self.assertNotRegex(b, r"<[^>]+>|&lt;|&amp;", titel)


if __name__ == "__main__":
    unittest.main()

