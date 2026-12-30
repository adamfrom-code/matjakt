---
paket: V1b
titel: Matmötets familjevy med tilldelning, middagsval och godkännande
---

En ren vymodul, `src/views/matmotet.js`, presenterar Matmötets tillstånd:
vem som väljer en middag, vilka riktiga receptförslag som finns, vilket val
som skickats in och vilka dagar som är godkända. Den visar tomma tillstånd
och visar hur många dagar som har valts respektive godkänts. Ett val kan
ändras även efter ett första godkännande; tjänsten hanterar då omprövning.
Det går också att be om en annan rätt och ta bort en tilldelning. Knappen
Godkänn veckan visas endast när modellens uttryckliga flagga tillåter det.

Knapparna lämnar stabila data-attribut för appens kommande händelsehantering.
Vyn gör inte nätanrop, ändrar inte planering och antar inte behörighet utifrån
namn eller ålder. Den skapar inga priser, nya recept eller bilder.

11 riktade Node-tester och syntaxkontroll har körts lokalt med projektets
befintliga HTML-hjälpare. Ett lokalt kombinationsprov tillsammans med V1a
verifierade att tilldelning, val, avslag, omval och slutgodkännande ritas
så som tjänsten beskriver. Full repo-svit, produktion, mobilrendering och
synk mellan användare är **inte verifierade**. Vyn är inte kopplad till
app.js ännu; tjänstelager, riktig hushållssynk och notiser måste kopplas in
och provas innan Matmötet kan släppas. Källfilerna hämtades genom GitHub
eftersom full utcheckning inte fungerade i arbetsmiljön.
