# -*- coding: utf-8 -*-
"""Primat-provider - ICA, Coop och Lidl via Primats betal-API i stället för
kedjornas egna webbplatser.

VARFÖR DENNA VÄG (utredd och live-verifierad 2026-09-02):
  - ICA: gamla apimgw-pub.ica.se dog i april 2024; dagens handla.ica.se
    kräver butiksval i ett robots-förbjudet flöde och ICA Gruppens villkor
    kräver skriftligt godkännande för kommersiell vidareanvändning. Ingen
    tillåten direktväg finns.
  - Coop: portal.api.coop.se är låst till Coops interna Azure AD-tenant -
    extern registrering går inte; coop.se:s villkor förbjuder kopiering.
  - Lidl: lidl.se publicerar inga ordinarie hyllpriser alls (bara kampanjer)
    och Lidl Plus-villkoren utesluter kommersiellt bruk.
  - Primat (https://primat.nu) tillåter uttryckligen kommersiellt byggande,
    täcker alla sex kedjorna med butiksspecifika priser, GTIN, kampanj- och
    medlemspriser. Butiksspecifika ICA-priser bevisade: 60 av 87 gemensamma
    GTIN skilde i pris mellan två Gävle-Maxi. Attribution krävs bara på
    gratisnivån (PRIMAT_ATTRIBUTION i services/pricing används redan).

ARKITEKTUR: samma mönster som övriga providers - hela butikskatalogen in i
grocery-databasen, sedan sköter den befintliga kanoniska matchningen och
prissättningsmotorn resten. Primats /products-SÖKNING används medvetet INTE
för prissättning: dess relevansrankning är brusig ("ägg" gav "Billinge ost"
hos Lidl) och Matjakts matcher är redan release-gate-testad.

Två anrop per katalog: GET /prices (butikens alla prisrader, cursor-
paginerade) ger pris/gtin/namn men SAKNAR paketstorlek och kategori;
POST /batch (100 uppslag/anrop) kompletterar med package/amount/unit/
category/jämförpris. Rader utan paketdata blir RawProduct med size=None -
prissättningsmotorn behandlar dem fail-closed (osäker rad, aldrig i säkra
totaler), precis som för alla andra kedjor.

KVOT OCH TAKT: gratisnivån är 60 anrop/min, 20 000 rader/dag, 200 rader/
anrop; App-nivån 250/min och 100 000 rader/dag (bekräftat ur Primats eget
429-svar 2026-09-10). Providern håller sig under takgränsen med en paus
mellan anropen och slutar hämta vid max_rows - det som redan hämtats behålls
och körningen märks "blocked" med ärligt besked, aldrig tyst trunkerad. Inga
kringgåenden: träffar vi en gräns rapporterar vi den.

TVÅ TAK, OCH DE MÄTER OLIKA SAKER. max_rows är vad EN körning får kosta.
Dygnskvoten är vad ALLA körningar tillsammans får kosta, och den räknades
inte alls förrän D5: varje rad bokförs nu i quota.py medan körningen pågår,
per UTC-dygn, och taket för en körning klipps mot det som är kvar. Tre
kedjor i schemat gånger det gamla taket 40 000 var 120 000 rader mot en kvot
på 100 000 - taket låg alltså över kvoten, och natten 2026-09-11 tog Coop
det som fanns medan ICA och Lidl aldrig kom förbi 429.

NYCKELN läses ur miljön (PRIMAT_API_KEY), loggas aldrig och ingår aldrig i
någon RawProduct eller något felmeddelande.
"""

import logging
import os
import re
import time
from datetime import datetime

from services.pricing.primat_client import PrimatError, _request

from .. import quota
from ..base import GroceryProvider
from ..errors import ProviderBlockedError
from ..models import RawProduct, Store
from ..streaming import ProductSink
from .citygross import normalize_gtin14

logger = logging.getLogger("matjakt.grocery.primat")

# Matjakts kedjenamn -> Primats kedjenycklar, alla sex. (primat_client.py:s
# CHAIN_TO_PRIMAT utelämnar medvetet Lidl/City Gross för fynd-flödet - här
# behövs hela kartan eftersom katalogimport ska kunna peka på vilken kedja
# som helst som Primat täcker.)
CHAIN_KEYS = {
    "ICA": "ica",
    "Coop": "coop",
    "Willys": "willys",
    "Hemköp": "hemkop",
    "Lidl": "lidl",
    "City Gross": "citygross",
}

