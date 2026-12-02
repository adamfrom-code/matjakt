---
paket: K6e
titel: Utskickstesterna delar klocka med loggräkningen
---

De två testerna för misslyckade mejl och söndagsnotiser läser loggens 30-dagarsfönster vid utskickets testdatum. Då behåller påståendena sin betydelse när den verkliga kalendern går vidare.
