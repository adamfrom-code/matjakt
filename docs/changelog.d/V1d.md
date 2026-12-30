---
paket: V1d
titel: Villkorad dokumentversion för familjens framtida veckosynk
---

Hushållets befintliga dokument-API kan nu använda `expectedRevision`
vid sparning. Revisionen gäller just dokumentet, inte hela hushållet:
samtidiga ändringar i exempelvis inköpslistan ska inte blockera ett
veckoval. Vid skapande anges 0, annars dokumentets senast lästa revision.
Jämförelse och skrivning sker i samma SQLite-transaktion. En inaktuell
version returnerar 409 med aktuell dokumentrevision, utan att skriva om
dokumentet eller skicka en notis. Gamla klienter utan versionsvillkor
får sitt oförändrade beteende.

Fem nya riktade Python-tester föll på den tidigare implementationen och
går nu grönt, inklusive två samtidiga anslutningar till riktig temporär
SQLite. 22 tidigare riktade lagertester för revisioner, inköpslista och
skafferi går också grönt. Syntaxkontroll av de två ändrade filerna grön.
Ingen full repo-svit eller live-testning.

Detta är en förutsättning för gemensam veckomeny och Matmöte, inte deras
färdiga synk. Klienter måste fortfarande föra med dokumentrevisionen,
hämta senaste versionen och hantera konflikt med användarens medvetna
val. Äldre ovillkorade skrivningar kan ännu skriva över dokumentet.
Ingen ändring av autentisering, behörigheter, struktur, pris eller betalning.