# Matjakt är nationell - butikslistan är HELA svenska registret (GET /stores,
# ~2 800 butiker i ett anrop), aldrig ett postnummeruppslag. Vilka butiker som
# faktiskt importeras väljs av anroparen (efterfrågestyrt per användarort).

# Gratisnivåns tak är 200 rader/anrop; ett högre limit-värde skadar inte
# (servern klipper själv) men 200 håller sidorna förutsägbara.
PAGE_LIMIT = 200
BATCH_SIZE = 100

# 60 anrop/min på gratisnivån. 1.1 s mellanrum = ~54/min med marginal,
# utan att en Maxi-katalog (~225 anrop) tar mer än ~5 minuter.
SECONDS_BETWEEN_CALLS = 1.1

# Vad EN körning får kosta av dygnskvoten, som standard. Räknat, inte valt:
# dygnsbudgeten delad på de tre kedjor som har ett Primat-jobb i schemat
# (ICA, Coop, Lidl), så alla tre ryms under samma dygn. Se modulens docstring
# och services/grocery/quota.py.
PRIMAT_SCHEDULED_CHAINS = 3
DEFAULT_MAX_ROWS_PER_RUN = quota.DEFAULT_DAILY_ROW_BUDGET // PRIMAT_SCHEDULED_CHAINS


