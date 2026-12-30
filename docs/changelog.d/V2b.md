---
id: V2b
zone: Z-FRONT-CORE
title: Receptinstruktioner även offline
---

Reservbankens 242 recept har tillagningssteg i API-fältet instructions. Appens receptvyer läser steg. Mappa en gång i fromApi så att befintliga instruktioner visas utan nät. Inga nya recepttexter, priser eller ingredienser tillförs. Regressionstestet går genom verkliga loadRecipes med simulerat nätavbrott och jämför varje recept i den medföljande banken.
