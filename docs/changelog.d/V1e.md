---
paket: V1e
titel: Delat Matmöte med versionsvillkor och uttryckligt menyval
---

Beroende: #277 (lokal pilot) och #280 (serverns atomiska dokumentrevision).
En separat flagga, hushall.matmotet.synk, är AV och ska förbli av tills
båda beroendena har sammanförts och verifierats. Ingen merge/deploy.

Familjen kan i utvecklingspiloten dela utkast via befintligt veckodokument.
Admin tilldelar en dag, inloggad familjemedlem väljer från den tilldelade
dagens receptalternativ, admin granskar. Vid godkännande kan varje enhet
uttryckligen välja att använda den gemensamma menyn. Ingen hämtning eller
osäker skrivning ersätter telefonens egen vecka. Ett 409-svar eller
nätfel kräver ny hämtning före omförsök. Konverterar aldrig befintliga
veckodokument i andra format. Delad lista spärras i piloten för telefoner
vars plan inte överensstämmer och för andra än hushållets admin; ordinarie
listans manuella statusar lämnas till befintlig listlogik.

48 riktade Node-tester gröna (varav 8 nya; två oberoende klientminnen
med versionsvillkorad testtransport), syntaxkontroll app.js godkänd.
#280:s fem riktade dokumentrevisionstester mot SQLite gröna separat.
Inte ett riktigt E2E mot sammanslagen backend eller fysisk mobil.

Begränsningar: det befintliga veckodokumentets generella notifieringar
används också under utkastets steg; riktade valnotiser och native push
ej verifierade. Veckodokument och listuppdatering är fortfarande två
anrop. Vid aktiv pilot hämtas full hushållssynk för att säkert läsa
dokumentet även om listans revisionsmarkör har gått vidare; det bör
mätas eller ersättas med ett riktat dokumentanrop innan större utrullning.
UI:s rollflöde är ännu inte en komplett serverförankrad arbetsflödesmodell.
Ingen skarp release eller påstådd verifiering av fysisk telefon.
