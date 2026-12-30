# Bildstatus — vad källan säger att fotot visar

Genererad av `backend/scripts/bildstatus.py`. Redigera inte för hand — kör skriptet.

| status | antal | betyder |
|---|---|---|
| MISSING | 0 | ingen bild i källan |
| REJECTED | 41 | källan säger att fotot visar något annat, eller ett generiskt foto, eller delas av rätter med olika protein |
| EXACT-KANDIDAT | 100 | fotografens titel nämner rättens protein eller rättterm — bekräftas med ögat |
| GOOD_VARIANT-KANDIDAT | 52 | delas av recept med samma rättyp; högst ett kan vara EXACT |
| NEEDS_REVIEW | 49 | titeln avgör inte |

## Alt-texten är inget bevis

`imageAlt` är genererad ur receptnamnet (*"<namn> upplagd på tallrik"*). Samma foto bär därför olika alt-texter som påstår olika rätter. Den ska inte användas som evidens och bör i P09b ersättas med källans egen beskrivning eller *"Foto: <källa>"*.

## REJECTED, med bevis

| id | namn | skäl |
|---|---|---|
| `bonbowlmatvete` | Bönbowl med matvete och salsa | generiskt matfoto ("close up of variety of rice in bowls") - visar ingen bestämd rätt |
| `currykottfarsgryta` | Currykryddad köttfärsgryta | delas av 5 recept med olika huvudprotein (färs, kyckling) |
| `halloumibowl` | Halloumibowl med rostade grönsaker | generiskt matfoto ("close up of variety of rice in bowls") - visar ingen bestämd rätt |
| `kycklingmatvete` | Kryddig kycklingbowl med matvete | generiskt matfoto ("close up of variety of rice in bowls") - visar ingen bestämd rätt |
| `kycklinggryta` | Kycklinggryta med ris | delas av 5 recept med olika huvudprotein (färs, kyckling) |
| `laxsallad` | Laxsallad med matvete och dill | delas av 2 recept med olika huvudprotein (fisk, kyckling) |
| `rotfruktsgratang` | Rotfruktsgratäng med rökt falukorv | delas av 5 recept med olika huvudprotein (fisk, fläsk, korv) |
| `svartbonsbowl` | Svartbönsbowl med matvete | generiskt matfoto ("close up of variety of rice in bowls") - visar ingen bestämd rätt |
| `tacobonor` | Tacobowl med svarta bönor | generiskt matfoto ("close up of variety of rice in bowls") - visar ingen bestämd rätt |
| `vegofarsgryta` | Vegofärsgryta med ris | generiskt matfoto ("top view of cooking ingredients") - visar ingen bestämd rätt |
| `kvargbowl-kyckling` | Kycklingbowl med kvarg och matvete | generiskt matfoto ("close up of variety of rice in bowls") - visar ingen bestämd rätt |
| `aggrora-bacon-bonor` | Äggröra med bacon och vita bönor | fotot visar ägg ("egg omelet on blue and white ceramic plate"), rätten är fläsk |
| `korvgryta-potatis` | Korvgryta med potatis och paprika | generiskt matfoto ("top view of cooking ingredients") - visar ingen bestämd rätt |
| `potatisgratang-skinka` | Potatisgratäng med skinka | delas av 5 recept med olika huvudprotein (fisk, fläsk, korv) |
| `fiskgratang-dill` | Fiskgratäng med dill och räkor | delas av 5 recept med olika huvudprotein (fisk, fläsk, korv) |
| `kycklinggryta-paprika` | Kycklinggryta med paprika och crème fraiche | delas av 5 recept med olika huvudprotein (färs, kyckling) |
| `gulaschgryta` | Gulaschgryta med potatis | generiskt matfoto ("top view of cooking ingredients") - visar ingen bestämd rätt |
| `kottfarssoppa` | Köttfärssoppa med rotfrukter | delas av 2 recept med olika huvudprotein (fisk, färs) |
| `fisksoppa-saffran` | Fisksoppa med lax och räkor | delas av 2 recept med olika huvudprotein (fisk, färs) |
| `kyckling-shawarma-bowl` | Kycklingbowl med ris och vitlökssås | generiskt matfoto ("close up of variety of rice in bowls") - visar ingen bestämd rätt |
| `kyckling-caesarsallad` | Caesarsallad med kyckling och krutonger | fotot visar ägg ("classic caesar salad with egg and parmesan"), rätten är kyckling |
| `kycklinggryta-honung-senap` | Kycklinggryta med honung och senap | delas av 5 recept med olika huvudprotein (färs, kyckling) |
| `svarta-bonor-tacos` | Tacos med svarta bönor och majssalsa | generiskt matfoto ("close up of tacos with assorted fillings and sauce") - visar ingen bestämd rätt |
| `biffbowl-teriyaki` | Teriyakibowl med strimlad biff | generiskt matfoto ("close up of variety of rice in bowls") - visar ingen bestämd rätt |
| `kottfarsgryta-bulk` | Köttfärsgryta med ris och svarta bönor | generiskt matfoto ("top view of cooking ingredients") - visar ingen bestämd rätt |
| `kassler-potatisgratang` | Kassler med potatisgratäng | fotot visar nöt ("steak and potato puree on a plate"), rätten är fläsk |
| `bonburgare` | Bönburgare med klyftpotatis | fotot visar fläsk ("hamburger on tray"), rätten är vego |
| `korvgryta-krossade-tomater` | Korvgryta med paprika och pasta | generiskt matfoto ("top view of cooking ingredients") - visar ingen bestämd rätt |
| `tacogratang` | Tacogratäng med tortillachips | delas av 4 recept med olika huvudprotein (fläsk, färs, kyckling) |
| `pastasallad-kyckling-lunch` | Pastasallad med kyckling och pesto | delas av 2 recept med olika huvudprotein (fisk, kyckling) |
| `biffgryta-rotter` | Mustig köttgryta med rotfrukter och timjan | generiskt matfoto ("top view of cooking ingredients") - visar ingen bestämd rätt |
| `bulk-kyckling-jattebowl` | Bulkbowl med kyckling, ris och jordnötssås | fotot visar vego ("grains and beans on bowls"), rätten är kyckling |
| `torskgratang-vasterbotten` | Torskgratäng med ostsås och purjolök | delas av 5 recept med olika huvudprotein (fisk, fläsk, korv) |
| `sotpotatis-bulk-bowl` | Bulkbowl med färsbiffar och sötpotatis | fotot visar vego ("grains and beans on bowls"), rätten är nöt |
| `kebabgryta` | Kebabgryta med ris | generiskt matfoto ("top view of cooking ingredients") - visar ingen bestämd rätt |
| `kramig-kycklinggryta` | Krämig kycklinggryta med grönsaker | delas av 5 recept med olika huvudprotein (färs, kyckling) |
| `kycklinggratang-broccoli` | Kycklinggratäng med broccoli | delas av 4 recept med olika huvudprotein (fläsk, färs, kyckling) |
| `flaskgryta-paprika` | Fläskgryta med paprika | generiskt matfoto ("top view of cooking ingredients") - visar ingen bestämd rätt |
| `kottfarsgratang-mos` | Köttfärsgratäng med potatismos | delas av 4 recept med olika huvudprotein (fläsk, färs, kyckling) |
| `broccoligratang-skinka` | Broccoligratäng med skinka | delas av 5 recept med olika huvudprotein (fisk, fläsk, korv) |
| `kassler-ananas-gratang` | Kasslergratäng med ananas och ris | delas av 4 recept med olika huvudprotein (fläsk, färs, kyckling) |

## MISSING



## Nästa steg (P09b, inte det här paketet)

1. `image_status` sätts ur `docs/bildstatus.json` vid import; REJECTED visar reservkortet. Hellre MISSING än fel bild.
2. EXACT-KANDIDAT och GOOD_VARIANT-KANDIDAT bekräftas med ögat och blir EXACT / GOOD_VARIANT / REJECTED.
3. Alt-texten byts mot källans beskrivning.