def _epoch(iso_timestamp) -> float | None:
    """"2026-09-02T03:32:13Z" -> epoktid. None in, None ut."""
    if not iso_timestamp:
        return None
    try:
        return datetime.fromisoformat(str(iso_timestamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class PrimatProvider(GroceryProvider):
    name = "primat"

    def __init__(self, chain: str, api_key: str | None = None,
                 max_rows: int | None = None, book_rows=None):
        if chain not in CHAIN_KEYS:
            raise ValueError(f"Primat täcker inte kedjan {chain!r}")
        if max_rows is None:
            # Styrbart utan koddeploy. Standardvärdet är RÄKNAT: dygnskvoten
            # delad på de tre Primat-kedjorna i schemat, så alla tre ryms
            # samma dygn. 40 000 gånger tre var 120 000 mot en kvot på
            # 100 000 - taket låg över kvoten, vilket är samma sak som inget
            # tak alls. En full Maxi-katalog kostar ~22 000 (prisrader plus
            # batchuppslag), så utrymmet räcker med marginal.
            råtak = (os.environ.get("PRIMAT_MAX_ROWS_PER_RUN") or "").strip()
            max_rows = (int(råtak) if råtak.isdigit() and int(råtak) > 0
                        else DEFAULT_MAX_ROWS_PER_RUN)
            # DYGNET KLIPPER KÖRNINGEN. Har dagens övriga körningar redan
            # ätit upp kvoten får den här bara det som är kvar. Utan det
            # kunde tre körningar à 33 333 bli 100 000 även när de två
            # första redan förbrukat allt, och då blir den tredje bara ett
            # 429 som kostar tid och lämnar en blocked-markering.
            #
            # Bara på den härledda vägen: ett uttryckligt max_rows är en
            # uttrycklig instruktion och klipps inte.
            max_rows = min(max_rows, quota.headroom())
        self.chain = chain
        self._primat_chain = CHAIN_KEYS[chain]
        # .strip(): en nyckel som klistrats in i Renders formulär bär ofta
        # en radbrytning, och urllib vägrar då headern med "Invalid header
        # value" - vars text bar hela nyckeln in i ett publikt felfält.
        # api_server strippar sin egen kopia; den här vägen läste miljön själv
        # och gick förbi den.
        self._api_key = (api_key or os.environ.get("PRIMAT_API_KEY", "")).strip() or None
        # Tak för hur många datarader (prisrader + batchsvar) en körning får
        # kosta av dagskvoten. Nås taket avbryts hämtningen ÄRLIGT - det
        # hämtade behålls och körningen rapporteras "blocked", se
        # get_products.
        self._max_rows = max_rows
        # Bokföringen. Injicerbar för tester; i drift är det quota.book_rows,
        # som skriver till KV-storen per UTC-dygn.
        self._book_rows = book_rows if book_rows is not None else quota.book_rows
        self._rows_spent = 0
        self._last_call = 0.0

    @property
    def rows_spent(self) -> int:
        """Rader den HÄR körningen har förbrukat. Dygnets summa ligger i
        quota.rows_spent()."""
        return self._rows_spent

    def _spend(self, count: int):
        """Räknar raderna både för körningen och för dygnet.

        Bokförs MEDAN körningen pågår. Att vänta till slutet hade gjort
        bokföringen beroende av att körningen lyckas, och det är just de
        körningar som inte lyckas (429, timeout, deploy mitt i) som kostat
        rader utan att lämna ett spår."""
        if count <= 0:
            return
        self._rows_spent += count
        try:
            self._book_rows(count)
        except Exception:
            logger.exception("Kunde inte bokföra %d rader mot dygnskvoten", count)

    # ------------------------------------------------------------------ API
    def _call(self, method: str, path: str, params=None, body=None):
        if not self._api_key:
            raise PrimatError("PRIMAT_API_KEY är inte satt - Primat-import kräver nyckeln i miljön")
        wait = SECONDS_BETWEEN_CALLS - (time.monotonic() - self._last_call)
        if wait > 0:
            time.sleep(wait)
        self._last_call = time.monotonic()
        return _request(method, path, api_key=self._api_key, params=params, body=body)

    # ---------------------------------------------------------------- stores
    def get_stores(self) -> list[Store]:
        """Kedjans ALLA svenska butiker, ur Primats nationella register
        (GET /stores - hela landet i ett anrop, med adress, postnummer, ort
        och koordinater).

        Butiker med täckningsnivån "offers_only" (bara kampanjrader, inga
        ordinarie priser) markeras active=False: de duger inte till att
        prissätta en matkorg, och att importera dem vore att bygga en
        katalog där nästan varje rad saknar pris."""
        result = self._call("GET", "/stores")
        stores = []
        for row in result.get("data", []):
            if row.get("chain") != self._primat_chain or not row.get("store_id"):
                continue
            coordinates = row.get("coordinates") or {}
            stores.append(Store(
                id=0, chain=self.chain,
                external_store_id=str(row["store_id"]),
                name=row.get("name") or "", city=row.get("city"),
                postal_code=(row.get("postcode") or "").replace(" ", "") or None,
                address=row.get("address"),
                latitude=coordinates.get("latitude"),
                longitude=coordinates.get("longitude"),
                active=(row.get("tier") == "full"),
                provider="primat"))
        return stores

    # -------------------------------------------------------------- products
    def get_products(self, store_id: str, on_products=None) -> list[RawProduct]:
        """Butikens katalog: prisrader från /prices, paketdata från /batch.

        D7 - STEG 1 OCH 2 ÄR FLÄTADE, INTE STAPLADE. Förut hämtades hela
        prislistan till en lista, sedan slogs allt upp mot /batch till en
        `details`-dict, och först därefter normaliserades katalogen. En hel
        Maxi-katalog låg alltså i minnet tre gånger om samtidigt som
        processen kör Chromium på 512 MB. Nu slås varje färdig klump om
        BATCH_SIZE prisrader upp direkt, normaliseras och lämnas vidare -
        minnet blir O(BATCH_SIZE) i stället för O(katalog).

        Radbokföringen är oförändrad, och det är avsiktligt: prisraderna får
        halva budgeten (`price_budget`), uppslagen resten, och varje rad
        bokförs mot dygnskvoten medan körningen pågår (D5). Flätningen
        kräver bara att prisloopen räknar SINA rader för sig - `_rows_spent`
        innehåller numera även uppslagsrader när prisloopen fortfarande
        snurrar.

        `on_products` fungerar som hos City Gross och Axfood: med callback
        strömmas katalogen och returvärdet är tomt, utan callback returneras
        allt."""
        store_key = f"{self._primat_chain}:{store_id}"

        # Steg 1: butikens prisrader (flata: pris/gtin/namn, ingen paket-
        # storlek). Halva radbudgeten reserveras åt steg 2 - varje hämtad
        # produkt kostar en batchrad till, och en katalog UTAN paketdata
        # vore bara fail-closed-rader.
        price_budget = self._max_rows // 2
        sink = ProductSink(on_products)
        # Prisrader som väntar på sitt uppslag. Töms ned till under BATCH_SIZE
        # efter varje sida, så den här listan är hela minnesavtrycket.
        pending: list[dict] = []
        price_rows_spent = 0
        cursor = None
        truncated = False
        capped = False

        def resolve(chunk: list[dict]) -> None:
            """Slår upp en klump prisrader, normaliserar och lämnar vidare."""
            nonlocal truncated, capped
            details: dict[str, dict] = {}
            # `+ len(chunk)`, inte bara ">=": ett uppslag kostar en rad per
            # prisrad, och ett tak som kollas efter att raderna redan
            # spenderats är ett tak som överskrids med en klump varje gång.
            if capped or self._rows_spent + len(chunk) > self._max_rows:
                # Radtaket nått: resten normaliseras UTAN paketdata i stället
                # för att tappas. Samma sak som förut, där /batch-loopen
                # bröt men alla prisrader ändå normaliserades.
                if not capped:
                    logger.warning("Primat %s: radtaket %d nått under /batch - "
                                   "resterande rader saknar paketdata", store_key, self._max_rows)
                truncated = True
                capped = True
            else:
                lookups = [{"chain": self._primat_chain, "store_id": store_id,
                            "product_id": row.get("product_id")} for row in chunk]
                result = self._call("POST", "/batch", body={"lookups": lookups})
                for entry in result.get("data", []):
                    for product in entry.get("results", []) or []:
                        pid = product.get("product_id")
                        if pid:
                            details[pid] = product
                self._spend(len(chunk))
            for row in chunk:
                normalized = self.normalize_product(
                    (row, details.get(row.get("product_id")), store_id))
                if normalized is not None:
                    sink.add(normalized)

        while True:
            params = {"stores": store_key, "limit": PAGE_LIMIT}
            if cursor:
                params["cursor"] = cursor
            page = self._call("GET", "/prices", params=params)
            rows = page.get("data") or []
            pending.extend(rows)
            price_rows_spent += len(rows)
            self._spend(len(rows))
            cursor = page.get("next_cursor")
            while len(pending) >= BATCH_SIZE:
                resolve(pending[:BATCH_SIZE])
                del pending[:BATCH_SIZE]
            if not cursor or not rows:
                break
            # price_rows_spent, inte _rows_spent: den senare bär numera även
            # uppslagsraderna, och hade klippt prishämtningen på halva
            # budgeten långt innan prisraderna faktiskt ätit upp den.
            if price_rows_spent >= price_budget:
                truncated = True
                logger.warning("Primat %s: radbudgeten (%d för priser av %d totalt) "
                               "nådd - katalogen blir partiell men komplett per rad",
                               store_key, price_budget, self._max_rows)
                break
        if pending:
            resolve(pending)
            pending = []

        products = sink.drain()

        logger.info("Primat %s: %d produkter, som mest %d samtidigt i minnet",
                    store_key, sink.count, sink.peak_buffered)
        if truncated:
            # Ärligt avbrott i stället för tyst partiell katalog: det som
            # hämtats sparas av importern (partial_products), körningen
            # märks "blocked" och beskedet säger varför. sink.count, inte
            # len(products): under streaming ÄR products tom - allt utom
            # sista batchen ligger redan i staging.
            raise ProviderBlockedError(
                f"Primats radtak ({self._max_rows} rader) nåddes - {sink.count} "
                f"produkter sparade, resten av katalogen väntar på nästa körning/kvot",
                partial_products=products)
        return products

    def health_check(self) -> bool:
        """Ett billigt /me-anrop: nås Primat och gäller nyckeln? Svarar
        också nej när kvoten i praktiken är slut för dagen."""
        try:
            me = self._call("GET", "/me")
        except PrimatError:
            return False
        plan = me.get("plan") or {}
        used = plan.get("rows_returned_today")
        cap = plan.get("rows_per_day")
        if used is not None and cap is not None and used >= cap:
            return False
        return bool(me.get("user"))

    def get_product_details(self, product_id: str, store_id: str) -> RawProduct | None:
        try:
            product = self._call(
                "GET", f"/products/{self._primat_chain}/{store_id}/{product_id}")
        except PrimatError:
            return None
        if not product or not product.get("product_id"):
            return None
        price_shape = self._detail_to_price_row(product)
        return self.normalize_product((price_shape, product, store_id))

    @staticmethod
    def _detail_to_price_row(product: dict) -> dict:
        """Ett /products-detaljsvar (nästlade prices{}) till samma flata form
        som /prices-raderna, så normalize_product bara behöver EN form."""
        prices = product.get("prices") or {}
        offer = prices.get("offer") or {}
        multi = prices.get("multiprice") or {}
        member_multi = prices.get("member_multiprice") or {}
        return {
            "chain": product.get("chain"), "store_id": product.get("store_id"),
            "product_id": product.get("product_id"), "name": product.get("name"),
            "brand": product.get("brand"), "gtin": product.get("gtin"),
            "changed_at": product.get("changed_at"),
            "price": prices.get("regular"), "member_price": prices.get("member"),
            "multi_price": multi.get("price"), "multi_count": multi.get("quantity"),
            "member_multi_price": member_multi.get("price"), "member_multi_count": member_multi.get("quantity"),
            "effective_price": prices.get("effective"),
            "offer_price": offer.get("price"), "offer_label": offer.get("label"),
            "offer_valid_until": offer.get("valid_until"),
        }

    def normalize_product(self, raw_product) -> RawProduct | None:
        """(prisrad, batchdetalj-eller-None, store_id) -> RawProduct.

        FAIL CLOSED: en rad helt utan pris (varken ordinarie eller effektivt
        - typiskt kampanjskuggor i offers_only-data) blir None och sparas
        inte alls. Hellre en saknad produkt än en produkt som ser prissatt
        ut men inte är det."""
        price_row, detail, store_id = raw_product
        detail = detail or {}

        regular = price_row.get("price")
        offer_price = price_row.get("offer_price")
        effective = price_row.get("effective_price")
        if regular is None and effective is None and offer_price is None:
            return None

        campaign = None
        if offer_price is not None and (regular is None or offer_price < regular):
            # Offer prices can be per unit even when the offer requires two
            # packages or membership. Such prices must stay out of checkout
            # estimates for a single package.
            label = (price_row.get("offer_label") or "").casefold()
            conditional_label = re.search(r"\b(?:[2-9]|[1-9]\d+)\s*för\b|medlemspris|stammispris", label)
            quantity_prices = (
                ("multi_price", "multi_count"),
                ("member_multi_price", "member_multi_count"),
            )
            conditional_price = offer_price == price_row.get("member_price") or any(
                (price_row.get(count) or 0) > 1 and offer_price == price_row.get(price)
                for price, count in quantity_prices
            )
            if conditional_label or conditional_price:
                if regular is None:
                    return None
            else:
                campaign = offer_price

        comparison = (detail.get("prices") or {}).get("comparison") or {}
        urls = detail.get("urls") or {}

        return RawProduct(
            chain=self.chain,
            external_product_id=str(price_row.get("product_id")),
            name=price_row.get("name") or "",
            store_id=str(store_id),
            store_name="",
            gtin=normalize_gtin14(price_row.get("gtin")),
            brand=price_row.get("brand") or detail.get("brand"),
            size=detail.get("package"),
            quantity=detail.get("amount"),
            unit=detail.get("unit"),
            category=detail.get("category"),
            image_url=None,  # gratisnivån saknar bildfält; App-nivån ger
                             # kedjans original-URL utan bildrättigheter -
                             # Open Food Facts-fallbacken är kvar rätt väg.
            regular_price=regular,
            campaign_price=campaign,
            member_price=price_row.get("member_price"),
            multibuy_price=price_row.get("multi_price"),
            unit_price=comparison.get("price"),
            source_url=urls.get("source"),
            # NU, inte källans changed_at: fetched_at blir verified_at i
            # butikspriset, och ett pris som Primat bekräftade för en vecka
            # sedan men vi hämtade i natt är verifierat i natt - annars föll
            # färska Primat-priser för fyradygnsregeln direkt vid import.
            fetched_at=time.time(),
            campaign_valid_to=_epoch(price_row.get("offer_valid_to") or price_row.get("offer_valid_until"))
            if campaign is not None else None,
        )
