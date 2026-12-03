# Matjakt · samlad utvecklingsleverans 3 december 2026

[Den samlade PR:n #269](https://github.com/adamfrom-code/matjakt/pull/269) innehåller platsflödet, prisimporten och prisvyerna, 15 nya receptbilder och H4. Utgångspunkten var [lanseringsprovet från 2 december](https://github.com/adamfrom-code/matjakt/tree/integration/lanseringsprov-20261202). `main` låg vid kontrollen på [`defa4a9`](https://github.com/adamfrom-code/matjakt/commit/defa4a9f39409561ecb70d82ebf1f21cc1a33a3f). Alla nya PR:er är utkast. Arbetet och testdata ligger i utvecklingsmiljö.

| Del | Granskning |
|---|---|
| Plats via webbläsare, återgång till appen, postnummer och racevillkor | [Ursprunglig #261](https://github.com/adamfrom-code/matjakt/pull/261) · [Platsregressioner #263](https://github.com/adamfrom-code/matjakt/pull/263) · [Inbyggd platsbehörighet #268](https://github.com/adamfrom-code/matjakt/pull/268) |
| Prisimport, prisspårning och rätt prisnivå i listan | [Kampanjvillkor #264](https://github.com/adamfrom-code/matjakt/pull/264) · [Prisrader per butik #265](https://github.com/adamfrom-code/matjakt/pull/265) · [Register utan Primat #267](https://github.com/adamfrom-code/matjakt/pull/267) |
| Recept och bilder | [Vardagsrecept #266](https://github.com/adamfrom-code/matjakt/pull/266) |
| Frivillig delning | [H4-originalet](https://github.com/adamfrom-code/matjakt/commit/40744fec66eabf0e2e76b28f85ac65156fc7d6ef) · [iOS-delning #262](https://github.com/adamfrom-code/matjakt/pull/262) |

## Butiker nära användaren

Appen begär plats vid första start och läser den igen när beviljad åtkomst finns och appen åter blir aktiv. Webben använder webbläsarens platsbehörighet. iOS och Android använder Capacitors platsplugin. Butikerna hämtas ur samma register och sorteras efter avstånd. Ett manuellt postnummer gäller under resten av sessionen. En tidigare förfrågan kan varken ersätta senare butikssvar eller koppla dess priser till fel ställe. [Platsplugin](https://capacitorjs.com/docs/apis/geolocation)

De byggda webbvyerna provades med koordinater för Stockholm, Umeå, Gävle och Sandviken vid mobil- och datorbredd. Provet omfattade nekad åtkomst, saknat platsstöd, postnummer, återgång och en ny plats. iPhone 17 Pro-simulatorn med iOS 26.3 visade en iOS-dialog vid första start. Åtkomst beviljades i provet och den byggda appen gjorde platsuppslaget mot utvecklingsservern. Efter byte av simulatorns position från Gävle till Umeå i bakgrunden gjordes ett nytt uppslag när samma appprocess åter blev aktiv. Fysiska mobiler och Androids systemdialog återstår.

## Källor och verifierad täckning

Stickprov från kedjornas publika butikssvar den 3 december kl. 16.11. Butikssiffrorna visar geografisk registertäckning. Prisprovet omfattade fem rader med giltigt pris och förpackningsuppgift per källa.

| Kedja | Butiker i källa / med koordinater | Omfattning som prisprovet styrkte |
|---|---:|---|
| Willys | 261 / 260 | Referenssortiment från webbkällan. Prov med Willys Gävle Gestrike, ID 2132. Källans prissvar skilde inte på de provade butiksparametrarna. |
| Hemköp | 206 / 206 | Referenssortiment från webbkällan. Prov med Hemköp Uppsala Svava C, ID 4256. Källans prissvar skilde inte på de provade butiksparametrarna. |
| City Gross | 38 / 38 | Butikskopplat onlineprov för City Gross Gävle, ID 3209. Verifiering för övriga butiker och fysiska hyllpriser återstår. |
| ICA, Coop, Lidl | Befintligt register kan återanvändas | Nya prisrader kräver Primat eller ett godkänt butiksbundet flöde. Schemaläggaren hoppar över kedjorna om Primat-nyckeln saknas. Ingen fullständig öppen direktkälla kunde verifieras. |

Registerposter i källsvaren för de testade ortnamnen. Stockholm med förorter hade 22 Willys, 21 Hemköp och 1 City Gross. Umeå hade 4 Willys. Gävle hade 2 Willys och 1 City Gross. Sandviken hade 1 Willys. Där butiker ligger nära en ort kan positionssökningen även hitta poster med ett annat ortnamn. Stadssiffrorna gäller de granskade källorna. [Willys butiker](https://www.willys.se/butiker) · [Hemköps prissättning](https://www.hemkop.se/artikel/prissattning) · [City Gross butiker](https://www.citygross.se/butiker)

Hemköp anger att webb- och butikspriser kan skilja sig åt. Lidl har publika reklamblad med annonserad giltighet. En butiksexakt nattlig leverans för de tre återstående kedjorna behöver en avtalad källa. Befintlig Primat-integration har stöd för de kedjorna, och befintligt partnerflöde kan ta emot godkända butiksfiler. Prisstyrka och villkor behöver verifieras för den butik och variant som visas. [Primat](https://primat.nu/data) · [Lidls reklamblad](https://www.lidl.se/c/reklamblad/s10018018) · [Matpriskollen för företag](https://b2b.matpriskollen.se/kontakt)

## Prisimport och köpunderlag

Importen publicerar priser för verifierat butikssvar eller dokumenterad referensnivå. Varje rad bär produkt och storlek, källa, butik när den är verifierad och tidpunkt. Öppna kampanjer kräver verifierad giltighet. Medlems- och flerköpspriser hålls utanför vanliga köpkalkylen. När en viktvaras ordinarie prisenhet är okänd lämnas den utanför det säkra underlaget. Jämförpris beräknas i kr/kg eller kr/l när pris och enhet går att belägga.

Samma recept och mängder skickas till den gemensamma prisberäkningen. Saknade priser redovisas per korg. En ofullständig korg kan varken vinna jämförelsen eller skapa ett sparbelopp. Äldre rader visas med uppdateringstid och status. Senast lyckade import med butik och antal priser finns bredvid senaste körningens felstatus. Tomma svar, trasiga källor och fel butik får inte slå ut publicerade priser.

I isolerad miljö kördes ordinarie schemaläggare med tiden 05.30 `Europe/Stockholm` och sparade källsvar för Willys, Hemköp och City Gross. Körningen gav 990 produktposter, 1 600 aktuella lagringsrader, 1 600 referensrader och 1 600 historikrader. Omkörning skapade inga dubbletter. Efter simulerat källavbrott och tomt svar var de publicerade tabellerna identiska. 500 ml mjölk gav lokalt verifierat City Gross-underlag för butik 3209 och referensunderlag för Willys och Hemköp. Med en saknad vara i korgen uteblev vinnare och sparbelopp. Sparade källsvar användes som testdata.

Chromium och den byggda iOS-appens WebView skickade samma testkorg till samma lokala `/api/pricing/week` efter importen. Provskriptet verifierade samma butiks-ID, prisnivå, pris och uppdateringstid i de två svaren.

## Recept och bilder

**12 nya, 3 förbättrade och 15 kontrollerade JPEG-bilder.** Receptbanken innehåller nu 242 recept. De nya rätterna omfattar bland annat kolja i potatispanna, rödbets- och linsbiffar, bibimbap, citronorzo med lax och mujaddara. Torsk med äggsås, blodpudding med bacon och korvgryta med curry fick uppdaterade mängder, steg och bilder. Näring presenteras per portion som beräknade värden. [Receptbankens näringsunderlag](M6-NARING.md) · [Livsmedelsverkets API](https://dataportal.livsmedelsverket.se/livsmedel/swagger/index.html)

Recepten använder samma modell för veckoplanering och inköpslista. Byggt webbläsarprov kontrollerar alla 15 API-adresser, JPEG-svar, avkodning, synlig bild i kort och detalj, portionsändring och tillägg i veckan. Vid en saknad eller trasig bild visas reservkort och rätt recept går att öppna. Reservbanken genereras från samma receptimport. [Bildkrediter](../frontend/app/assets/recipes/CREDITS.md)

| Kolja i potatispanna | Rödbets- och linsbiffar | Torsk med äggsås |
|---|---|---|
| ![Kolja i potatispanna](../frontend/app/assets/recipes/fiskpanna-med-koljapotatis-matjakt.jpg) | ![Linsbiffar och klyftpotatis](../frontend/app/assets/recipes/lins-och-rodbetsbiffar-matjakt.jpg) | ![Torsk med äggsås](../frontend/app/assets/recipes/torsk-aggsas-matjakt.jpg) |

## Sparbild

`Dela din månad` skapar en personlig PNG på 1 080 × 1 080 px med `matjakt.store`. Belopp kräver verifierat jämförelseunderlag. Inbyggd fildelning utlöses när användaren väljer att dela bilden. Webbläsaren kan spara PNG-filen även utan stöd för fildelning.

Webbproven omfattar PNG-format och dimensioner, avbruten delning och uppskattade besparingar. iPhone 17 Pro-simulatorn öppnade iOS delningsmeny med en PNG som inspekterades på disk. Ett lokalt provvärde på 742 kr användes. Fysisk iPhone, fysisk Android, Instagram och Messenger återstår.

## Testresultat

| Kontroll | Resultat i utvecklingsmiljön |
|---|---|
| Node | 901 godkända, 1 överhoppat |
| Python med byggd frontend och Playwright | 2 811 godkända, 4 överhoppade |
| Bygg och statiska kontroller | Webbbygge och iOS-simulatorbygge gick igenom. Ruff, syntax, cache-stämpel och hemlighetsskanning gick igenom. ESLint gav 15 varningar och 0 fel. |
| Nya webbläsarprov | Fyra orter vid två skärmbredder, nekad eller saknad platsåtkomst, nytt läge efter återgång, 15 bildadresser, två bildreservfall och tre H4-prov. |
| Nattimport i isolerad databas | Tre källor, kontrollerad omkörning, avbrott och tomt svar. |
| Simulator | iPhone 17 Pro, iOS 26.3. Platsdialog, nytt uppslag efter återgång, gemensamt pris-API och systemdelningsmeny med PNG. |

De fyra överhoppen i Pythonsviten gäller en admin-token, verktyget `age`, en invariant som kräver en separat Willys-produktdatabas och ett hushållstest som täcks av en annan testklass. Plats-, bild- och sparbildsproven ingår i det befintliga GitHub-jobbet för webbläsarresor. [Status för GitHub-kontrollerna på #269](https://github.com/adamfrom-code/matjakt/pull/269/checks)

## Drift efter ägarens uttryckliga godkännande

Vid kontrollen svarade den [publicerade webben](https://matjakt.store/app/) med HTTP 200 och [produktions-API:t](https://matjakt.onrender.com/api/health) med HTTP 503. Render visade att `matjakt` är pausad av faktureringsskäl. Den befintliga tjänsten följer `main`, med automatisk deploy och PR-förhandsvisningar avstängda. Den behåller SQLite under `/app/backend/data` på sin beständiga disk. [Render-tjänsten](https://dashboard.render.com/web/srv-da8s5ofqj5pc73eqb6fg)

1. Granska samlingsändringen och CI. Kontrollera fysiska mobilflöden och kör ett prisprov i utveckling eller staging med de källor och butiker som ska omfattas. Bekräfta villkoren för automatiserad hämtning och publicering för respektive källa.
2. Efter uttryckligt godkännande av återstart, kontrollera fakturering, disk och backup. Sätt `MATJAKT_GROCERY_SCHEDULE_ENABLED=0` på produktionstjänsten **före återstart**, så att den tidigare schemainställningen inte kör importer direkt. Befintlig Blueprint anger `1`, vilket måste beaktas vid synkning. Provåterställ backupen i separat miljö.
3. Godkänn produktionsreleasen uttryckligen. GitHubs befintliga main-flöde kan då publicera webben och driftsätta backend. Verifiera hälsa, databas, receptbilder och prisflöde före nattaktivering.
4. Sätt `MATJAKT_GROCERY_SCHEDULE_ENABLED=1` på Render när nattjobbet är godkänt. Behåll `PRIMAT_API_KEY` och `MATJAKT_PRIMAT_CHAINS` tomma för drift utan Primat. Grundschemat i `Europe/Stockholm` startar Willys 02.00, Hemköp 03.00 och City Gross 04.00. ICA, Coop och Lidl har senare källstyrda tider när deras integration finns. Schemat kan styras med `MATJAKT_GROCERY_SCHEDULE`.
5. Följ senaste lyckade import, publicerade rader och fel för respektive källa efter första natten. Stäm av butik, vara, storlek, villkor och färskhet i appen och webben. Schemat kör i Render-tjänsten oberoende av ChatGPT. [Render-diskar](https://render.com/docs/disks)
