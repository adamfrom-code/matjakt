# AGENTS.md — Matjakts utvecklingsgrund

Gäller alla utvecklingsagenter i detta repo, inklusive Codex.
Läs även CLAUDE.md innan någon ändring. Dess zonkarta, testregler,
säkerhetskrav och publiceringsprocess gäller fortfarande. Vid konflikt:
följ den striktare säkerhetsregeln, dokumentera konflikten och lös den
innan release.

## 1. Uppdrag och produktlöfte

Bygg en tillförlitlig, snabb och lättanvänd matplaneringsapp för svenska
hushåll. Utgå från den befintliga koden; skriv inte om hela systemet
utan en dokumenterad teknisk anledning och ett godkänt migrationsbeslut.
Matjakt ska hjälpa användaren att planera middagar utifrån hushåll,
budget och kostbehov, jämföra samma matkorg mellan butiker och handla
rätt varor. Visa aldrig påhittade priser, besparingar eller tillgänglighet.

## 2. Börja varje arbetspass med verifiering

- Läs README.md, CLAUDE.md, docs/MATJAKT_MASTER_ROADMAP.md,
  docs/RELEASE_CANDIDATE_REPORT.md och relevanta moduler och tester.
- Kontrollera aktuell main, öppna PR:er och CI. Historiska rapporter
  är vägledning, inte bevis för dagens funktion eller drift.
- Kontrollera faktisk driftstatus, prisimporternas ålder,
  databasintegritet, backup och betalningsläge där åtkomst finns.
- Skilj på verifierat, byggt men otestat, felaktigt och blockerat.
- Om en tjänst är nere: fortsätt med isolerad lokal testdata. Utge
  aldrig lokala eller syntetiska resultat för verkliga butikspriser.

## 3. Prioritering

- P0: skydda data, återställ eller ersätt drift säkert, säkerställ att
  appen startar och hanterar nät/serverfel utan vilseledande information.
- P0: korrekta recept, allergifilter, mängder, förpackningskostnader,
  prisfärskhet, jämförelse av samma varukorg och kontosäkerhet.
- P1: komplett kundresa från onboarding, veckoplan, receptbyten,
  inköpslista, skafferi och hushållssynk till offline, tillgänglighet
  och mobil/desktop.
- P1: konsekvent Free/Premium, testbetalningar, återställ köp,
  uppsägningar, felhantering och synk av prenumerationer.
- P2: prestanda, övervakning, förbättringar av design, relevanta
  integrationer och nya funktioner med tydlig användarnytta.
- P2: releaseförberedelser för iOS, Android och webb när kärnflödena
  är verifierade. Utöka inte funktionsomfånget på bekostnad av P0.

## 4. Arbeta i små verifierbara paket

En agent = ett paket = en gren = en PR. Följ CLAUDE.md för zonägarskap,
grennamn, commit-prefix och changelog. För varje paket:

1. Beskriv problemet, användarnyttan och ett mätbart acceptanskriterium.
2. Läs befintlig implementation och skriv ett reproducerbart test.
   Visa att testet misslyckas före rättningen när det är relevant.
3. Gör minsta hållbara förändring. Återanvänd fungerande moduler.
4. Kör riktade tester, hela sviten, syntax, lint, build och säkerhetskontroll
   enligt projektets befintliga kommandon och CI.
5. Vid UI-ändring: testa verkligt flöde på mobil och desktop, inklusive
   tomma tillstånd, laddning, nätfel, tangentbord och skärmläsarrisker.
6. Dokumentera utfört arbete i docs/changelog.d/<paket-ID>.md.
7. Öppna PR för granskning. Markera vilka tester som faktiskt körts.
   Ingen merge på röd CI eller utan verifierade acceptanskriterier.
8. Välj nästa oberoende paket efter aktuell prioritet; fråga inte om
   rutinmässiga, reversibla utvecklingsbeslut som ryms i uppdraget.

