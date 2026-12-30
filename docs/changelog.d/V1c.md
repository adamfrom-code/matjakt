---
paket: V1c
titel: Matmötet som lokal pilot i Vecka
---

V1c kopplar V1a:s modell och V1b:s vy till Vecka under en ny flagga
som är av som standard. Hushållets administratör kan på en gemensam
skärm låta familjen välja bland befintliga godkända middagar. Vid slutlig
bekräftelse uppdateras ordinarie veckoplan, dagarnas närvaro bevaras och
priserna räknas om via appens befintliga flöde. Matmötet skickar inte egna
priser, notiser eller dokument.

Utkastet är tillfälligt och lokalt. Texten förklarar att det inte delas
mellan telefoner eller sparas vid omladdning. Ett ändrat hushåll, en
ändrad vecka eller en ändrad kandidatlista får inte resultera i att en
gammal plan läggs över den aktuella. Dubbletter och för många middagar
avvisas, övriga dagar behålls.

Åtta nya riktade Node-tester gröna samt 32 tidigare tester för V1a/B.
Syntaxkontroll av app.js godkänd. Fullt repo, app-bundle, mobil/desktop
E2E och delning mellan fysiska enheter ännu inte verifierade. Ingen merge
eller produktionsändring. Beroende: #271 och #272; V1b-filerna följer
oförändrade med i denna separata utvecklingsgren eftersom de annars
saknas från V1a:s förälder. Vid sammanförande med integrationsgrenen
ska samma filer inte dubblas.
