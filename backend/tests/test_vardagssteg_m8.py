# -*- coding: utf-8 -*-
"""M8: matlagningen får använda de råvaror som faktiskt finns i receptet."""
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
# Innehåller målreceptens tidigare fel som positiva/negativa matlagningsord.
# Testet ersätter inte provlagning eller en kontroll av allergenmetadata.
REGLER = {
    'biffmedlok': (('grädden',), ('mjölk',)),
    'biffwok': (('vitlök', 'ingefära'), ()),
    'butterchicken': (('vitlök', 'ingefära'), ()),
    'bonbowlmatvete': (('spiskummin', 'olja'), ('koriander',)),
    'currykottfarsgryta': (('löken',), ()),
    'fetagryta': (('vitlök',), ('hackad lök', 'bröd', ' ris')),
    'flasktomatpasta': (('vitlök',), ('riven basilika',)),
    'flaskkarre': (('fläskfilé', 'timjan'), ('karré',)),
    'halloumibowl': (('kryddor',), ('citron',)),
    'halloumicurry': (('vatten',), ('grädde',)),
    'halloumipasta': (('vitlök', 'peppar'), ()),
    'biffgraddtimjan': (('smör',), ('olja',)),
    'kalvschnitzel': (('mjöl', 'ägg', 'ströbröd'), ()),
    'kalvschnitzelmatvete': (('mjöl', 'ägg', 'ströbröd'), ('olivolja',)),
    'kikartssallad': (('spiskummin', 'peppar'), ()),
    'kycklingmatvete': (('spiskummin', 'olja'), ()),
    'tomatsoppa': (('buljongen',), ('olivolja', 'socker', 'bröd')),
    'rotfruktsgratang': (('muskot', 'vatten'), ('grädde', 'mjölk')),
    'rakcurry': (('riset',), ('lime',)),
    'raksallad': (('peppar',), ('majonnäs',)),
    'sparrispastacitron': (('parmesan', 'olja'), ()),
    'svartbonsbowl': (('spiskummin', 'olja'), ('lime', 'koriander')),
    'tandoorikyckling': (('vitlök', 'olja', 'reservera'), ()),
    'teriyakitofu': (('honung', 'ingefära'), ()),
    'torskitomatsas': (('basilika', 'peppar'), ('persilja',)),
    'fetapasta': (('chiliflakes', 'basilika'), ()),
    'zucchinipastafeta': (('vitlök', 'peppar'), ()),
    'tacos-kottfars': (('osten', 'crème fraiche'), ()),
    'aggrora-bacon-bonor': (('servera bönorna',), ()),
    'kyckling-tikka': (('resten av yoghurten',), ()),
    'kycklingklubbor-bbq': (('ren skål',), ()),
    'kottfarsgratang-mos': (('salt', 'peppar'), ()),
    'broccoligratang-skinka': (('salt', 'peppar'), ('smord form',)),
    'kottfarslimpa-graddsas': (('kastrull',), ('på spisen',)),
    'laxpoke': (('genomstekt',), ('tärna den rå',)),
}

class VardagsstegM8(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kallor = {r['id']: r for p in (ROOT / 'backend/recipe_sources').glob('*.json')
                      for r in json.loads(p.read_text(encoding='utf-8'))}
        cls.reserv = {r['id']: r for r in json.loads((ROOT / 'frontend/app/data/recipes.json').read_text(encoding='utf-8'))}

    def test_matlagningsregressioner(self):
        for rid, (ska, ska_inte) in REGLER.items():
            with self.subTest(recept=rid):
                steg = ' '.join(self.kallor[rid]['instructions']).casefold()
                for ord in ska:
                    self.assertIn(ord, steg)
                for ord in ska_inte:
                    self.assertNotIn(ord, steg)

    def test_samma_steg_i_reservbanken_for_varje_recept(self):
        self.assertEqual(self.kallor.keys(), self.reserv.keys())
        for rid, r in self.kallor.items():
            with self.subTest(recept=rid):
                self.assertEqual(r['instructions'], self.reserv[rid]['instructions'])

if __name__ == '__main__':
    unittest.main()