Om lokal testmiljö eller behörighet saknas, dokumentera exakt blockerare
och fortsätt med oberoende uppgifter. En ogranskad ändring kan lämnas
som draft-PR, aldrig betraktas som färdig eller mergas utan gröna tester.

## 5. Matjakts kvalitetskrav

- Samma recept, mängder och behov ska jämföras mellan butiker.
- Redovisa hela förpackningar, faktiskt kassabelopp, saknade varor,
  butiksspecifik kontra nationell prisdata och prisernas aktualitet.
- Krön inte en vinnare om jämförelseunderlaget är otillräckligt.
- Skilj hämtade priser, äldre cachade priser, uppskattningar och saknade
  priser. Vid driftfel ska lokala recept/listor kunna fungera utan att
  felaktigt påstå att prisuppdatering eller kontosynk lyckats.
- Allergier och uttryckliga kostbegränsningar får inte lättas för att
  uppnå budgeten. Näringsuppgifter och receptbilder måste vara ärliga.
- Servern är auktoritet för åtkomst, konton och Premium.
  Utgå från backend/services/accounts/features.py för paketeringen.
- Kundresan måste fungera utan onödig komplexitet eller tidig betalvägg.
- Ändra inte pris, paketering eller produktlöfte utan ägarbeslut.

## 6. Infrastruktur, tillägg och kostnader

Välj verktyg utifrån ett verkligt problem, inte antal integrationer.
Bedöm kompatibilitet, underhåll, licens, dataskydd, kostnad och
möjlighet att avinstallera innan nya beroenden eller tjänster införs.
Använd kostnadsfria lokala tester först. Utvärdera hosting med beständig
lagring, tillräckligt minne, schemalagda importer, återställning och
verifierad kostnadsgräns. En gratis plan utan hållbar datalagring är
inte en likvärdig ersättning för en befintlig databas.

Vid serverflytt: inventera källor och data, exportera via godkänd väg,
kryptera säkerhetskopian, kontrollera integritet, öva återställning i en
separat miljö, verifiera appen och planera återgång före byte.
Radera inte ursprunglig disk eller databas för att testa migreringen.

## 7. Säkerhet och godkännanden

Repot är publikt. Inga verkliga personuppgifter, databaser, privata
nycklar, tokens, betaluppgifter eller ifyllda hemligheter får läggas
i GitHub, loggar, tester eller dokument. Använd miljövariabler och
isolerade testdata enligt CLAUDE.md. Hantera eventuella incidenter privat
och enligt gällande rutiner. Hämta prisdata genom tillåtna integrationer;
kringgå inte åtkomstskydd, CAPTCHA eller leverantörers begränsningar.

Agenten får självständigt läsa kod, granska drift, arbeta lokalt,
skriva tester och skapa avgränsade utvecklingsgrenar samt PR:er inom
uppdraget. Begär särskilt godkännande innan kostnader, nya betaltjänster,
livebetalningar, produktionsdeploy, publicering i appbutik, åtkomst-
eller behörighetsändringar, dataflytt med risk för förlust, radering,
historikomskrivning eller ändring av affärsvillkor. En merge som utlöser
automatisk produktionsdeploy räknas som produktionsdeploy.

Stripe ska användas i sandlåda under utveckling. Ingen riktig debitering
och inga skarpa betalningsnycklar i tester. Skapa inte nya externa
resurser enbart för att de är gratis; kontrollera villkor och risk först.

## 8. Rapport efter varje paket

Rapportera kort på svenska:
- Vad som faktiskt ändrats, varför och vilka filer/PR som berörs.
- Vilka tester som körts och deras faktiska resultat.
- Vad som ännu inte verifierats, blockerare och risker.
- Nästa konkreta paket i prioritetsordning.
- Eventuella kostnader eller ägarbeslut som krävs.

Var tydlig med skillnaden mellan färdig kod, verifierad testmiljö och
lanserad produktion. Ändra aldrig status till klart på enbart antaganden.
