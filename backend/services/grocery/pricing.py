"""Recipe Pricing Engine - turns a week's ingredient needs into a real
checkout cost per chain, using the products actually in grocery.db.

    INGREDIENTS (already summed for the week)
      -> conservative match to a real product per chain
      -> whole-package maths (you buy packages, not grams)
      -> real checkout cost + honest coverage

Two rules shape everything here:

1. NEVER INVENT A PRICE. An ingredient with no confident product match, or a
   matched product with no price, is reported as missing - never estimated,
   never silently skipped from the total in a way that makes a chain look
   cheaper than it is. A total is only comparable when you also know how much
   of the list it actually covers, which is why every result carries coverage.

2. CONSERVATIVE MATCHING. A wrong match is worse than no match: pricing
   "kycklingfilé" against kycklingkorv produces a confidently wrong number,
   which is more damaging than admitting we don't know. Matching therefore
   requires the ingredient to be what the product name LEADS with, matches
   Swedish compounds only on their head (last) element, and rejects
   known-confusable categories outright (see INGREDIENT_RULES).

=== KNOWN LIMITATION - READ BEFORE TRUSTING COVERAGE NUMBERS ===
Name-only matching has a hard precision ceiling, and this module is at it.
Swedish compounds put the head last, so "messmör" (whey spread), "levainrost"
(bread) and "frasrost" (crispbread) are grammatically headed by smör/ost and
cannot be told apart from the real ingredient by name alone. Each one found
in live data has been added to INGREDIENT_RULES, but that is whack-a-mole,
not a general solution.

The real fix is CATEGORY data. City Gross already returns proper categories
(bfCategory: "Mellanmjölk"); Willys and Hemköp expose a category tree
endpoint that the collectors do not yet use (they search by term instead).
Collecting by category would give every product a category and let matching
require "this product is in the dairy category" rather than inferring it
from the name. That is the single highest-value improvement to this engine
and is NOT done yet.

Consequence today: coverage against a term-collected catalog is roughly
50-70%, and the misses are honest misses (reported in missingItems), not
silent wrong prices. Treat coverage as a first-class part of any total.
"""

import math
import re
import time
import unicodedata
from functools import lru_cache

# =============================================================================
# CATEGORY (DEPARTMENT) MATCHING
# =============================================================================
# Name-only matching has a hard precision ceiling (see the module docstring).
# Real category data raises it, because the aisle a product sits in is a fact
# the chain asserts - not something inferred from a Swedish compound noun.
#
# The department keywords below are taken from the ACTUAL category vocabulary
# of the live chains (verified 2026-08-31 by walking Willys' 452 and Hemkop's
# 428 leaf categories, plus City Gross' superCategory/category/bfCategory
# triplet), not from a guess at what a Swedish grocery tree looks like.
#
# Matching is on the WHOLE category path ("Mejeri, ost & agg > Mjolk >
# Lattmjolk"), because the department only ever appears in the ancestors.
# Keywords are written folded (accent-stripped, lowercase) because that is
# what they are compared against.
DEPARTMENT_KEYWORDS = {
    "meat": ["kott, chark", "kott, fagel", "chark & fagel", "fagel & chark",
             "kott & fagel", "kott & kyckling", "kott, burgare", "chark",
             "manuell delikatess"],
    "fish": ["fisk & skaldjur", "fisk och skaldjur"],
    "dairy": ["mejeri", "ost & agg", "delikatessen > ost"],
    "produce": ["frukt & gront", "frukt och gront", "potatis & rotsaker",
                "kal & rotsaker"],
    "pantry": ["skafferi", "skafferiet"],
    # City Gross words several of these differently from the Axfood chains,
    # and a wording we do not know maps to NO department - which means the
    # category layer silently steps aside and the name rules decide alone.
    # That is how "Smör Havssalt Majskakor" (rice cakes, in "Bröd & bageri >
    # Kex & tilltugg") got priced as butter: the aisle knew, we just did not
    # speak its dialect. Taken from the real vocabulary of all three chains.
    "bread": ["brod & kakor", "brod och kakor", "brod & bageri", "brod", "bageri",
              "kex & tilltugg"],
    "frozen": ["fryst"],
    "readymeal": ["fardigmat"],
    "vegetarian": ["vegetariskt"],
    "deli": ["delikatessen"],
    # Cold cuts. Their department is "meat", but sliced ham and roast beef
    # are things you put on bread, not things you fry. "Rostbiff Deliskivor"
    # was being priced as a steak.
    "coldcuts": ["palagg", "skivat palagg", "delikatesschark", "charkuterier"],
    "drinks": ["dryck"],
    # Departments a raw recipe ingredient NEVER comes from. This is the
    # single broadest precision win: it rejects the whole class of failures
    # that name rules had to fight one at a time - dog food ("Mini Small
    # Kyckling Ris Active"), sweets ("Chokladagg"), snacks ("Micropop Smor
    # Popcorn").
    # Matched on WORD BOUNDARIES, not as raw substrings - "djur" as a plain
    # substring also matches "skaldjur", which classified every shrimp and
    # shellfish aisle as pet food and took "Räkor" from 13 candidates to 0.
    "pet": ["djur", "hund", "katt", "smadjur", "djurmat", "djurtillbehor", "husdjur"],
    "baby": ["barn", "blojor", "valling & ersattning", "barnmat", "barnsnacks",
             "barnvard"],
    "nonfood": ["hem & stad", "hem & hushall", "halsa & skonhet", "apotek",
                "tobak", "kiosk", "blommor", "gor det sjalv", "media", "klader",
                "koket", "hem & fritid", "skonhet & hygien", "hushall", "halsa"],
    "confectionery": ["godis", "snacks", "chips", "choklad", "tuggummi",
                      "popcorn", "glass"],
}

# Departments that never contain a cooking ingredient, whatever the recipe
# asks for. Applied to every ingredient, so no per-ingredient rule is needed.
NEVER_INGREDIENT_DEPARTMENTS = {"pet", "baby", "nonfood", "confectionery"}

# The one legitimate exception to the snacks veto: nuts, seeds and dried
# fruit really do live in the snacks aisle at every chain. For exactly these
# ingredients "confectionery" is a real pantry shelf - a recipe topping a
# soup with peanuts priced as MISSING because the only peanuts in the store
# sat next to the crisps. Pet/baby/nonfood stay vetoed even for these.
SNACK_AISLE_INGREDIENTS = {
    "jordnotter", "cashewnotter", "mandel", "hasselnotter", "valnotter",
    "pistagenotter", "notter", "solrosfron", "pumpafron", "sesamfron",
    "russin", "jordnotssmor",
    # Kärn-aliasen prövas under sitt eget namn i kategorivakten, så de
    # behöver samma snackshylle-undantag som fröna de är alias för.
    "solroskarnor", "pumpakarnor",
    # Tortilla chips for a taco bake are bought exactly where the crisps
    # live; that is not a matching error, it is where the shelf is.
    "tortillachips",
    # Själva tortillabröden står på samma texmex-hylla ("Bröd, chips &
    # skal") - chips-ordet i hyllnamnet är inte ett matchningsfel.
    "tortillabrod", "tortilla", "tortillas", "wraps",
}

# Which departments an ingredient may legitimately come from. An ingredient
# NOT listed here gets no category constraint beyond the universal one - the
# name rules alone decide, exactly as before. That keeps this additive: it
# can reject a wrong match, never invent a right one.
#
# Frozen is allowed wherever a frozen form is a real product a shopper would
# buy (frozen fish, frozen berries), and left out where it would let a ready
# meal in.
INGREDIENT_DEPARTMENTS = {
    # --- produce that shares its name with drinks and sweets. "Apelsin"
    # matched orange-flavoured sparkling water; fruit comes from the fruit
    # aisle, full stop.
    # Bread, not the Spanish potato omelette in the ready-meal aisle that
    # shares the word.
    "tortillabröd": {"bread", "pantry"},
    "apelsin": {"produce"},
    "päron": {"produce"},
    "mango": {"produce", "frozen"},
    "ananas": {"produce"},
    "hallon": {"produce", "frozen"},
    "blåbär": {"produce", "frozen"},
    "jordgubbar": {"produce", "frozen"},
    # --- dairy
    "smör": {"dairy"},
    "grädde": {"dairy"},
    "vispgrädde": {"dairy"},
    "matlagningsgrädde": {"dairy"},
    "crème fraiche": {"dairy"},
    "gräddfil": {"dairy"},
    "mjölk": {"dairy"},
    "filmjölk": {"dairy"},
    "yoghurt": {"dairy"},
    "kvarg": {"dairy"},
    "ost": {"dairy", "deli"},
    "riven ost": {"dairy", "deli"},
    "fetaost": {"dairy", "deli"},
    "halloumi": {"dairy", "deli"},
    "parmesan": {"dairy", "deli"},
    "mozzarella": {"dairy", "deli"},
    "ägg": {"dairy"},
    "margarin": {"dairy"},
    # --- meat
    "kycklingfilé": {"meat", "frozen"},
    "kycklinglårfilé": {"meat", "frozen"},
    "kyckling": {"meat", "frozen"},
    "köttfärs": {"meat", "frozen"},
    "blandfärs": {"meat", "frozen"},
    "fläskfilé": {"meat", "frozen"},
    "fläskkarré": {"meat", "frozen"},
    "bacon": {"meat"},
    "korv": {"meat", "frozen"},
    "falukorv": {"meat"},
    "skinka": {"meat", "deli"},
    "biff": {"meat", "frozen"},
    "högrev": {"meat", "frozen"},
    "lammfärs": {"meat", "frozen"},
    # --- fish
    "lax": {"fish", "frozen"},
    "laxfilé": {"fish", "frozen"},
    "torsk": {"fish", "frozen"},
    "torskfilé": {"fish", "frozen"},
    "räkor": {"fish", "frozen"},
    "fiskfilé": {"fish", "frozen"},
    # --- produce
    "lök": {"produce"},
    "gul lök": {"produce"},
    "rödlök": {"produce"},
    "vitlök": {"produce"},
    "potatis": {"produce", "frozen"},
    "morot": {"produce"},
    "morötter": {"produce"},
    "paprika": {"produce"},
    # Grönsallad kommer från grönsakshyllan - aldrig färdigrätten
    # (potatissallad i charken) som bara SLUTAR på ordet.
    "sallad": {"produce"},
    "isberg": {"produce"},
    "isbergssallad": {"produce"},
    "romansallad": {"produce"},
    "tomat": {"produce"},
    "tomater": {"produce"},
    # Soltorkade tomater är en skafferivara (burk/ask hos delikatesserna) -
    # utan egen post ärvde de ordet "tomater" och krävde frukt & grönt,
    # vilket avvisade varenda äkta produkt hos City Gross.
    "soltorkade tomater": {"pantry", "deli"},
    "gurka": {"produce"},
    "citron": {"produce"},
    "lime": {"produce"},
    "broccoli": {"produce", "frozen"},
    "blomkål": {"produce", "frozen"},
    "squash": {"produce"},
    "zucchini": {"produce"},
    "champinjoner": {"produce"},
    "spenat": {"produce", "frozen"},
    "salladslök": {"produce"},
    "purjolök": {"produce"},
    "ingefära": {"produce"},
    "avokado": {"produce"},
    "äpple": {"produce"},
    "banan": {"produce"},
    "majs": {"produce", "pantry", "frozen"},
    "ärtor": {"produce", "frozen", "pantry"},
    # --- pantry
    "ris": {"pantry"},
    "pasta": {"pantry"},
    "spaghetti": {"pantry"},
    "makaroner": {"pantry"},
    "nudlar": {"pantry"},
    "couscous": {"pantry"},
    "bulgur": {"pantry"},
    "matvete": {"pantry"},
    "quinoa": {"pantry"},
    "linser": {"pantry"},
    "kikärtor": {"pantry"},
    "svarta bönor": {"pantry"},
    "kidneybönor": {"pantry"},
    "krossade tomater": {"pantry"},
    "tomatpuré": {"pantry"},
    "kokosmjölk": {"pantry"},
    "buljong": {"pantry"},
    "mjöl": {"pantry"},
    "vetemjöl": {"pantry"},
    "socker": {"pantry"},
    "olja": {"pantry"},
    "olivolja": {"pantry"},
    "rapsolja": {"pantry"},
    "vinäger": {"pantry"},
    "soja": {"pantry"},
    "currypasta": {"pantry"},
    "havregryn": {"pantry"},
    # --- bread
    "bröd": {"bread"},
    "tortilla": {"bread", "pantry"},
    # --- vegetarian
    # Tofu står hos flera kedjor i asiatiska skafferihyllan eller mejerikylen.
    "tofu": {"vegetarian", "pantry", "dairy"},
    # TORRA KRYDDOR bor i skafferiet. Utan avdelningskrav vann produkter som
    # bara SMAKAR av kryddan: "Kanel Veteknäcke Runt" (Bröd & Kakor)
    # prissatte ingrediensen kanel i produktion. Frysta örter är en annan
    # sak (persilja/dill har redan sina regler) - det här är burkkryddorna.
    "kanel": {"pantry"},
    "kardemumma": {"pantry"},
    "muskot": {"pantry"},
    "muskotnöt": {"pantry"},
    "nejlikor": {"pantry"},
    "spiskummin": {"pantry"},
    "gurkmeja": {"pantry"},
    "chilipulver": {"pantry"},
    "kummin": {"pantry"},
    "curry": {"pantry"},
    # Rostad lök är en skafferiburk, inte färsk lök - suffixet gissar annars
    # grönsakshyllan och kryddhyllans burk avvisas.
    "rostad lök": {"pantry", "produce"},
    "quorn": {"vegetarian", "frozen"},
}


def _keyword_in_path(keyword: str, folded_path: str) -> bool:
    """Whole-word match of a department keyword inside a folded category path.

    A plain `in` test is not safe here: Swedish compounds put the head last,
    so "skaldjur" ends with "djur" and "risdryck" ends with "dryck". Matching
    by substring therefore filed shellfish under pet food and rice drink
    under beverages. Word boundaries mirror the grammar - "skaldjur" is not
    "djur", it is its own word."""
    return re.search(rf"\b{re.escape(keyword)}\b", folded_path) is not None


# Staples where the DEPARTMENT is too coarse to be useful. "Skafferi" holds
# rice, pasta, tinned asparagus, baking supplies and marinades alike, so
# allowing the whole department let real wrong matches through against live
# data: "Ris" -> "Sparris i Bitar" (tinned vegetables), "Pasta" ->
# "Dadelpasta" (date paste, in baking supplies). Both end with the
# ingredient word, so the Swedish compound-head rule accepts them and only
# the aisle can tell them apart.
#
# The chains do carry a specific aisle for each of these ("Skafferi > Pasta,
# ris & matgryn > Ris"), so requiring the aisle to NAME the ingredient is a
# real signal rather than another hand-written exception.
INGREDIENT_CATEGORY_KEYWORDS = {
    "ris": ["ris"],
    "pasta": ["pasta", "spaghetti", "makaroner", "nudlar"],
    "spaghetti": ["pasta", "spaghetti"],
    "makaroner": ["pasta", "makaroner"],
    "nudlar": ["pasta", "nudlar", "asien"],
}


# Words meaning "this meat has been minced, formed, breaded or cured". A
# recipe asking for a steak must not be priced against a patty: "Pannbiff"
# ends with "biff", so Swedish compound-head matching accepts it, and the
# result is a confidently wrong price for a different product entirely.
#
# Found by pricing the real recipe bank against real Willys data - 7 of 22
# matches for "Biff" were wrong, in exactly these two classes.
PROCESSED_MEAT_FORMS = [
    "pannbiff", "farsbiff", "burgare", "bulle", "nugget", "panerad",
    "schnitzel", "sylta", "pastej", "kebab", "fars", "formad", "krossad",
    # Found in the cross-store audit: a whole cut must not become the FAT
    # CAP of one, strips of one, or a different cut entirely. "Biff"
    # simultaneously priced as "Biff med Kappa" (Willys), "Rostbiff i Bit"
    # (Hemköp) and "Grillbiff av Skinka" - PORK - (City Gross): three shops,
    # three different raw materials, one "comparison".
    "kappa", "strimlad", "strimlor", "grillbiff", "rulle",
]

# Ingredients that mean a WHOLE piece of meat or fish. These are the ones a
# processed form can impersonate; a recipe asking for "köttfärs" obviously
# may match minced meat, so it is deliberately not in here.
WHOLE_CUT_INGREDIENTS = {
    "biff", "ryggbiff", "lovbiff", "entrecote", "oxfile", "hogrev",
    "fransyska", "rostbiff", "flaskfile", "flaskkarre", "kotlett", "karre",
    "kycklingfile", "kycklinglarfile", "kycklingbrost", "laxfile", "lax",
    "torskfile", "torsk", "fiskfile", "skinkstek", "lammstek", "kalvfile",
}

# Departments a RAW cut must not come from, on top of the universal ones.
# Cold cuts and ready meals both contain the word, neither is the raw
# ingredient a recipe asks you to cook.
WHOLE_CUT_FORBIDDEN_DEPARTMENTS = {"coldcuts", "readymeal"}


# What a recipe calls something and what the shelf calls it are often two
# different Swedish words for the same thing. A recipe says "Köttfärs"; the
# shelf says "Blandfärs" and "Nötfärs". Neither is wrong, and no amount of
# clever string matching bridges them - it is vocabulary, so it belongs in
# data.
#
# Every alias is matched with the FULL rule set (head position, department,
# processed-form and exclusion rules), so this can only find products the
# matcher would already have accepted under a different name. It widens
# coverage without loosening precision.
#
# Derived from the real misses: six ingredients accounted for all 29 unmatched
# items across the whole recipe bank.
INGREDIENT_ALIASES = {
    "köttfärs": ["blandfärs", "nötfärs"],
    "blandfärs": ["köttfärs", "nötfärs"],
    "soja": ["sojasås"],
    "fryst torsk": ["torskfilé", "torsk"],
    "torsk": ["torskfilé"],
    "lax": ["laxfilé"],
    # "kycklinglår" (ben-i) borttagen: lårfilé är benfri, låret är det inte.
    "kycklinglårfilé": ["kyckling lårfilé", "lårfilé"],
    "kycklingfilé": ["kyckling bröstfilé"],
    "wokgrönsaker": ["wokmix", "wokblandning", "grönsaksblandning"],
    "räkor": ["handskalade räkor"],
    "crème fraiche": ["creme fraiche"],
    "riven ost": ["gratängost", "riven hushållsost"],
    # vispgrädde->grädde borttagen: den släppte in matgrädde 13% som "grädde".
    "matlagningsgrädde": ["matgrädde", "grädde"],
    "tomatpuré": ["tomatpure"],
    "krossade tomater": ["tomater krossade", "krossad tomat"],
    "kikärtor": ["kikärter"],
    "röda linser": ["linser"],
    "svarta bönor": ["bönor svarta"],
    # Generic pantry words almost never appear in product NAMES - ordinary
    # pasta is sold as "Spaghetti" or "Penne", never as "Pasta". Without
    # these, "Pasta" matched exactly one product at Willys: organic chickpea
    # pasta at 118 kr/kg, and a week's realistic 15 kr bag priced as 75 kr.
    # The aliases point at the everyday forms so the cheapest REAL option
    # competes. Each alias still passes the same category guards.
    "pasta": ["spaghetti", "makaroner", "penne", "fusilli", "tagliatelle", "farfalle"],
    "ris": ["jasminris", "basmatiris", "långkornigt ris", "grötris"],
    "matvete": ["vete kärnor", "vetekärnor"],
    "potatis": ["potatis fast", "potatis mjölig"],
    "tomater": ["tomat", "kvisttomater"],
    "körsbärstomater": ["cocktailtomater", "körsbärstomat"],
    "sallad": ["isbergssallad", "romansallad", "isberg", "sallad isberg"],
    # Butikerna säljer isbergssallad som "Isberg Klass 1" (strimlad påse)
    # och HUVUDET som "Sallad Isberg Klass 1" - sammansättningen finns inte
    # i produktnamnen, så båda handelsformerna behöver alias. Billigaste
    # exakta vinner sedan som vanligt (huvudet, inte fyra påsar). Frisé är
    # en annan sallad och stoppas av regeln nedan.
    "isbergssallad": ["isberg", "sallad isberg"],
    # Butikernas handelsnamn för fröna är "kärnor" (skalade frön) - samma
    # råvara, annat ord. Utan aliasen stod City Gross utan pris trots fyra
    # äkta produkter på hyllan.
    "solrosfrön": ["solroskärnor"],
    "pumpafrön": ["pumpakärnor"],
    # Naan säljs under sitt engelska namn ("Naan Bread Original").
    "naanbröd": ["naan"],
    "lök": ["gul lök"],
    "morötter": ["morot"],
    "vitlök": ["vitlok"],
    "champinjoner": ["champinjon"],
    "paprika": ["paprika röd", "röd paprika"],
    "grädde": ["vispgrädde", "matlagningsgrädde"],
    "yoghurt": ["naturell yoghurt", "yoghurt naturell"],
    # Samma mönster som yoghurt: ren kvarg heter "Naturell Kvarg" i hyllan
    # och leder därmed med beskrivningen, inte varan. Smaksatta varianter
    # (Päron Kvarg, Fruktkvarg) avvisas fortfarande av huvudordsregeln.
    "kvarg": ["naturell kvarg", "kvarg naturell"],
    "fetaost": ["feta"],
    "mozzarella": ["mozzarella färsk"],
    "bacon": ["bacon skivat"],
    "fläskkarré": ["karré"],
    "högrev": ["högrev benfri"],
    "buljong": ["buljongtärning"],
    "buljongtärning": ["buljong", "fond"],
    # Thai curry pastes are mostly labelled in English on Swedish shelves.
    "röd currypasta": ["currypasta", "red curry paste"],
    "grön currypasta": ["currypasta", "green curry paste"],
    "currypasta": ["red curry paste"],
    "gula ärtor": ["gula ärter", "ärter"],
    # Varumärkesformer: "Coca-Cola" leder med Coca, inte Cola.
    "cola": ["coca-cola", "pepsi"],
    # Samma vara under sitt italienska namn respektive sin vanligaste form -
    # identiteten ändras inte, bara ordet.
    "parmesan": ["parmigiano"],
    # Butikerna säljer varan som "Kebab Grillad"/"Klassisk Kebab" - ordet
    # kebabkött förekommer knappt i produktnamn.
    "kebabkött": ["kebab"],
    # Butikerna kallar kryddan "Taco Spice Mix"; tortillabröd-aliasen
    # fanns redan längre ned.
    "tacokrydda": ["taco spice mix", "taco spice"],
    "buljong": ["buljongtärning", "fond"],
    # Shelf singular/word-order forms found by probing the live catalogue.
    "rödlök": ["lök röd"],
    "kycklingklubbor": ["kycklingklubba", "kyckling klubba"],
    "sardellfilé": ["sardeller"],
    "tortillabröd": ["tortilla", "tortillas", "wraps"],
    "grönsaksbuljong": ["grönsaksbuljongtärning", "buljong grönsak"],
    "kycklingbuljong": ["kycklingbuljongtärning", "buljong kyckling"],
    "sidfläsk": ["rimmat sidfläsk"],
    "rimmat sidfläsk": ["sidfläsk rimmat", "sidfläsk"],
    "nötfärs": ["köttfärs"],
    "fläskfärs": ["färs fläsk"],
    "gröna ärtor": ["ärtor gröna", "frysta ärtor", "ärter"],
    "frysta ärtor": ["gröna ärtor", "ärter"],
    "majs": ["majskorn", "sockermajs"],
}

_FOLDED_ALIASES = None  # built after _fold, below


def _explain_chosen(product, ingredient: str) -> "MatchVerdict":
    """Förklaringen för en produkt som redan valts: ingrediensen själv,
    annars första alias som matchar - märkt med aliaset."""
    v = explain_match(product.name, ingredient, product.brand, product.category)
    if v.ok:
        return v
    for alias in aliases_for(ingredient):
        va = explain_match(product.name, alias, product.brand, product.category)
        if va.ok:
            return MatchVerdict(True, f"alias:{alias}/{va.rule}", va.detail, va.confidence)
    # P05c: samma märkning för registrets namn - raden säger vilket namn
    # som bar matchen, aldrig bara "ok".
    for alias in canonical_names_for(ingredient):
        va = explain_match(product.name, alias, product.brand, product.category)
        if va.ok:
            return MatchVerdict(True, f"kanonisk:{alias}/{va.rule}", va.detail, va.confidence)
    return v


def aliases_for(ingredient: str) -> list:
    """Alternative shelf names for an ingredient, primary name first."""
    return _FOLDED_ALIASES.get(_fold(ingredient), [])


def canonical_names_for(ingredient: str) -> list:
    """P05c: det kanoniska ingredienslagrets namn för ingrediensen -
    kanoniska namnet och dess kurerade alias (services/ingredients/
    kanoniska.json) - utöver INGREDIENT_ALIASES. "tomat" når därmed
    hyllans "Tomater", "feta" når "Fetaost", "soja" når "Sojasås".

    Ingen fuzzy-gissning: registret är en handskriven lista, och resolve()
    svarar None för allt det inte känner - då tillförs ingenting. Namnen
    som redan täcks (ingrediensen själv, INGREDIENT_ALIASES) hoppas över.
    Importen är lokal: services.ingredients importerar enhetsfamiljerna
    härifrån, så en modulimport vore cirkulär."""
    from services.ingredients import resolve as _resolve
    kanonisk = _resolve(ingredient)
    if kanonisk is None:
        return []
    known = {_fold(ingredient)} | {_fold(a) for a in aliases_for(ingredient)}
    out = []
    for name in (kanonisk.namn, *kanonisk.alias):
        folded = _fold(name)
        if folded in known:
            continue
        known.add(folded)
        out.append(name)
    return out


def is_whole_cut(ingredient: str) -> bool:
    folded = _fold(ingredient)
    if folded in WHOLE_CUT_INGREDIENTS:
        return True
    # "Biff" inside "Biff Strimlad" and similar multi-word shopping lines.
    return any(word in WHOLE_CUT_INGREDIENTS for word in _words(ingredient))


def departments_for_category(category):
    """Which department(s) a category path belongs to.

    Returns an empty set for a product with no category - which is NOT a
    rejection, it just means category data cannot help here (ICA exposes no
    usable tree, and rows collected by term search predate category
    browsing). Those fall back to name matching alone."""
    if not category:
        return set()
    folded = _fold(category)
    return {department for department, keywords in DEPARTMENT_KEYWORDS.items()
            if any(_keyword_in_path(keyword, folded) for keyword in keywords)}


def allowed_departments_for(ingredient: str) -> set:
    """Which departments this ingredient may come from.

    A shopping line can name more than one thing ("Lök & vitlök" is one line
    covering two vegetables). When the whole line has no entry of its own,
    the union of its known words is used - which is how that line stopped
    matching "Vitlök Marinad" in the Skafferi aisle. If none of the words are
    known the ingredient stays unconstrained, so this can only ever tighten."""
    folded = _fold(ingredient)
    exact = _FOLDED_INGREDIENT_DEPARTMENTS.get(folded)
    if exact:
        return set(exact)
    departments = set()
    for word in _words(ingredient):
        known = _FOLDED_INGREDIENT_DEPARTMENTS.get(word)
        if known:
            departments |= set(known)
    return departments


# TORRA KRYDDOR - de varor där "30 ml ryms alltid i 15 g" faktiskt håller.
#
# Listan är avsiktligt kort och explicit. Att härleda den ur
# INGREDIENT_DEPARTMENTS {"pantry"} vore frestande men fel: skafferiet
# rymmer också honung, sirap, olja och tomatpuré - alltså precis de täta
# varor regeln inte får gälla. En krydda som saknas här blir osäker, inte
# felprissatt, och det är rätt håll att fela åt.
DRY_SPICES = frozenset({
    "kanel", "kardemumma", "muskot", "muskotnöt", "nejlikor", "spiskummin",
    "gurkmeja", "chilipulver", "kummin", "curry", "paprikapulver", "oregano",
    "timjan", "basilika", "rosmarin", "salvia", "dragon", "mejram",
    "lagerblad", "ingefära malen", "vitpeppar", "svartpeppar", "cayennepeppar",
})


def is_dry_spice(ingredient) -> bool:
    """Är ingrediensen en torr krydda som ryms i regeln ovan?

    Matchar på hela ord i namnet, inte delsträng: "kanelbulle" innehåller
    "kanel" men är inte en krydda, och "salt" får aldrig matcha "saltgurka".
    """
    ord_i_namn = set(re.findall(r"[a-zåäöé]+", str(ingredient or "").lower()))
    if not ord_i_namn:
        return False
    for krydda in DRY_SPICES:
        delar = krydda.split()
        if all(del_ in ord_i_namn for del_ in delar):
            return True
    return False


def category_allows_ingredient(category, ingredient) -> bool:
    """Whether a product in this category can be this ingredient at all.

    Four outcomes, in order:
      1. No category on the product -> True (undecidable, defer to the name).
      2. The category is a department no ingredient comes from (pet food,
         baby food, sweets, non-food) -> False, for every ingredient.
      3. The ingredient names a specific aisle (staples like rice and pasta,
         where the department is too coarse) -> the category path must name
         it too.
      4. The ingredient has an allowed-department list -> the product's
         departments must intersect it.
    An ingredient with neither is unconstrained beyond rule 2."""
    departments = departments_for_category(category)
    if not departments:
        return True
    vetoed = NEVER_INGREDIENT_DEPARTMENTS
    if _fold(ingredient) in SNACK_AISLE_INGREDIENTS:
        vetoed = vetoed - {"confectionery"}
    if departments & vetoed:
        return False
    # Sliced ham belongs on bread; a recipe frying a steak must not be
    # priced against the cold-cuts aisle.
    if is_whole_cut(ingredient) and (departments & WHOLE_CUT_FORBIDDEN_DEPARTMENTS):
        return False

    required_aisle = _FOLDED_CATEGORY_KEYWORDS.get(_fold(ingredient))
    if required_aisle:
        folded_path = _fold(category)
        if not any(_keyword_in_path(_fold(keyword), folded_path) for keyword in required_aisle):
            return False

    allowed = allowed_departments_for(ingredient)
    if not allowed:
        return True
    return bool(departments & allowed)


# Ingredients whose name legitimately appears inside products that are NOT
# that ingredient. Verified against real Swedish grocery data - the classic
# failure is matching a cut of meat against a sausage or a ready meal.
#   require: at least one of these words must also be present
#   exclude: any of these words disqualifies the product outright
INGREDIENT_RULES = {
    "kycklingfilé": {"exclude": ["korv", "bacon", "pastej", "sås", "buljong", "krydda", "nugget", "pannbiff", "färs"]},
    "köttfärs": {"exclude": ["sås", "färdig", "buljong", "krydda", "pastej", "biff"]},
    "fläskfilé": {"exclude": ["korv", "pastej", "sås", "krydda", "bacon"]},
    "laxfilé": {"exclude": ["pastej", "sås", "krydda", "soppa", "rom", "gravad", "rökt"]},
    "citron": {"exclude": ["saft", "juice", "dryck", "kräm", "godis", "läsk", "peppar", "gräs", "melis", "syra", "levain", "bröd", "kaka", "paj", "sorbet", "yoghurt"]},
    "äpple": {"exclude": ["yoghurt", "juice", "must", "mos", "dryck", "paj", "kräm", "torkad"]},
    "paprika": {"exclude": ["pulver", "krydda", "chips", "sås", "flingor", "pasta"]},
    "ris": {"require": ["ris"], "exclude": ["risotto", "grynsallad", "chips", "kaka", "risgryn", "gröt", "risifrutti", "hund", "katt", "active", "foder"]},
    "majs": {"exclude": ["stärkelse", "mjöl", "olja", "chips", "flingor", "sirap"]},
    "smör": {"exclude": ["gräs", "kaka", "deg", "kräm", "jordnöts", "smördeg", "popcorn", "micropop", "sås", "kniv", "form", "papper", "mess"]},
    "grädde": {"exclude": ["glass", "kaka", "bakelse", "tårta", "vaniljsås", "sås", "pulver", "havre", "soja", "kokos", "ärt", "vegansk"]},
    # 3-letter ingredients collide in head position too - these are the
    # collisions seen in real Willys/Hemköp data, not hypothetical ones.
    # "lägg" stoppar fläsklägg/grislägg/skinklägg - Coops "Fläsklägg Rimmad"
    # prissatte ingrediensen ägg via sammansättningssuffixet (fläskLÄGG
    # slutar på -ägg). Styckdetaljen är inte ett ägg.
    "ägg": {"exclude": ["choklad", "godis", "påsk", "nudel", "kaka", "lägg"]},
    # Mjölk är komjölk från mejerihyllan. Allt som bara SLUTAR på -mjölk men
    # är en annan råvara (get, växtdrycker, fil, choklad) får inte prissätta
    # den - "Getmjölk 1,7%" vann hos Coop innan regeln fanns.
    "mjölk": {"exclude": ["getmjölk", "filmjölk", "kokosmjölk", "havremjölk",
                          "sojamjölk", "mandelmjölk", "rismjölk", "chokladmjölk",
                          "torrmjölk", "kondenserad", "bröstmjölk"]},
    # Sötpotatis är en egen råvara, inte potatis.
    "potatis": {"exclude": ["sötpotatis"]},
    # ---- CANONICAL CONSTRAINTS (cross-store fairness) -----------------------
    # The same requirement is priced at every chain; these rules make sure a
    # chain can only answer with the SAME raw material. Brand and pack may
    # differ - the food may not. Each entry is a violation actually observed
    # in the cross-store audit 2026-09-01, not a hypothetical.
    #
    # Vispgrädde must whip: 13% matgrädde cannot. Both directions locked.
    "vispgrädde": {"exclude": ["matlagnings", "matgrädde", "kaffe", "havre", "soja", "mellan"]},
    "matlagningsgrädde": {"exclude": ["visp", "kaffe", "havre", "soja", "kokos", "ärt", "vegansk"]},
    # Lårfilé is boneless; "Kycklinglår" and "klubba" are not the same cut.
    # (Also enforced via the alias list: the bone-in aliases are gone.)
    "kycklinglårfilé": {"require": ["lårfilé"],
                        "exclude": ["korv", "bacon", "pastej", "sås", "buljong", "krydda", "nugget", "färs", "klubba", "klubbor", "vinge"]},
    # A generic cooking yoghurt is naturell. Flavoured cups are a different
    # product: "Grekisk Yoghurt CITRON" priced as grekisk yoghurt at two of
    # three chains while the third got plain - incomparable.
    "yoghurt": {"exclude": ["vanilj", "citron", "jordgubb", "hallon", "blåbär", "päron", "honung", "mango", "smultron", "dryck", "drick", "müsli", "musli"]},
    "grekisk yoghurt": {"exclude": ["vanilj", "citron", "jordgubb", "hallon", "blåbär", "päron", "honung", "mango", "dryck", "drick", "müsli", "musli", "granola"]},
    # Fetaost is CHEESE. "Feta Tomat Lätt Crème Fraiche" is a cooking sauce
    # that happens to lead with the word - every chain picked it.
    "fetaost": {"exclude": ["fraiche", "röra", "dressing", "dipp", "sås", "paj", "creme"]},
    "feta": {"exclude": ["fraiche", "röra", "dressing", "dipp", "sås", "paj", "creme"]},
    # Generic pasta requirements mean ordinary wheat pasta. Corn/gluten-free/
    # legume pasta is a legitimate product and an illegitimate SUBSTITUTE -
    # if the recipe wants it, the recipe says so.
    # ...och pastor som är PASTOR (kryddpasta, currypasta) är smaksättare,
    # inte pastan i grytan - Lidls "Kryddpasta" prissatte middagens penne.
    "pasta": {"exclude": ["majs", "glutenfri", "kikärt", "lins", "bön", "proteinpasta",
                          "kryddpasta", "currypasta", "tomatpasta", "misopasta",
                          "chilipasta", "mandelpasta", "sesampasta", "vitlökspasta",
                          "fiskpasta", "räkpasta"]},
    "spaghetti": {"exclude": ["majs", "glutenfri", "kikärt", "lins", "bön"]},
    "makaroner": {"exclude": ["majs", "glutenfri", "kikärt", "lins", "bön"]},
    # A recipe that wants light dairy says "lätt". Generic crème fraiche is
    # the standard product; one chain answering with Lätt 13% against
    # another's 32% compares two different foods.
    "crème fraiche": {"exclude": ["lätt", "light"]},
    # Lök är lök - purjolök är en annan grönsak som råkar sluta på ordet.
    # Hemköp prissatte "Lök" som Purjolök medan grannkedjan tog gul lök.
    "lök": {"exclude": ["purjo", "sallads", "gräslök", "ringar", "pulver", "friterad", "picklad"]},
    # "Honung Grillkrydda" är en kryddblandning, "Honung Glazer" en glaze -
    # inte honung. Två av tre kedjor svarade med fel vara.
    "honung": {"exclude": ["krydda", "glaze", "glazer", "senap", "marinad", "dressing", "sås", "yoghurt", "rostad"]},
    # Kryddan är kryddan - aldrig bakverket som smakar av den. Kanel mot
    # "Kanel Veteknäcke" var produktionsfelet; kardemumma mot bullar är
    # samma fälla.
    "kanel": {"exclude": ["knäcke", "bröd", "bulle", "bullar", "kaka", "kakor", "skorpa", "skorpor", "müsli", "musli", "gröt", "te", "snäcka", "snäckor", "längd"]},
    "kardemumma": {"exclude": ["knäcke", "bröd", "bulle", "bullar", "kaka", "kakor", "skorpa", "längd", "te", "vetekrans"]},
    # Frisé är en annan sallad än isberg - "Isberg Frisé Klass 1" får inte
    # prissätta isbergssallad via isberg-aliaset. Regeln ärvs av aliaset.
    "isbergssallad": {"exclude": ["frise", "frisé"]},
    # ...och samma regel på aliasnamnet, så även en direkt kontroll under
    # "isberg" avvisar frisén - inte bara motorns arvsväg.
    "isberg": {"exclude": ["frise", "frisé"]},
    # "Sallad" i ett recept är grönsallad. Sammansättningsregeln (huvudet
    # sist) gör att färdiga rätter som SLUTAR på -sallad annars matchar:
    # "Potatissallad Original" prissatte grönsallad. Färdigsalladerna ut.
    "sallad": {"exclude": ["potatissallad", "pastasallad", "rissallad",
                           "couscoussallad", "bulgursallad", "kycklingsallad",
                           "raksallad", "räksallad", "skagen", "tonfisksallad",
                           "fruktsallad", "melonsallad", "vitkalssallad",
                           "vitkålssallad", "rodkalssallad", "rödkålssallad",
                           "morotssallad", "pizzasallad", "bonsallad",
                           "bönsallad", "quinoasallad", "matvetesallad",
                           "dressing", "sås", "frise", "frisé"]},
    # "Dill Gräslök Majskakor" är riskakor. Örten är örten.
    "dill": {"exclude": ["majskakor", "kaka", "kakor", "chips", "sås", "dressing", "dipp", "sill", "lax"]},
    "gräslök": {"exclude": ["majskakor", "kaka", "kakor", "chips", "sås", "dressing", "färskost"]},
    "persilja": {"exclude": ["sås", "smör", "dressing"]},
    # Räkor i recept är färska/frysta skalräkor - inte konserv i lake.
    "räkor": {"exclude": ["lake", "konserv", "ost", "röra", "sallad", "smörgås"]},
    # Kaffe är kaffe - inte havredryck som slutar på ordet ("Ikaffe
    # Barista"), inte kaffebröd, inte kaffegrädde.
    "kaffe": {"exclude": ["ikaffe", "iskaffe", "dryck", "grädde", "bröd", "kaka", "filter", "likör", "glass", "iste"]},
    # "Cola" matchade Ruccola och "Läsk" matchade Fläsk Luncheon - svenska
    # suffixsammansättningar åt andra hållet. Extraprodukter går genom samma
    # matchare, så även dryckerna behöver kanoniska krav.
    "cola": {"exclude": ["ruccola", "rucola", "sallad", "choklad", "godis", "mix", "koncentrat", "sodastream", "sirap"]},
    "läsk": {"exclude": ["fläsk", "sidfläsk", "luncheon"]},
    # Generisk "Ost" är en bit ost - inte marinerade salladsostkuber.
    # Generisk "Ost" i ett recept är hård ost i bit eller riven - annars
    # vinner billigaste tub (Baconost, Räkost, Mjukost) varje gång.
    "ost": {"require": ["riven", "block", "bit", "hushållsost", "herrgård", "prästost", "grevé", "cheddar", "gouda", "gratängost"],
            "exclude": ["ostbågar", "ostkaka", "dessert", "chips", "snacks", "frasrost", "rostat", "knäcke", "skorpa", "vallmo", "bröd", "kex", "levain", "rost", "salladsost", "grillost", "stekost", "halloumi", "mjukost", "färskost", "smältost", "cream", "räkost", "tärnad", "kaviar", "feta", "mozzarella", "i olja", "gratinerad", "sås"]},
    # Biff = a beef steak cut. Not roast beef, not the fat-cap trim, not a
    # grill patty, and never another animal.
    "biff": {"exclude": ["rostbiff", "skinka", "fläsk", "kyckling", "kalkon", "vego", "vegansk", "sallad"]},
    # Rostbiff är STEKEN, inte delikatessdisken. "Rostbiff i Skivor Sverige"
    # ligger på ~673 kr/kg mot styckens ~150, och avdelningsspärren räddar
    # inte: kategorin mappar till meat, inte coldcuts, så
    # WHOLE_CUT_FORBIDDEN_DEPARTMENTS släpper igenom den. 400 g blev 2 paket
    # och 538 kr för en ingrediensrad i en husmansrätt.
    "rostbiff": {"exclude": ["skivor", "deliskivor", "i skivor"]},
    # "Tortilla med/utan Lök" är spansk potatisomelett (färdigrätt) och
    # tortillachips är snacks - brödet är brödet.
    "tortillabröd": {"exclude": ["chips", "med lök", "utan lök", "dipp", "corn"]},
    # Bacon är fläsk. Kalkonbacon ligger i samma köttavdelning och vegobacon
    # bredvid - avdelningsspärren hjälper inte, bara namnregeln.
    "bacon": {"exclude": ["kalkon", "vego", "vegansk", "veggie", "tofu", "chips", "snacks", "smak", "krydda", "ost", "dressing"]},
    # Avslöjade av estimat-nedbrytningen: sås är inte kött, pulversoppa är
    # inte sparris, och crème fraiche-röror är varken dragon eller parmesan.
    "kebabkött": {"exclude": ["sås", "dressing", "krydda", "bröd", "pizza"]},
    "sparris": {"exclude": ["soppa", "pulver", "koppen", "kräm"]},
    "chili": {"exclude": ["pizza", "mayo", "majonnäs", "sås", "cheese", "krydda", "kryddmix", "mix", "flakes", "pulver", "nötter", "carne", "gryta", "soppa"]},
    "dragon": {"exclude": ["fraiche", "creme", "senap", "sås", "dressing"]},
    "parmesan": {"exclude": ["fraiche", "creme", "dressing", "sås", "chips"]},
    "halloumi": {"exclude": ["panerad", "sticks", "snacks", "burgare", "krydda"]},
}

# Same rules keyed by their folded name, so lookups by an accent-stripped
# ingredient actually find them (see product_matches_ingredient).
_FOLDED_RULES = None  # built below, after _fold is defined

# Words that disqualify a product for ANY ingredient - a prepared meal or a
# flavouring is never the raw ingredient a recipe asks for.
UNIVERSAL_EXCLUDE = [
    "smaksatt med", "smak av", "chips", "godis", "glass", "läsk", "energidryck",
    # Baby food and pet food both lead with the ingredient word ("Ris & Kyckling
    # Curry Från 6 Månader", "Fullkornspasta Kyckling Från 1-3 År", "Mini Small
    # Kyckling Ris Active"), so they pass every name-shape rule - but they are
    # never the raw ingredient a dinner recipe is asking for. Found in a real
    # run against 800 live Willys products.
    "månader", "1-3 år", "från 1 år", "barnmat", "välling", "modersmjölk",
    "hundfoder", "kattfoder", " hund", " katt", "active tor",
]

# Units we can convert between when comparing "how much the recipe needs"
# against "how much is in a package". Anything outside this stays uncompared
# rather than being guessed at.
_MASS = {"g": 1.0, "gram": 1.0, "hg": 100.0, "kg": 1000.0}
_VOLUME = {"ml": 1.0, "cl": 10.0, "dl": 100.0, "l": 1000.0, "liter": 1000.0, "ltr": 1000.0,
           # Kökets vardagsmått. Utan dessa blev varje msk-rad ett gissat
           # "1 paket" som räknades som säkert pris i täckningen.
           "msk": 15.0, "tsk": 5.0, "krm": 1.0}


@lru_cache(maxsize=65536)
def _fold(text: str) -> str:
    """Lowercase and strip accents, so 'Kycklingfilé' and 'kycklingfile'
    compare equal without any fuzzy distance measure."""
    if not text:
        return ""
    lowered = str(text).lower().strip()
    return "".join(c for c in unicodedata.normalize("NFD", lowered) if unicodedata.category(c) != "Mn")


@lru_cache(maxsize=65536)
def _words(text: str) -> frozenset:
    """Cached because the same product name is folded once per ingredient -
    ~40 candidates x 22 ingredients x 4 chains means the same handful of
    strings are re-split thousands of times per week.

    A frozenset, not a set: an lru_cache hands the SAME object to every
    caller, and one of them mutating it would corrupt every later lookup."""
    return frozenset(re.findall(r"[a-z0-9]+", _fold(text)))


_FOLDED_RULES = {_fold(key): value for key, value in INGREDIENT_RULES.items()}
# Same folding reason as _FOLDED_RULES: nearly every key here contains
# a/a/o, so an unfolded lookup would find almost none of them.
_FOLDED_INGREDIENT_DEPARTMENTS = {_fold(key): value for key, value in INGREDIENT_DEPARTMENTS.items()}
_FOLDED_ALIASES = {_fold(key): value for key, value in INGREDIENT_ALIASES.items()}
_FOLDED_CATEGORY_KEYWORDS = {_fold(key): value for key, value in INGREDIENT_CATEGORY_KEYWORDS.items()}


# Mejerifamiljen där 1 g = 1 ml är KÖKSSTANDARD (densitet 0,96-1,04):
# recept i dl mot burkar märkta i gram (crème fraiche 2 dl mot 200 g) är
# exakt samma mängd. En beslutad lista - inget annat får korsa familjer.
DAIRY_DENSITY_ONE = {
    "gradde", "vispgradde", "matlagningsgradde", "creme fraiche", "creme",
    "graddfil", "filmjolk", "yoghurt", "grekisk yoghurt", "mjolk", "kvarg",
    "kesella", "keso",
    # Släta såser med vattendensitet - msk-recept mot gramflaskor.
    "ketchup", "senap", "majonnas", "chilisas", "sriracha", "sweet chili",
    "bbq-sas", "hp-sas",
}


def dairy_gram_ml_equivalent(ingredient: str) -> bool:
    folded = _fold(ingredient)
    return any(folded == name or folded.endswith(name) for name in DAIRY_DENSITY_ONE)


# UPPMÄTT VOLYMVIKT för tomatketchup.
#
# KÄLLA, exakt: Livsmedelsverkets PM 2024 "Volymvikter,
# viktförändringsfaktorer och avfall", tabell 10 på sidan 16, rubricerad
# "Vikter (gram) för olika enheter av majonnässallader, röror och andra
# tillbehör". Radens livsmedelsbeskrivning är "Tomatketchup" (engelska
# utgåvan, sidan 35: "Tomato ketchup"). Referens 1 i rapportens
# referenslista = "Volymviktsförsök utförda på Livsmedelsverket 2022-23",
# alltså myndighetens egen mätning, inte ett citat ur annan litteratur.
# https://www.livsmedelsverket.se/globalassets/publikationsdatabas/pm/2024/pm-2024-volymvikter-viktforandringsfaktorer-och-avfall.pdf
#
# UPPMÄTTA VÄRDEN:  tsk 6 g (n=20)   msk 18 g (n=20)   dl: INTE UPPMÄTT
#
# INGA MOTSTRIDIGA VÄGAR. Med _VOLUME:s mått (tsk 5 ml, msk 15 ml) ger båda
# mätningarna samma tal: 6/5 = 1,20 och 18/15 = 1,20. Ett msk-recept och ett
# tsk-recept får därför exakt samma vikt per mängd, och 1 msk = 3 tsk går
# ihop (18 = 3 x 6). Hade de två mätningarna pekat åt olika håll vore en
# enda densitet fel modell - då hade vikten per enhet behövt lagras var för
# sig. Det gör de inte för ketchup.
#
# DL ÄR EN EXTRAPOLERING, inte en mätning. Källan lämnar dl-kolumnen tom.
# 1 dl blir 120 g genom samma densitet som de två mätta enheterna ger. Det
# är en rimlig grund men bär inte samma tyngd som raderna ovan, och det ska
# stå här och inte upptäckas av någon senare.
#
# VAD DEN HÄR SIFFRAN ÄR OCH INTE ÄR. Ett uppmätt genomsnitt över 20
# vägningar är en OMRÄKNINGSGRUND, inte ett löfte om att just den flaska
# kunden lyfter ur hyllan väger så. Den gör paketräkningen bättre grundad;
# den gör inte priset exakt. De två sakerna hålls isär: raden är
# exactPackaging=True därför att enheterna GÅR att räkna om, medan
# priskällan (VERIFIED_STORE_PRICE / referenspris) svarar för om priset
# stämmer.
#
# INTE MEJERIRADERNA. Samma PM har rader för crème fraiche, yoghurt,
# filmjölk och kvarg, och en annan tabell för mjöl och havregryn. De är inte
# inlagda: ett liknande namn i en tabell är inte en granskad produktmatchning
# (fetthalt, naturell/smaksatt). De ligger i docs/VOLYMVIKTER_ATT_GRANSKA.md.
#
# P06b: TOMATPURÉ, SIRAP OCH HONUNG ur Livsmedelsverkets VIKTTABELL.
#
# KÄLLA: Livsmedelsverket, "Texter i den tryckta vikttabellen" (vikttabellen
# uppdaterad senast 2001, gamla livsmedelskoder), kolumnerna g/mått och g/dl:
#   1138  Tomatpuré konserv, konc, 1 msk   18 g   120 g/dl
#   8003  Sirap ljus, 1 tsk                 7 g   140 g/dl
#   8004  Honung, 1 tsk                     7 g   140 g/dl
# Samma tabell har raden "1048 Tomatketchup, 1 msk 18 g, 120 g/dl" - exakt
# det PM 2024 mätte upp tjugo år senare (18 g/msk, n=20). Den överens-
# stämmelsen är skälet att den äldre tabellen får bära de här tre raderna.
#
# INGA MOTSTRIDIGA VÄGAR, samma prövning som för ketchup: 18/15 = 1,20 och
# 120/100 = 1,20; 7/5 = 1,40 och 140/100 = 1,40. Måttet och decilitern ger
# samma tal, så msk, tsk och dl går ihop.
#
# PRODUKTMATCHNINGEN. "Tomatpuré" i handeln är alltid koncentrerad (tub
# eller burk) - tabellradens vara. "Sirap" i receptbanken är ljus sirap;
# mörk sirap är samma sockerlösning och får samma tal - en mätning av just
# den mörka finns inte, och skillnaden kan inte flytta en förpackning vid
# receptens mängder (msk). Andra källor (USDA) väger en amerikansk matsked
# tomatpuré till 16 g (~1,08 g/ml); den svenska myndighetens tal på den
# svenska varan gäller här, och avvikelsen är dokumenterad, inte gömd.
#
# INTE currypasta och sambal oelek: ingen av Livsmedelsverkets tabeller
# väger dem. De får ingen siffra - se THICK_PASTES nedan för hur deras
# paketantal ändå kan vara säkert utan en densitet.
VERIFIED_DENSITY_G_PER_ML = {
    "ketchup": 1.20,
    "tomatpure": 1.20,
    "sirap": 1.40,
    "honung": 1.40,
}


def verified_density(ingredient: str) -> float | None:
    """Uppmätt densitet för varan, eller None när källan saknar den.

    Längsta träffen vinner: "grekisk yoghurt" ska inte falla tillbaka på
    "yoghurt", och "mjolk" får inte fånga "filmjolk"."""
    folded = _fold(ingredient)
    träffar = [(len(namn), täthet) for namn, täthet in VERIFIED_DENSITY_G_PER_ML.items()
               if folded == namn or folded.endswith(namn)]
    return max(träffar)[1] if träffar else None


# TJOCKA PASTOR UTAN UPPMÄTT DENSITET - currypasta och sambal oelek.
#
# Ingen av Livsmedelsverkets tabeller väger dem, och projektet hittar inte
# på densiteter. Men PAKETANTALET kan vara säkert utan en densitet: ingen
# matvara väger mer än 2 g/ml (de tyngsta i vikttabellen är sirap och honung
# på 1,40). Behöver receptet 15 ml och burken rymmer 100 g ryms mängden
# oavsett vad pastan faktiskt väger - 15 ml är högst 30 g. Antalet är då
# exakt 1, inte gissat, och raden får räknas som exakt på samma grund som
# de torra kryddorna: en ÖVRE GRÄNS, inte en uppskattning. Behöver receptet
# mer än gränsen ger (2 dl currypasta mot en 200 g-burk) förblir raden ett
# ärligt estimat. Listan är kort och explicit, som DRY_SPICES.
THICK_PASTES = frozenset({
    "currypasta", "rod currypasta", "gron currypasta", "gul currypasta",
    "sambal oelek",
})
PASTE_MAX_DENSITY_G_PER_ML = 2.0


def is_thick_paste(ingredient) -> bool:
    return _fold(ingredient) in THICK_PASTES


# Styckfamiljen: st, förp, p, pack, pk är samma räknesort - "Ägg 6p" mot
# receptets "3 st" är exakt jämförbart, inte ett estimat.
# P06a: paketorden är STYCKENHETER. "1 burk krossade tomater" betyder en
# köpbar enhet, inte en mängd - precis som "1 st". Mot en vara som mäts i
# gram eller ml vägrar convert_amount fortfarande (styck mot massa), så
# raden blir ett ärligt estimat; mot en vara som räknas i styck/förp blir
# den exakt. Inget antagande om storlek smygs in.
#
# INTE här, med flit: "klyfta" (eget mått, 5 g, KLYFTA_UNITS - 3 klyftor
# lästa som 3 knoppar gav 840 g vitlök på en vecka) och "skiva" (en skiva
# är en del av en vara, inte en vara; som styck hade den köpt ett bröd per
# skiva). En delenhet får aldrig bli en förpackning.
#
# Orden är vikta (påse -> pase, förpackning -> forpackning): tabellen
# jämförs mot _fold()-ade enheter.
COUNT_UNITS = frozenset({"st", "forp", "frp", "p", "pack", "pk", "styck",
                         "burk", "pase", "paket", "forpackning", "knippe", "bunt"})


def convert_amount(amount: float | None, from_unit: str | None, to_unit: str | None) -> float | None:
    """Converts between mass units, or between volume units. Returns None when
    the two units aren't comparable (e.g. 'st' vs 'g') rather than assuming a
    density - guessing there would silently produce a wrong package count."""
    if amount is None or not from_unit or not to_unit:
        return None
    source, target = _fold(from_unit), _fold(to_unit)
    if source in COUNT_UNITS and target in COUNT_UNITS:
        return float(amount)
    if source == target:
        return float(amount)
    for table in (_MASS, _VOLUME):
        if source in table and target in table:
            return float(amount) * table[source] / table[target]
    return None


def _assumed_pantry_unit(row_unit: str | None) -> str:
    """Enheten en skafferipost UTAN egen enhet antas stå i: radens egen
    familj, i basenhet. Det är den gamla modellen och den gäller fortfarande
    för det lokala skafferiet, där en post är ett antal utan enhet ("+1
    burk") - för en styckrad är den då exakt rätt, och för en gram- eller
    ml-rad drar den av försvinnande lite, alltså åt rätt håll."""
    folded = _fold(row_unit or "")
    if folded in _VOLUME:
        return "ml"
    return "g" if folded in _MASS else "st"


def pantry_entry(value) -> tuple[float, str | None]:
    """Läser EN skafferipost till (mängd, enhet). Enheten är None när posten
    inte bär någon.

    Två former är giltiga på tråden, och båda måste vara det: ett rent tal
    (det lokala skafferiet, och varje klient med gammal app.js i sin
    service worker-cache) och {"amount": 2, "unit": "kg"} (hushållet, som
    HAR en enhetskolumn i databasen). Den enheten kastades förut bort i
    frontend, och avdraget gissade sig då till radens basenhet: "Ris 2 kg
    hemma" mot en 500 g-rad drog av TVÅ GRAM.

    Skräp ger (0, None) - ett oläsbart värde får aldrig bli ett avdrag."""
    if isinstance(value, dict):
        raw_amount = value.get("amount", value.get("mangd"))
        raw_unit = value.get("unit", value.get("enhet"))
        unit = str(raw_unit).strip() if raw_unit not in (None, "") else None
    else:
        raw_amount, unit = value, None
    try:
        amount = float(raw_amount or 0)
    except (TypeError, ValueError):
        return 0.0, None
    if not math.isfinite(amount):
        return 0.0, None
    return amount, unit


# Size-texter som importen inte hann tolka ("CA 175G", "ca: 750g",
# "400/240g", "2x120g", "6pack", "15-p") - tolkas VID PRISSÄTTNING så att
# redan insamlad data läker utan omimport. Detta var estimatbergets rot:
# 2 051 av 4 614 auditrader saknade tolkad förpackning och föll till
# gissat antal, som fail-closed sedan (korrekt) höll utanför totalerna.
_SIZE_MASS_VOL_RE = re.compile(
    r"(?:(\d+(?:[.,]\d+)?)\s*[xX]\s*)?(\d+(?:[.,]\d+)?)\s*(kg|hg|g|l|dl|cl|ml)\b",
    re.IGNORECASE)
_SIZE_COUNT_RE = re.compile(r"(\d+)\s*[-]?\s*(?:pack|pk|p|st)\b", re.IGNORECASE)

# MULTIPACK. "450 g 2-pack" är två förpackningar om 450 g, alltså 900 g -
# inte 450. Mass/volymuttrycket lästes förr rakt av och returnerade direkt;
# _SIZE_COUNT_RE provades bara när strängen INTE bar någon massa alls. Så
# blev "Krossade Tomater 390 g 4-pack" 390 g, och en vecka som behövde
# 1 500 g fick fyra FYRPACK - sexton burkar för en rätt som behövde fyra,
# på en rad som ändå var märkt exactPackaging=True och därmed gick in i
# den "säkra" totalen och i Billigast-underlaget.
#
# ORDNINGEN BÄR BETYDELSEN, och därför läses bara ett EFTERFÖLJANDE antal:
#   "390 g 4-pack"     -> fyra burkar à 390 g       -> 1 560 g
#   "18-pack 750 g"    -> arton kakor som TILLSAMMANS väger 750 g -> 750 g
# Antalet före massan är ett styckantal inuti förpackningen och får aldrig
# multiplicera. "st" räknas inte heller som multipack ("Köttbullar 500 g
# 25 st" är 25 bullar i ett paket) - bara pack/pk/p, som dokumentet säger.
_MULTIPACK_AFTER_RE = re.compile(r"(\d+)\s*[-–]?\s*(?:pack|pk|p)\b", re.IGNORECASE)

# Fler än så här är inte ett konsumentmultipack utan ett feltolkat tal i en
# produkttext. Ett "1-pack" ändrar heller ingenting.
_MULTIPACK_MIN, _MULTIPACK_MAX = 2, 100


def _multipack_after(text: str, position: int) -> int | None:
    """Antal förpackningar angivet EFTER mass/volymuttrycket i samma sträng."""
    match = _MULTIPACK_AFTER_RE.search(text, position)
    if not match:
        return None
    try:
        count = int(match.group(1))
    except ValueError:
        return None
    return count if _MULTIPACK_MIN <= count <= _MULTIPACK_MAX else None


# Ett "2 st tomater"-recept mot en 200 g-förpackning behöver en VIKT per
# styck för att räknas exakt. Detta är kökets standardvikter (samma tabell
# som varje matkasseleverantör använder), en BESLUTAD regel - inte en
# per-produkt-gissning. Finns ingredienser inte här förblir st-mot-gram
# ett ärligt estimat.
STYCK_VIKT_G = {
    "tomat": 125, "tomater": 125, "gul lok": 150, "lok": 150, "rodlok": 120,
    "citron": 120, "lime": 70, "apelsin": 200, "apple": 180, "paron": 170,
    "banan": 120, "potatis": 90, "morot": 80, "morotter": 80, "palsternacka": 120,
    "paprika": 180, "gurka": 350, "zucchini": 300, "aubergine": 320,
    "avokado": 200, "vitlok": 70, "schalottenlok": 40, "chili": 15, "purjolok": 250,
    "agg": 60, "champinjon": 20, "broccoli": 350, "blomkal": 800,
    "sotpotatis": 250, "kalrot": 700, "fankal": 300,
    # Salladshuvuden, bröd och helfågel - kökets standardvikter.
    "romansallad": 300, "isbergssallad": 400, "vitkal": 1200, "spetskal": 800,
    "kyckling hel": 1400, "hel kyckling": 1400, "ananas": 1000,
    "tortilla": 40, "tortillabrod": 40, "hamburgerbrod": 60, "brod": 35, "brodskiva": 35,
    # Naan säljs i 260 g-påsar om två bröd - 130 g styck är hyllstandarden.
    "naan": 130, "naanbrod": 130,
    # "Bröd N st" i ett recept är SKIVOR (varma mackor, toast) - en skiva
    # väger ~35 g. Hela limpor anges i gram i recepten.
    "pitabrod": 75, "korvbrod": 30, "isterband": 75, "korv": 60, "prinskorv": 15, "baguette": 250, "tacokrydda": 28,
    # En ÖRTKRUKA eller ett knippe ger ~20 g användbar ört - det är måttet
    # recepten menar med "1 st dill".
    "dill": 20, "persilja": 20, "basilika": 20, "graslok": 20, "koriander": 20,
    "timjan": 10, "rosmarin": 10, "mynta": 20, "salvia": 10, "oregano": 10,
}


def styck_vikt_for(ingredient: str) -> float | None:
    return STYCK_VIKT_G.get(_fold(ingredient))


# EN KLYFTA ÄR INTE EN KNOPP. Receptbanken skrev "Vitlök 3 st" och menade
# tre KLYFTOR; motorn läste det som tre hela knoppar och räknade 3 × 70 =
# 210 g. En vecka med fem vitlöksrecept blev ~840 g vitlök - cirka 125 kr
# på en veckobudget som skulle varit 15, och en påse som ruttnar.
#
# Knoppen är kvar i STYCK_VIKT_G (70 g) därför att "1 st vitlök" ÄR en
# knopp - det är varan man lyfter ur hyllan. Klyftan är ett eget mått med
# en egen enhet, och receptbanken normaliserades till den (se
# backend/scripts/migrate_vitloksklyftor.py). Fem gram är kökets
# standardklyfta, samma tal varje matkasseleverantör räknar med.
KLYFTA_UNITS = frozenset({"klyfta", "klyftor"})

KLYFT_VIKT_G = {
    "vitlok": 5,
}


def klyft_vikt_for(ingredient: str) -> float | None:
    return KLYFT_VIKT_G.get(_fold(ingredient))


# Buljong säljs som tärningar (paket märkta i liter färdig buljong),
# pulver och flytande fond - recepten säger dl vatten eller st tärningar.
# Normaliseringen är svensk standard: EN tärning ger EN HALV liter.
BULJONG_FAMILY = {"buljong", "buljongtarning", "hansbuljong", "gronsaksbuljong",
                  "kycklingbuljong", "kottbuljong", "fiskbuljong", "svampbuljong", "fond"}
LITER_PER_BULJONGTARNING = 0.5


# Bakvarornas dl->gram enligt svensk kökstabell (varje recepthäfte bär
# samma siffror): 1 dl vetemjöl väger 60 g, strösocker 85 g, osv.
#
# Livsmedelsverkets PM 2024 har mätvärden som avviker (vetemjöl 56 g/dl,
# havregryn 39). De är INTE inlagda här: en tabellrad med liknande namn är
# inte en granskad produktmatchning, och "vetemjöl" i receptbanken kan vara
# en annan sil- eller siktningsgrad än den myndigheten vägde. Skillnaderna
# är samlade i docs/VOLYMVIKTER_ATT_GRANSKA.md för ett eget beslut.
BAKING_GRAMS_PER_DL = {
    "vetemjol": 60, "mjol": 60, "rågmjol": 55, "grahamsmjol": 55,
    "socker": 85, "strosocker": 85, "florsocker": 55, "farinsocker": 80,
    "strobrod": 40, "havregryn": 35, "kokos": 40, "kakao": 40,
    "potatismjol": 80, "majsstarkelse": 70, "mannagryn": 70, "kornmjol": 55,
}


def baking_grams(ingredient: str, amount: float, unit: str) -> float | None:
    per_dl = BAKING_GRAMS_PER_DL.get(_fold(ingredient))
    if not per_dl:
        return None
    ml = convert_amount(amount, unit, "ml")
    return (ml / 100.0) * per_dl if ml is not None else None


def buljong_liters(ingredient: str, amount: float, unit: str) -> float | None:
    if _fold(ingredient) not in BULJONG_FAMILY:
        return None
    folded = _fold(unit)
    if folded in ("st", "styck", "forp"):
        return amount * LITER_PER_BULJONGTARNING
    return convert_amount(amount, unit, "l")


# Cirkavikt: "ca: 850g", "ca500g", "CA 175G", "ca 1.2kg". Butiken (Axfood,
# City Gross) prissätter sådana varor PER KILO och skriver samma tal som
# pris och jämförpris. Paketpriset är då kr/kg × cirkavikten - inte kilopriset.
_VARIABLE_WEIGHT_RE = re.compile(r"^\s*ca(?:[\s:.]+|(?=\d))", re.IGNORECASE)


# Styckpris med cirkavikt under detta är lösvikt (en potatis, en champinjon,
# en lök) - kunden väger, köper inte "N paket".
LOOSE_PIECE_MAX_GRAMS = 150


def is_variable_weight(product) -> bool:
    """Viktvara med cirkavikt i size-texten ("ca: 850g")."""
    return bool(_VARIABLE_WEIGHT_RE.match(product.size or ""))


# RIMLIGHETSSPÄRR. De här gränserna fanns bara i offline-auditen: den visste
# vad som var orimligt medan price_item() prissatte det ändå och skickade
# talet rakt in i den "säkra" totalen och i Billigast-underlaget. Verkligt
# fall ur produktionsauditen: rostbiff-potatissallad, 400 g rostbiff hos
# Willys, matchad mot "Rostbiff i Skivor Sverige" (~673 kr/kg delikatess) -
# 2 paket, 538,00 kr för en ingrediensrad i en husmansrätt.
#
# En orimlig rad blir nu OSÄKER i stället för dyr: produkten och styckpriset
# står kvar, men radtotalen är ärligt okänd. Exakt samma mekanism som redan
# fanns för gissade paketantal, och den är fail-closed åt rätt håll - ett
# saknat radpris är ett tomt fack, ett hittepåpris på 538 kr är en lögn.
UNREASONABLE_ROW_COST = 500.0
UNREASONABLE_PACKAGE_COUNT = 10


def kilo_price_as_pack_price(row: dict):
    """Paketpriset som konsumenten ser (totalCost/packages) för en viktvara
    ("ca: 850g") som ändå är exakt kilopriset fast paketet inte väger 1 kg -
    dvs. motorn har glömt kr/kg × cirkavikt. Returnerar paketpriset när det
    är fel, annars None.

    LÖSVIKT (perKg) är inte det här felet: där finns inget paket, kostnaden
    är kr/kg × behov och unitPrice ÄR kilopriset per definition. Att jämföra
    unitPrice i stället för paketpriset gjorde varje tomat och ingefära till
    ett falskt larm (316 rader i produktion 2026-09-06) och gav röd gate på
    en prissättning som var rätt.

    Bodde i audit.py; flyttad hit så att BÅDE motorn och auditen dömer efter
    samma regel i stället för att auditen ensam vet vad som är fel."""
    if row.get("perKg") or row.get("weightPriced"):
        return None
    size = row.get("packageSize") or ""
    package_unit = _fold(row.get("packageUnit") or "")
    if not _VARIABLE_WEIGHT_RE.match(size) or package_unit not in _MASS:
        return None
    comparison, total, packages = row.get("comparisonPrice"), row.get("totalCost"), row.get("packages") or 0
    pack_g = convert_amount(row.get("packageAmount") or 0, row.get("packageUnit") or "g", "g")
    if not comparison or total is None or not packages or not pack_g or abs(pack_g - 1000) <= 1:
        return None
    pack_cost = round(total / packages, 2)
    return pack_cost if abs(pack_cost - comparison) < 0.01 else None


def unreasonable_row(row: dict) -> str | None:
    """Varför den här raden inte går att tro på - eller None när den gör det.

    Samma tre kontroller som prisauditen har kört offline sedan länge:
    orimlig radkostnad, orimligt många förpackningar, och ett kilopris som
    presenteras som paketpris."""
    total = row.get("totalCost")
    if total is not None and total > UNREASONABLE_ROW_COST:
        return "row_cost"
    if (row.get("packages") or 0) > UNREASONABLE_PACKAGE_COUNT:
        return "package_count"
    if kilo_price_as_pack_price(row) is not None:
        return "kilo_price_as_pack_price"
    return None


def kilo_price_signature(price) -> bool:
    """Pris == jämförpris (kr/kg): prisraden ÄR ett kilopris.

    JÄMFÖRT MOT PRISET SOM FAKTISKT GÄLLER, inte mot ordinarie. City Gross
    sätter unit_price = currentPrice.comparativePrice, alltså KAMPANJENS
    kr/kg, medan regular_price är ordinariepriset (providers/citygross.py).
    Under kampanj skiljde de sig därför alltid åt, signaturen föll, och
    kilopriset användes rakt av som paketpris: fläskkarré ca 1,2 kg med
    ordinarie 99 kr/kg och kampanj 79 kr/kg blev "en förpackning, 79 kr" när
    kassan säger 94,80. Felet gick alltid NEDÅT och drabbade just
    kampanjvaror - vilket gjorde kedjan med kampanjen orättvist billigast i
    jämförelsen."""
    unit_price = getattr(price, "unit_price", None)
    paid = effective_price(price)
    return bool(unit_price and paid and abs(unit_price - paid) < 0.01)


def effective_package(product) -> tuple[float | None, str | None]:
    """Förpackningens (mängd, enhet) - importens tolkning först, annars en
    försiktig läsning av size-texten och namnet.

    PAKETKONFLIKT (Dabas säger en mängd, providern en annan): då vet vi
    inte, och en mängd vi inte vet får inte räkna paket. Raden blir
    osäker och hålls utanför säkra totaler - fail closed.

    "400/240g" läses som 240 g (avrunnen vikt - det är maten, inte lagen).
    "2x120g" blir 240 g. "450 g 2-pack" blir 900 g - ett efterföljande
    N-pack är N förpackningar, inte en. "CA 750G" blir 750 g - cirkavikt på
    en bit är rätt modell för antalet; PRISET per paket blir kr/kg ×
    cirkavikten när prisraden bär kilopris-signaturen (se price_item).
    Hittas bara ett styckantal ("Ägg 6p") blir det N st. Hittas inget alls:
    (None, None), och raden förblir ärligt osäker."""
    if getattr(product, "package_conflict", None):
        return None, None
    if product.quantity:
        return product.quantity, product.unit
    for text in (product.size or "", product.name or ""):
        matches = list(_SIZE_MASS_VOL_RE.finditer(text))
        if matches:
            match = matches[-1]
            multiplier, amount, unit = match.groups()
            try:
                value = float(amount.replace(",", "."))
                if multiplier:
                    value *= float(multiplier.replace(",", "."))
            except ValueError:
                continue
            packs = _multipack_after(text, match.end())
            if packs:
                value *= packs
            return value, unit.lower()
    for text in (product.size or "", product.name or ""):
        match = _SIZE_COUNT_RE.search(text)
        if match:
            try:
                return float(match.group(1)), "st"
            except ValueError:
                pass
    return None, None


def packages_needed(required_amount: float, required_unit: str | None,
                    package_amount: float | None, package_unit: str | None) -> int | None:
    """How many whole packages a shopper must actually buy.

    Needing 600 g when the package is 700 g costs one 700 g package - not
    600/700 of one. Needing 1200 g costs two. Returns None when the units
    aren't comparable, so the caller can report the item honestly instead of
    inventing a count."""
    if required_amount is None or required_amount <= 0:
        return 0
    if not package_amount or package_amount <= 0:
        return None
    converted = convert_amount(required_amount, required_unit, package_unit)
    if converted is None:
        return None
    return max(1, math.ceil(converted / package_amount - 1e-9))


# A suffix exclusion can collide with a compound whose OWN head contains the
# excluded word as its tail. "läsk" (soft drink) folds to "lask", and
# "sidfläsk"/"julfläsk"/every -fläsk compound folds to "...flask" - which
# ENDS with "lask", so pork bellies were universally excluded as soft
# drinks. The suffix rule itself is right (apelsinläsk IS läsk); these name
# the longer heads that override it. Keyed by the folded exclusion term.
# Same idea from the PREFIX end: "färsk" folds to "farsk", which STARTS with
# "fars" (mince) - so the mince-form exclusion rejected every product merely
# labelled fresh. A whole cut marked "Färsk" is the opposite of processed.
EXCLUSION_PREFIX_OVERRIDES = {
    "fars": ("farsk",),
}

EXCLUSION_SUFFIX_OVERRIDES = {
    "lask": ("flask",),
    # "Tortillachips" is a real recipe ingredient (tacogratäng) whose own
    # head IS the excluded word. The head-lead rule still keeps chips
    # products away from every other ingredient.
    "chips": ("tortillachips",),
}


def _exclusion_hit(text: str, words: set[str], bad: str) -> bool:
    """Whether an exclusion term actually applies to this product name.

    A raw substring test is WRONG here, and cost real matches: "läsk" folds
    to "lask", which sits inside "flaskfile" (fläskfilé), so every pork
    product in the catalogue was universally excluded as a soft drink. The
    same shape of bug had already been found twice in this codebase (accent
    folding, and "djur" inside "skaldjur").

    An exclusion must therefore sit at a WORD BOUNDARY: the whole word, the
    compound head (suffix), or the compound's first element (prefix). Both
    ends are needed and neither is optional:
        "kycklingkorv" ends with "korv"      -> a sausage, excluded
        "vaniljsås"    ends with "sås"       -> a sauce, excluded
        "messmör"      starts with "mess"    -> whey spread, excluded
        "chokladägg"   starts with "choklad" -> confectionery, excluded
        "fläskfilé"    has "läsk" in the MIDDLE only -> NOT a soft drink
    Multi-word terms ("smaksatt med", " hund") are matched as plain
    substrings, since they already carry their own boundaries."""
    folded_bad = _fold(bad)
    if not folded_bad:
        return False
    if " " in folded_bad or "-" in folded_bad:
        return folded_bad in text
    suffix_overrides = EXCLUSION_SUFFIX_OVERRIDES.get(folded_bad, ())
    prefix_overrides = EXCLUSION_PREFIX_OVERRIDES.get(folded_bad, ())
    return any(
        word == folded_bad
        or (word.startswith(folded_bad)
            and not any(word.startswith(longer) for longer in prefix_overrides))
        or (word.endswith(folded_bad)
            and not any(word.endswith(longer) for longer in suffix_overrides))
        for word in words)


def _dabas_category_allows(product, ingredient: str) -> bool:
    """Dabas-kategorin som EXTRA avvisningssignal: samma avdelningsvakt som
    kedjornas egna kategorier (category_allows_ingredient), prövad på
    produktens verifierade masterdata-kategori. "Kanel" mot Dabas-kategori
    "Knäckebröd" faller oavsett produktnamn. Saknas Dabas-kategori händer
    inget - Dabas stärker reglerna, ersätter dem aldrig."""
    dabas_category = getattr(product, "dabas_category", None)
    if not dabas_category:
        return True
    return category_allows_ingredient(_dabas_category_as_path(dabas_category), ingredient)


# Dabas artikelkategori (T0018) är ett ENSAMT begrepp ("Knäckebröd",
# "Kryddor", "Mjölk"), inte en kedjas hyllsökväg. Avdelningsvakten talar
# sökvägsdialekt, så begreppet översätts till den sökväg vakten redan
# förstår. Okänt begrepp -> ingen översättning -> vakten kliver åt sidan
# (namnreglerna avgör ensamma), aldrig ett falskt avslag.
DABAS_CATEGORY_TERMS = {
    "brod & kakor": ["knackebrod", "brod", "kex", "kakor", "kaka", "bulle", "bullar",
                     "skorpor", "bageri", "tunnbrod", "frallor"],
    "skafferi": ["krydd", "skafferi", "konserv", "pasta", "ris ", "mjol", "socker",
                 "olja", "vinager", "sas", "buljong", "nudlar", "musli", "flingor"],
    "mejeri": ["mjolk", "filmjolk", "fil ", "yoghurt", "ost", "smor", "gradde",
               "kvarg", "agg", "margarin", "creme fraiche"],
    "kott & fagel": ["kott", "fagel", "kyckling", "chark", "korv", "fars", "biff",
                     "flask", "not", "lamm", "vilt"],
    "fisk & skaldjur": ["fisk", "skaldjur", "lax", "torsk", "rakor", "sill"],
    "frukt & gront": ["frukt", "gronsak", "gront", "potatis", "rotfrukt", "sallad",
                      "bar ", "svamp", "lok"],
    "fryst": ["fryst", "frys", "djupfryst"],
    "dryck": ["dryck", "lask", "juice", "kaffe", "te ", "vatten", "ol ", "vin "],
    "godis": ["godis", "snacks", "choklad", "chips", "tuggummi", "popcorn", "glass"],
    "djur": ["djurmat", "hundmat", "kattmat", "husdjur"],
    "barnmat": ["barnmat", "valling", "ersattning", "spadbarn"],
}


def _dabas_category_as_path(term: str) -> str:
    folded = _fold(term) + " "
    hits = [path for path, needles in DABAS_CATEGORY_TERMS.items()
            if any(needle in folded for needle in needles)]
    # Frysta varor: "Fryst fisk" ska både vara fryst och fisk - båda
    # segmenten med, som en kedjesökväg hade haft det.
    return " > ".join(hits) if hits else ""


def _violates_own_rules(product, ingredient: str) -> bool:
    """Whether a product trips the INGREDIENT'S OWN exclude-rules - used to
    make alias matches inherit the canonical requirement's constraints."""
    haystack = f"{product.name or ''} {product.brand or ''}"
    words = _words(haystack)
    folded = _fold(haystack)
    rules = _FOLDED_RULES.get(_fold(ingredient), {})
    return any(_exclusion_hit(folded, words, bad) for bad in rules.get("exclude", []))


class MatchVerdict:
    """P07a: VARFÖR en produkt matchade en ingrediens - eller inte.

    `rule` är namnet på det steg som avgjorde, i den ordning matcharen
    prövar dem. `ok` är exakt vad product_matches_ingredient() svarade
    förut; den funktionen delegerar hit, så de kan inte glida isär.
    `confidence` är kategorisk ("hög"/"medel"), aldrig ett påhittat tal:
    hög när kedjans egen kategori intygar rätten OCH ordet leder namnet,
    medel när bara namnet gör det."""
    __slots__ = ("ok", "rule", "detail", "confidence")

    def __init__(self, ok: bool, rule: str, detail: str = "", confidence: str | None = None):
        self.ok, self.rule, self.detail, self.confidence = ok, rule, detail, confidence

    def __bool__(self):
        return self.ok

    def __repr__(self):
        return f"MatchVerdict(ok={self.ok}, rule={self.rule!r}, detail={self.detail!r}, confidence={self.confidence!r})"

    def as_dict(self) -> dict:
        return {"ok": self.ok, "rule": self.rule, "detail": self.detail, "confidence": self.confidence}


def product_matches_ingredient(product_name: str, ingredient: str, brand: str | None = None,
                               category: str | None = None) -> bool:
    """Conservative check - see this module's docstring for why. Delegates
    to explain_match(); this is the same verdict without the reason."""
    return explain_match(product_name, ingredient, brand, category).ok


def explain_match(product_name: str, ingredient: str, brand: str | None = None,
                  category: str | None = None) -> MatchVerdict:
    """Conservative check - see this module's docstring for why. Requires the
    ingredient's head word as a WHOLE word in the product name, then applies
    that ingredient's require/exclude rules.

    category is optional and defaults to None so every existing caller keeps
    working: a product without one is judged on its name exactly as before.
    When a category IS present it is checked FIRST, because it is the one
    piece of evidence the chain asserts rather than something we infer."""
    if not category_allows_ingredient(category, ingredient):
        return MatchVerdict(False, "kategori", f"kedjans kategori {category!r} tillåter inte {ingredient!r}")

    haystack = f"{product_name or ''} {brand or ''}"
    product_words = _words(haystack)
    folded_product = _fold(haystack)
    folded_ingredient = _fold(ingredient)

    # Needles must be folded to match the folded haystack. Comparing raw
    # "sås"/"gräs"/"färs"/"månader" against accent-stripped product text meant
    # every rule containing å/ä/ö silently never fired - found when baby-food
    # exclusions had no effect on a real Willys run.
    for bad in UNIVERSAL_EXCLUDE:
        if _exclusion_hit(folded_product, product_words, bad):
            return MatchVerdict(False, "universell-uteslutning", f"produktnamnet träffar {bad!r}")

    # The ingredient's own words must appear - all of them for a multi-word
    # ingredient ("fryst torsk").
    #
    # Matching is by whole word OR by compound HEAD: in Swedish the head of a
    # compound is its last element, so "jasminris" and "basmatiris" really
    # are ris, while "risotto"/"risifrutti" (where ris is a prefix) are not.
    # Allowing a plain substring would wrongly match those; requiring a bare
    # whole word would wrongly reject jasminris. Suffix matching is what
    # actually mirrors the grammar.
    ingredient_words = {w for w in _words(ingredient) if len(w) > 2}
    if not ingredient_words:
        return MatchVerdict(False, "inga-ingrediensord", "ingrediensen har inget ord längre än två tecken")

    def word_hit(candidate: str, word: str) -> bool:
        """Compound matching is only safe for reasonably long ingredient
        words. A 3-letter word is a substring of far too many unrelated
        products: allowing suffixes let "ost" match "frasrost" (crispbread)
        and "ägg" match "chokladägg" - both confidently wrong. Short words
        therefore require an exact whole-word hit, longer ones may sit at
        either end of a compound ("jasminris", "smörstav")."""
        if candidate == word:
            return True
        # Swedish compound head is the LAST element, so "jasminris" is rice.
        # A prefix compound ("smörstav") is also usually the ingredient, but
        # only for longer words - allowing 3-letter prefixes matched far too
        # much. Known head-position collisions that survive this (frasrost
        # for "ost", chokladägg for "ägg") are handled by INGREDIENT_RULES.
        # ONLY suffix (head) matching. A prefix compound names something the
        # ingredient goes ON or WITH, not the ingredient: "smörgåsrån" is
        # crispbread, "smörpapper" is baking paper. Allowing prefixes matched
        # both. The cost is losing genuine prefix cases like "smörstav" -
        # accepted deliberately, since a wrong price is worse than a missing
        # one.
        return candidate.endswith(word)

    for word in ingredient_words:
        if not any(word_hit(candidate, word) for candidate in product_words):
            return MatchVerdict(False, "ord-saknas", f"{word!r} finns inte som helord eller sammansättningshuvud i produktnamnet")

    # HEAD-POSITION RULE - the single biggest precision win, added after a
    # real run against 800 live Willys products produced confidently wrong
    # matches: "Ris" -> "Mini Small Kyckling Ris Active Tor" (dog food),
    # "Smör" -> "Micropop Smör Popcorn 3-pack", "Grädde" -> "Kyld Vaniljsås
    # Grädde & Mjölk". Every one of those contains the ingredient as a real
    # whole word, so word matching alone cannot reject them.
    #
    # Swedish grocery names lead with what the product IS ("Kokosmjölk 7%",
    # "Kycklingfilé Naturell") and put qualifiers after. When the ingredient
    # word is NOT first, the name is usually describing something else that
    # merely contains or is flavoured by it. So: accept it as the leading
    # word, or accept a very short name where there is no room for the real
    # head to be something else - and reject the long descriptive names that
    # produced the failures above.
    name_words = [w for w in re.findall(r"[^\W\d_]+", _fold(product_name or "")) if len(w) > 1]
    if name_words:
        leads = any(word_hit(name_words[0], w) for w in ingredient_words)
        # No short-name exemption: a two-word name like "Kycklingcurry Ris"
        # (a ready meal) or "Chokladägg Lol" is exactly the case that slipped
        # through when short names were trusted. If the ingredient isn't what
        # the product leads with, we don't claim to know what it is.
        if not leads:
            return MatchVerdict(False, "leder-inte-namnet", f"produktnamnet leder med {name_words[0]!r}, inte ingrediensen")

    # Look up by FOLDED key. The rule dict is written with natural Swedish
    # spelling ("ägg", "smör", "köttfärs") while folded_ingredient has its
    # accents stripped ("agg", "smor", "kottfars"), so a raw .get() silently
    # missed every rule containing å/ä/ö - which is why chokladägg and
    # smörkniv were still being matched despite having exclusions.
    # A whole cut of meat or fish is not a patty, a sausage or a slice of
    # cold cut, however similar the names look.
    if is_whole_cut(ingredient):
        for bad in PROCESSED_MEAT_FORMS:
            if _exclusion_hit(folded_product, product_words, bad):
                return MatchVerdict(False, "charkform", f"hel styckdetalj mot {bad!r}")

    rules = _FOLDED_RULES.get(folded_ingredient, {})
    for bad in rules.get("exclude", []):
        if _exclusion_hit(folded_product, product_words, bad):
            return MatchVerdict(False, "regel-uteslutning", f"INGREDIENT_RULES[{ingredient!r}] utesluter {bad!r}")
    required = rules.get("require")
    # Same compound-head rule as above, so "jasminris" satisfies require:["ris"].
    if required and not any(
        candidate == _fold(word) or candidate.endswith(_fold(word))
        for word in required for candidate in product_words
    ):
        return MatchVerdict(False, "regel-krav", f"INGREDIENT_RULES[{ingredient!r}] kräver {required!r}")
    # Varför den matchade: helord eller sammansättningshuvud i ledande position,
    # och om kedjans egen kategori intygar det.
    ledande = name_words[0] if name_words else ""
    exakt = any(ledande == w for w in ingredient_words)
    rule = "helord" if exakt else "sammansattningshuvud"
    confidence = "hög" if (category and exakt) else "medel"
    return MatchVerdict(True, rule, f"produktnamnet leder med {ledande!r}", confidence)


# Hur gammalt ett VERIFIERAT butikspris får vara innan kedjans referenspris
# tar över. Fyra dygn täcker en missad nattsynk och en helg - därefter är
# "verifierat lokalt pris" inte längre ett sant påstående.
MAX_STORE_PRICE_AGE_SECONDS = 4 * 24 * 3600

# Hur gammal en KAMPANJ UTAN SLUTDATUM får vara innan ordinariepriset tar
# över. Bara Primat och partnerfeeden sätter valid_to; Axfood (Willys,
# Hemköp), City Gross och ICA gör det aldrig. En sådan kampanj försvann
# därför först vid nästa LYCKADE import - och publish.py behåller medvetet
# gårdagens dataset när prisgaten faller. Faller Willys-importen fem dygn i
# rad fick kunden fortsatt torsdagens extrapris på fläskfilé, gick till
# butiken och betalade ordinarie.
#
# Åtta dygn: en svensk veckokampanj löper måndag-söndag, så åtta dygn
# rymmer en hel kampanjvecka plus en missad nattsynk utan att sträcka sig
# in i nästa veckas priser.
MAX_CAMPAIGN_AGE_SECONDS = 8 * 24 * 3600

# Hur gammalt ett REFERENSPRIS får vara innan varan faller ur prisbilden
# helt. Referensnivån hade ingen åldersgräns alls: fyradygnsgränsen ovan
# gäller bara verifierade butikspriser, och referenspriserna lades in utan
# cutoff. Enda spärren var jämförelsens fjortondygnsgräns - och den
# blockerade bara KRÖNINGEN, inte visningen. Dog City Gross-importen i tre
# månader såg kunden fortfarande fulla priser och en total.
#
# Fjorton dygn med avsikt: exakt samma två veckor som redan diskvalificerar
# en kedja från att kröas billigast. Ett pris vi inte skulle jämföra är
# inget pris vi ska visa en total för heller. Att välja ett NYTT tal här
# hade bara lagt en tredje siffra i systemet.
MAX_REFERENCE_PRICE_AGE_SECONDS = 14 * 24 * 3600


def _older_than(price, cutoff: float) -> bool:
    """Är prisraden äldre än cutoff? En rad utan tidsstämpel går inte att
    datera, och odaterad data får inte prissätta en vecka - fail closed."""
    stamp = campaign_age_stamp(price)
    return stamp is None or stamp < cutoff


# ORSAKSKODER. "comparable" var en enda flagga som slog ihop TÄCKNING och
# ÅLDER, och UI:t hade därför bara en mening att säga: "För få av varorna
# har aktuellt pris..." - vilket är fel text när problemet är att priserna
# är gamla, och rätt text bara i hälften av fallen. Koderna hålls isär hela
# vägen ut, så texten kan säga vad som faktiskt är fel.
COMPARISON_TOO_OLD = "too_old"
COMPARISON_LOW_COVERAGE = "low_coverage"
COMPARISON_NO_REAL_PRICES = "no_real_prices"


def comparability_reasons(*, coverage_percent, real_price_items, age_seconds,
                          min_coverage: float, max_age_seconds: float,
                          incomplete_basket: bool = False) -> list[str]:
    """Vad som hindrar den här kedjans total från att jämföras - tom lista
    betyder jämförbar. Flera skäl kan gälla samtidigt och redovisas då alla:
    en kedja kan vara både gammal och tunt täckt, och att bara nämna det ena
    gör att den som åtgärdar det får samma varning igen."""
    reasons = []
    if not real_price_items:
        reasons.append(COMPARISON_NO_REAL_PRICES)
    elif incomplete_basket or (coverage_percent or 0) < min_coverage:
        reasons.append(COMPARISON_LOW_COVERAGE)
    if age_seconds is not None and age_seconds > max_age_seconds:
        reasons.append(COMPARISON_TOO_OLD)
    return reasons


PRICING_BASIS_VERIFIED = "VERIFIED"
PRICING_BASIS_REFERENCE = "REFERENCE"
PRICING_BASIS_MIXED = "MIXED"


def _pricing_basis(matched_rows: list) -> str | None:
    """VERIFIED när varje prissatt rad är butiksverifierad, REFERENCE när
    varje rad är referenspris, MIXED däremellan, None utan rader."""
    tiers = {row.get("priceTier") for row in matched_rows}
    if not tiers:
        return None
    if tiers == {"VERIFIED_STORE_PRICE"}:
        return PRICING_BASIS_VERIFIED
    if tiers == {"REFERENCE_PRICE"}:
        return PRICING_BASIS_REFERENCE
    return PRICING_BASIS_MIXED


def _per_pack(value, pack_kg: float):
    """Ett kilopris omräknat till paketpris för en viktvara; oförändrat annars."""
    if value is None or pack_kg == 1.0:
        return value
    return round(value * pack_kg, 2)


def campaign_age_stamp(price) -> float | None:
    """När källan senast bekräftade den här prisraden.

    verified_at för referensnivån (butiksuppslaget aliasar den till
    fetched_at), fetched_at för verifierade butikspriser. Båda skrivs om vid
    varje import, även när priset är oförändrat - så stämpeln säger "senast
    sedd", vilket är precis vad en kampanj utan slutdatum behöver."""
    for attribute in ("verified_at", "fetched_at"):
        value = getattr(price, attribute, None)
        if value:
            return float(value)
    return None


def _campaign_expired(price) -> bool:
    """Är kampanjen slut? Med slutdatum: har dagen passerat. Utan: har ingen
    källa bekräftat raden på över MAX_CAMPAIGN_AGE_SECONDS.

    En rad som saknar både slutdatum OCH tidsstämpel går inte att datera,
    och en kampanj vi inte kan datera är ingen kampanj vi kan gå i god för -
    fail closed betyder här att falla tillbaka på ordinarie, alltså det
    HÖGRE priset."""
    now = time.time()
    valid_to = getattr(price, "valid_to", None)
    if valid_to is not None:
        return valid_to < now
    stamp = campaign_age_stamp(price)
    if stamp is None:
        return True
    return stamp < now - MAX_CAMPAIGN_AGE_SECONDS


def effective_price(price) -> float | None:
    """What a normal shopper actually pays today: the campaign price when one
    is running, otherwise the ordinary price. Member and multibuy prices are
    deliberately NOT used - a member price isn't available to everyone, and a
    multibuy price only applies if you buy the qualifying quantity, so
    counting either as the plain price would understate the real checkout
    total."""
    if price is None:
        return None
    campaign = getattr(price, "campaign_price", None)
    regular = getattr(price, "regular_price", None)
    # Samma sanering som vid import - hängslen för rader som skrevs innan
    # importvakten fanns. 0 kr vinner annars varje jämförelse.
    def _sane(value):
        return value if value is not None and 0 < value <= 30000 else None
    campaign, regular = _sane(campaign), _sane(regular)
    # KAMPANJDATUM: en kampanj vars sista dag passerat är inget pris längre.
    # UTAN datum gäller kampanjen bara så länge källan NYLIGEN sagt att den
    # gäller - "tills nattsynken tar bort den" var inget skydd alls, för när
    # importen dör tar nattsynken aldrig bort någonting (publish.py behåller
    # gårdagens dataset med flit när prisgaten faller). En kampanj som ingen
    # källa bekräftat på över åtta dygn faller därför tillbaka på ordinarie.
    if campaign is not None and _campaign_expired(price):
        campaign = None
    if campaign is not None and regular is not None:
        return min(campaign, regular)
    return campaign if campaign is not None else regular


# Word indexes by data version. Bounded by the pruning in __init__ - an
# unbounded cache keyed on a changing version is a memory leak with extra
# steps.
_INDEX_CACHE: dict = {}
_PRICE_CACHE: dict = {}


class RecipePricingEngine:
    """Prices a shopping list against the real products in grocery.db."""

    def __init__(self, store):
        self.store = store
        # The word index is shared across ENGINES, not just across the
        # ingredients of one week: a new engine is built for every request,
        # and rebuilding an 18 000-product index each time was most of what
        # was left of the cold cost after the per-ingredient scans went away.
        #
        # Keyed on the data version, so it cannot outlive the data it
        # describes: the moment an import writes a price, the version changes
        # and the next lookup builds a fresh index. No manual invalidation,
        # and no window where a user is priced against a stale index.
        try:
            # The database's own identity is part of the key: the caches are
            # process-global, the databases are not, and two fixtures with
            # the same row counts fingerprint identically.
            self._version = f"{getattr(store, 'db_path', id(store))}#{store.data_version()}"
        except Exception:
            # A store without the fingerprint (an old database, a test
            # double) simply does not share indexes - correctness first.
            self._version = None
        self._word_index = _INDEX_CACHE.setdefault(self._version, {}) if self._version else {}
        self._price_cache = _PRICE_CACHE.setdefault(self._version, {}) if self._version else {}
        if self._version and len(_INDEX_CACHE) > 3:
            # Only the newest few versions are worth keeping; the rest
            # describe data nobody can be reading any more.
            for stale in list(_INDEX_CACHE)[:-3]:
                if stale != self._version:
                    _INDEX_CACHE.pop(stale, None)
                    _PRICE_CACHE.pop(stale, None)

    def _index_for(self, chain: str) -> dict:
        """Maps each word in a chain's product names to the products with it.

        The engine used to run one SQL query PER INGREDIENT, each walking
        every product of the chain (a leading-wildcard LIKE cannot use an
        index) and then running the matcher over all of them in Python. For a
        22-item week across four chains that is 88 full passes over ~11 000
        products - measured at 1.6 seconds, nearly all of it repeated work.

        Reading the chain once and indexing by word turns each ingredient
        into a dict lookup over a few dozen candidates. The index folds words
        exactly as the matcher does (see _words), so the two can never
        disagree about what a word is.

        Suffixes are indexed too, because Swedish puts a compound's head
        last: "jasminris" has to be findable under "ris", which is precisely
        what product_matches_ingredient accepts."""
        cached = self._word_index.get(chain)
        if cached is not None:
            return cached

        index = {}
        rows = self.store.connection.execute(
            """
            SELECT p.* FROM grocery_products p
            JOIN grocery_product_external_ids e ON e.product_id = p.id
            WHERE e.chain = ?
            """,
            (chain,),
        ).fetchall()

        seen = set()
        for row in rows:
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            product = self.store._row_to_product(row)
            for word in _words(f"{product.name or ''} {product.brand or ''}"):
                if len(word) <= 2:
                    continue
                index.setdefault(word, []).append(product)
                for cut in range(1, len(word) - 2):
                    index.setdefault(word[cut:], []).append(product)

        self._word_index[chain] = index
        return index

    def _prices_for(self, store_id: int) -> dict:
        """Every current price in one store, by product id.

        price_item() asked the database for one product's price at a time.
        With ~40 candidates per ingredient, 22 ingredients and four chains
        that is thousands of single-row queries per week - each cheap, all of
        them together not. One query per store answers all of them.

        Shared across engines on the same data version, like the word index,
        because prices only change when an import writes them."""
        return self._prices_for_tiered(store_id, None)

    def _prices_for_tiered(self, store_id, chain: str | None) -> dict:
        """TVÅ PRISNIVÅER, en dict. Kedjans referenspriser i botten, butikens
        verifierade priser ovanpå - så varje produkt får det bästa vi vet:

            VERIFIED_STORE_PRICE (färskt)  ->  annars REFERENCE_PRICE
            ->  annars saknas produkten ur prisbilden helt.

        Ett verifierat butikspris äldre än MAX_STORE_PRICE_AGE_SECONDS
        används inte: hellre kedjans aktuella referenspris än ett lokalt
        pris ingen sett på en vecka. store_id None = bara referenspriser
        (användaren har ingen vald butik, eller kedjan bara referens).

        REFERENSNIVÅN HAR NUMERA OCKSÅ EN ÅLDERSGRÄNS
        (MAX_REFERENCE_PRICE_AGE_SECONDS). Den saknade en helt: fyradygns-
        gränsen gällde bara verifierade butikspriser och referenspriserna
        lades in utan cutoff. Dog City Gross-importen i tre månader såg
        kunden fortfarande fulla priser och en total."""
        # En instansnivå-stub av _prices_for (tester som bygger motorn med
        # __new__ och byter ut prisuppslaget) respekteras: den ÄR prisbilden.
        override = self.__dict__.get("_prices_for")
        if override is not None:
            return override(store_id)
        cache = self.__dict__.setdefault("_price_cache", {})
        # Dagen i nyckeln: färskhetsgränsen (MAX_STORE_PRICE_AGE_SECONDS)
        # avgörs när prisbilden byggs, och utan dagsstämpel skulle en varm
        # cache kunna hålla ett butikspris "färskt" långt efter fyra dygn i
        # en miljö där inget nattjobb rör dataversionen.
        key = (store_id, chain, time.strftime("%Y-%m-%d"))
        cached = cache.get(key)
        if cached is not None:
            return cached
        prices = {}
        now = time.time()
        reference_cutoff = now - MAX_REFERENCE_PRICE_AGE_SECONDS
        if chain and hasattr(self.store, "reference_prices_for_chain"):
            prices.update({
                product_id: price
                for product_id, price in self.store.reference_prices_for_chain(chain).items()
                if not _older_than(price, reference_cutoff)})
        if store_id is not None:
            cutoff = now - MAX_STORE_PRICE_AGE_SECONDS
            for row in self.store.connection.execute(
                    "SELECT * FROM grocery_current_prices WHERE store_id = ?", (store_id,)):
                price = self.store._row_to_current_price(row)
                age_limit = cutoff
                if price.tier == "REFERENCE_PRICE":
                    previous = prices.get(price.product_id)
                    if previous and (campaign_age_stamp(previous) or 0) >= (campaign_age_stamp(price) or 0):
                        continue
                    age_limit = reference_cutoff
                if chain and _older_than(price, age_limit):
                    continue
                prices[price.product_id] = price
        self._price_cache[key] = prices
        return prices

    def _candidates(self, ingredient: str, chain: str) -> list:
        """Products of one chain whose name plausibly is this ingredient.

        The word index is only a cheap prefilter; product_matches_ingredient()
        remains the authority on whether a product IS the ingredient. Both
        sides fold the same way (see _words), so an accented ingredient and an
        unaccented product name still meet - which the old two-LIKE approach
        needed a second query to achieve."""
        words = sorted((w for w in _words(ingredient) if len(w) > 2), key=len, reverse=True)
        if not words:
            return []
        # Longest word first: it is the most specific, so it yields the
        # smallest candidate set for the matcher to judge.
        index = self._index_for(chain)
        candidates, seen = [], set()
        for product in index.get(words[0], ()):
            if product.id in seen:
                continue
            seen.add(product.id)
            candidates.append(product)
        matched = [p for p in candidates
                   if product_matches_ingredient(p.name, ingredient, p.brand, p.category)
                   and _dabas_category_allows(p, ingredient)]
        # The shelf's own names COMPETE with the recipe's word - they do not
        # merely stand in when it finds nothing. "Pasta" literally matched
        # exactly one product (organic chickpea pasta, 118 kr/kg), so the
        # cheapest "real" pasta became a specialty product while every
        # ordinary spaghetti sat unconsidered under its own name. An alias is
        # a curated statement that the two names mean the same thing, and
        # each alias candidate still passes the same matcher and category
        # guards under the alias's name.
        matched_ids = {p.id for p in matched}
        # P05c: registrets kanoniska namn och alias konkurrerar på exakt
        # samma villkor som INGREDIENT_ALIASES - matcharen under aliasets
        # namn, ORIGINALETS uteslutningar och kategorivakter. "Krossade
        # tomater" i konservhyllan når aldrig "tomat" den vägen: kravet
        # (frukt & grönt) följer med, bara namnet vidgas.
        for alias in [*aliases_for(ingredient), *canonical_names_for(ingredient)]:
            alias_words = sorted((w for w in _words(alias) if len(w) > 2), key=len, reverse=True)
            if not alias_words:
                continue
            for product in index.get(alias_words[0], ()):
                if product.id in matched_ids:
                    continue
                if not product_matches_ingredient(product.name, alias, product.brand, product.category):
                    continue
                # THE ORIGINAL'S canonical exclusions apply to alias matches
                # too. "Cola" -> alias "pepsi" found "Pepsi Max SODA MIX"
                # (a concentrate): the alias's own rules knew nothing about
                # the requirement's forbidden forms. An alias may widen the
                # NAME, never the requirement.
                if _violates_own_rules(product, ingredient):
                    continue
                if not _dabas_category_allows(product, ingredient):
                    continue
                matched_ids.add(product.id)
                matched.append(product)
        return matched

    def price_item(self, ingredient: str, amount: float, unit: str, chain: str, store_id: int) -> dict:
        """Picks the cheapest real checkout option for one ingredient at one
        chain: for each candidate product, work out how many packages are
        needed and what that costs, then take the lowest total. Buying one
        big package can beat three small ones, so the comparison has to be on
        total cost, not unit price."""
        best = None
        best_rank = None
        prices = self._prices_for_tiered(store_id, chain)
        for product in self._candidates(ingredient, chain):
            price = prices.get(product.id)
            unit_cost = effective_price(price)
            if unit_cost is None:
                continue
            package_amount, package_unit = effective_package(product)
            # VIKTVARA MED KILOPRIS: "Kycklingfilé ca: 850g, 125 kr" är 125
            # kr/KILO (Willys/Hemköp/City Gross skriver samma tal som pris
            # och jämförpris). Paketet kostar kr/kg × cirkavikten - 106 kr,
            # inte 125. Kampanjpris skalas likadant (det är också per kilo).
            # Hela paket räknas som vanligt; en bit är en bit.
            weight_priced, pack_kg, loose_weight = False, 1.0, False
            if (package_amount and package_unit and _fold(package_unit) in _MASS
                    and is_variable_weight(product) and kilo_price_signature(price)):
                pack_kg = convert_amount(package_amount, package_unit, "g") / 1000.0
                if pack_kg * 1000 < LOOSE_PIECE_MAX_GRAMS:
                    # En potatis på 80 g eller en champinjon på 20 g till
                    # kilopris är LÖSVIKT, inte "10 paket": kr/kg × behov.
                    loose_weight = True
                else:
                    unit_cost = round(unit_cost * pack_kg, 2)
                    weight_priced = True
            effective_amount, effective_unit = amount, unit
            # Buljong: räkna allt i liter färdig buljong.
            liters = buljong_liters(ingredient, amount, unit)
            if liters is not None and package_unit and _fold(package_unit) in _VOLUME:
                effective_amount, effective_unit = liters, "l"
            # Bakvaror: dl-recept mot gram-paket via kökstabellen. (Walrus i
            # villkoret: ett sant-men-tomt if åt tidigare upp mejeri-elif:en
            # och lämnade grekisk yoghurt som estimat.)
            elif (_fold(unit) in _VOLUME and package_unit
                    and _fold(package_unit) in _MASS
                    and (grams := baking_grams(ingredient, amount, unit)) is not None):
                effective_amount, effective_unit = grams, "g"
            # Mejeri och släta såser. Uppmätt densitet där Livsmedelsverket
            # har vägt varan, annars köksstandardens 1 g = 1 ml. Varor med
            # uppmätt densitet utanför mejerifamiljen (tomatpuré, sirap,
            # honung) går samma väg - med sitt eget tal, aldrig med 1,0.
            elif (dairy_gram_ml_equivalent(ingredient)
                    or verified_density(ingredient) is not None) and package_unit:
                pf = _fold(package_unit)
                uf = _fold(unit)
                täthet = verified_density(ingredient) or 1.0
                if uf in _VOLUME and pf in _MASS:
                    ml = convert_amount(amount, unit, "ml")
                    effective_amount = ml * täthet if ml is not None else None
                    effective_unit = "g"
                elif uf in _MASS and pf in _VOLUME:
                    gram = convert_amount(amount, unit, "g")
                    effective_amount = gram / täthet if gram is not None else None
                    effective_unit = "ml"
            # Styckrecept mot gramvara: väg om via styckvikttabellen.
            if (_fold(unit) in ("st", "styck") and package_unit
                    and _fold(package_unit) in _MASS):
                per_piece = styck_vikt_for(ingredient)
                if per_piece:
                    effective_amount, effective_unit = amount * per_piece, "g"
            # Klyftrecept mot varan. "3 klyftor vitlök" är 15 g, inte tre
            # knoppar. Mot en gramvara vägs klyftorna om direkt; mot en
            # STYCKVARA räknas de om till knoppar via knoppens egen
            # styckvikt, så tre klyftor blir 0,21 knopp - en förpackning,
            # inte tre. Saknas klyftvikten faller raden igenom till
            # fail-closed nedan och blir ärligt osäker.
            elif _fold(unit) in KLYFTA_UNITS and package_unit:
                per_clove = klyft_vikt_for(ingredient)
                per_piece = styck_vikt_for(ingredient)
                package_folded = _fold(package_unit)
                if per_clove and package_folded in _MASS:
                    effective_amount, effective_unit = amount * per_clove, "g"
                elif per_clove and per_piece and package_folded in COUNT_UNITS:
                    effective_amount = amount * per_clove / per_piece
                    effective_unit = "st"
            count = packages_needed(effective_amount, effective_unit, package_amount, package_unit)
            per_kg_cost = None
            if loose_weight:
                required_g = convert_amount(effective_amount, effective_unit, "g")
                if required_g:
                    per_kg_cost = unit_cost * required_g / 1000.0
                    count, exact = 1, True
            if per_kg_cost is None and count is None and package_amount is None:
                unit_price = getattr(price, "unit_price", None)
                required_g = convert_amount(effective_amount, effective_unit, "g")
                # Lösviktssignaturen: pris == jämförpris betyder att priset
                # ÄR per kilo. Kostnaden är exakt: kr/kg × behov. (Utan
                # denna modell blev en grillad rostbiff-bit "1 paket ×
                # 1 125 kr".) Samma signatur som viktvarorna ovan, och
                # därför samma funktion - den låg förr duplicerad här med
                # regular_price och föll alltså också under kampanj.
                if required_g and kilo_price_signature(price):
                    per_kg_cost = unit_price * required_g / 1000.0
                    count, exact = 1, True
            if per_kg_cost is not None:
                exact = True
            elif count is None:
                # BESTÄMD REGEL, inte gissning - men bara för TORRA KRYDDOR.
                #
                # Motiveringen är att ingen torr krydda väger mer än ~1 g/ml,
                # så 30 ml ryms alltid i 15 g. Det stämmer för burkkryddor.
                # Regeln prövade tidigare BARA mängderna, inte att varan var
                # en krydda - och då gällde den allt som råkade mätas i msk.
                #
                # 2 msk honung behöver ~42 g (densitet ~1,4) och fick ändå
                # "1 förpackning, exakt" mot en 15-gramsburk. Samma sak för
                # sirap, olja, salt, senap och tomatpuré. Underskattningen
                # räknades in i den säkra totalen och gick rakt in i
                # billigast-jämförelsen mellan kedjor, och revisionen fångar
                # den inte: audit.py flaggar volym-som-styck bara när
                # paketenheten SAKNAS i massregistret, vilket är precis det
                # fall den här grenen skapar.
                #
                # effective_amount/effective_unit, inte rå amount/unit: bak-
                # och mejerikonverteringen ovanför ska gälla även här.
                folded_unit = _fold(effective_unit)
                required_ml = (_VOLUME.get(folded_unit, 0) or 0) * (effective_amount or 0)
                package_grams = ((_MASS.get(_fold(package_unit or ""), 0) or 0)
                                 * (package_amount or 0))
                if (is_dry_spice(ingredient)
                        and 0 < required_ml <= 30 and package_grams >= 15):
                    count, exact = 1, True
                elif (is_thick_paste(ingredient) and required_ml > 0
                        and required_ml * PASTE_MAX_DENSITY_G_PER_ML <= package_grams):
                    # Övre gräns, inte densitet: mängden ryms i EN burk vad
                    # pastan än väger (se THICK_PASTES).
                    count, exact = 1, True
                else:
                    # Fail-closed: en förpackning visas, men raden är osäker
                    # och hålls utanför säkra totaler och jämförelser.
                    count, exact = 1, False
            else:
                exact = True
            total = per_kg_cost if per_kg_cost is not None else count * unit_cost
            # RIMLIGHETSSPÄRREN, i motorn och inte bara i offline-auditen.
            # Auditen visste sedan länge att 538 kr för 400 g rostbiff var
            # fel; price_item prissatte det ändå och skickade talet vidare
            # som en SÄKER rad. Nu blir en orimlig rad osäker i stället för
            # dyr - samma mekanism som gissade paketantal redan använder.
            unreasonable = unreasonable_row({
                "totalCost": total, "packages": count,
                "perKg": per_kg_cost is not None, "weightPriced": weight_priced,
                "packageSize": product.size, "packageAmount": package_amount,
                "packageUnit": package_unit,
                "comparisonPrice": getattr(price, "unit_price", None)})
            if unreasonable:
                exact = False
            # EXAKT SLÅR ESTIMAT i kandidatvalet. En gissad "1 förpackning"
            # ser billig ut och vann annars över korrekt räknade varor - det
            # var så "Smör-&rapsolja Flytande" (ml, gissat antal) slog
            # riktigt smör (g, exakt) för ett smörbehov i gram. Priset
            # avgör först INOM samma exakthetsklass.
            candidate_rank = (0 if exact else 1, total)
            if best is None or candidate_rank < best_rank:
                best_rank = candidate_rank
                best = {
                    "productId": product.id,
                    # GTIN identifierar VARAN, inte butikens artikelnummer.
                    # Hushållet använder den som radnyckel så samma Arla
                    # Mellanmjölk blir EN rad även när två personer lägger
                    # in den från varsin telefon.
                    "gtin": product.gtin,
                    "productName": product.name,
                    "brand": product.brand,
                    # Carried through so a caller can see WHY this product was
                    # accepted for this ingredient - the aisle is the evidence.
                    "category": product.category,
                    # P07a: varför den här produkten. Direkt mot ingrediensen,
                    # annars via det alias som släppte in den (_candidates).
                    "matchRule": _explain_chosen(product, ingredient).as_dict(),
                    "imageUrl": product.image_url,
                    "packageSize": product.size,
                    # Varifrån förpackningsuppgiften kommer (DABAS_VERIFIED /
                    # PROVIDER_VERIFIED / NORMALIZED) - UI:t anger Dabas som
                    # källa när den faktiskt använts, aldrig annars.
                    "packageSource": product.package_source,
                    "packageAmount": package_amount,
                    "packageUnit": package_unit,
                    # Lösviktsmodellen: kostnaden är kr/kg × behov, inte
                    # paket × styckpris. Sant och märkt.
                    "perKg": per_kg_cost is not None,
                    "packages": count,
                    "unitPrice": unit_cost,
                    "totalCost": round(total, 2),
                    # Viktvara: ordinarie/kampanj visas per PAKET (kr/kg ×
                    # cirkavikt) så listan aldrig blandar kilopris och
                    # paketpris i samma rad; kilopriset finns i comparisonPrice.
                    "regularPrice": _per_pack(getattr(price, "regular_price", None), pack_kg),
                    "campaignPrice": _per_pack(getattr(price, "campaign_price", None), pack_kg),
                    "memberPrice": _per_pack(getattr(price, "member_price", None), pack_kg),
                    "comparisonPrice": getattr(price, "unit_price", None),
                    "weightPriced": weight_priced,
                    "fetchedAt": getattr(price, "fetched_at", None),
                    "exactPackaging": exact,
                    # Varför raden är osäker när den är det av rimlighetsskäl
                    # (row_cost / package_count / kilo_price_as_pack_price) -
                    # så en flagga går att följa upp i stället för att bara
                    # vara ett nej. None när raden är rimlig.
                    "unreasonable": unreasonable,
                    # Vilken NIVÅ priset är: verifierat i just den här butiken
                    # eller kedjans referenspris. Går hela vägen till UI:t.
                    "priceTier": getattr(price, "tier", "VERIFIED_STORE_PRICE"),
                    "priceSource": getattr(price, "source", None),
                    "verifiedAt": getattr(price, "verified_at", None) or getattr(price, "fetched_at", None),
                }
        return best

    def price_list(self, items: list[dict], chain: str, store_id: int, pantry: dict | None = None) -> dict:
        """Prices a whole (already week-aggregated) shopping list.

        items: [{"name": "Kycklingfilé", "amount": 600, "unit": "g"}, ...]

        The returned coverage is the honest part: a total covering 12 of 20
        items is NOT comparable with one covering 20 of 20, and the caller
        must be able to see that rather than comparing the bare numbers."""
        pantry = pantry or {}
        matched, missing = [], []
        total = 0.0

        for item in items:
            name = item.get("name") or item.get("namn") or ""
            amount = float(item.get("amount") or item.get("total") or 0)
            unit = item.get("unit") or "st"

            # Avdraget görs i RADENS enhet via riktig konvertering - 50 ml
            # grädde hemma nollade annars en hel literrad ("1 - 50 = köps
            # inte"), och skräpvärden (icke-tal) 500:ade hela prissättningen.
            # Veckat uppslag: {"ris": 500} ska träffa varan "Ris" - exakt
            # skiftlägeskänslig likhet lät skafferiet tyst sluta dra av.
            pantry_value = pantry.get(name)
            if pantry_value is None and pantry:
                folded_name = _fold(name)
                for pantry_key, value in pantry.items():
                    if _fold(str(pantry_key)) == folded_name:
                        pantry_value = value
                        break
            raw_at_home, pantry_unit = pantry_entry(pantry_value)
            at_home = 0.0
            if raw_at_home > 0:
                converted = convert_amount(raw_at_home, pantry_unit or _assumed_pantry_unit(unit), unit)
                # Ojämförbara enheter (gram hemma mot en styckrad): inget
                # avdrag - hellre att varan står kvar än att den försvinner
                # på en gissning. "Potatis 1000 g" mot receptets "Potatis
                # 4 st" drog förut av 1 000 STYCK och tog bort potatisen ur
                # både listan och totalen.
                at_home = converted if converted is not None else 0.0
            needed = max(0.0, amount - at_home)
            if needed <= 0:
                continue  # already in the pantry - costs nothing, isn't missing

            best = self.price_item(name, needed, unit, chain, store_id)
            if best is None:
                missing.append({"name": name, "amount": needed, "unit": unit})
                continue
            row = {"name": name, "neededAmount": needed, "neededUnit": unit, **best}
            if best.get("exactPackaging", True):
                total += best["totalCost"]
            else:
                # SÄKRA TOTALER. Ett gissat paketantal får inte in i butikens
                # totalsumma - raden behåller produkt och styckpris men dess
                # radtotal är ärligt okänd, och en osäker rad kan aldrig
                # avgöra vilken butik som är billigast.
                row["totalCost"] = None
                row["rowUncertain"] = True
            matched.append(row)

        requested = len(matched) + len(missing)
        uncertain_rows = sum(1 for item in matched if not item.get("exactPackaging", True))
        return {
            "chain": chain,
            "storeId": store_id,
            # En tom eller skafferitäckt lista kostar ärligt 0 kr. Men finns
            # matchade rader där INGEN är säker är totalsumman okänd - "0 kr"
            # vore ett pris, och det vore fel.
            "totalCheckoutCost": (None if matched and not any(
                row.get("totalCost") is not None for row in matched)
                else round(total, 2)),
            # SUMMAN ÄR ETT GOLV, INTE ETT TAL. Det här var det saknade
            # begreppet: systemet kunde säga "den här RADEN vet vi inte", men
            # inte "den här SUMMAN är minst X". Följden var att rubriksiffran
            # presenterades som exakt medan tre msk-rader (honung, olivolja,
            # tomatpuré) bidrog med noll kronor - användaren budgeterade 640
            # och betalade 700.
            #
            # Golv gäller så fort NÅGON rad saknar radtotal: en osäker rad
            # (känt pris, gissat antal) eller en helt omatchad vara. Båda gör
            # kassan högre än summan, aldrig lägre. uncertainRows är de
            # första - de som har en produkt men inget antal - så UI:t kan
            # säga "minst 640 kr + 3 varor utan säkert antal".
            "totalIsFloor": bool(uncertain_rows or missing),
            "uncertainRows": uncertain_rows,
            "matchedItems": matched,
            "missingItems": missing,
            # Ett paketantal som GISSADES till 1 (enheterna gick inte att
            # jämföra) är inte ett säkert pris: det räknas som estimat och
            # hålls utanför täckningen och Billigast-underlaget. Hellre en
            # kedja som ärligt inte kan jämföras än en som vinner på en
            # underskattad gissning.
            "realPriceItems": sum(1 for item in matched if item.get("exactPackaging", True)),
            "estimatedItems": uncertain_rows,
            "totalItems": requested,
            "coveragePercent": (round(100 * sum(1 for item in matched if item.get("exactPackaging", True)) / requested)
                                if requested else 0),
            # Prisnivåerna bakom totalen. pricingBasis säger vad jämförelsen
            # vilar på: VERIFIED (alla rader butiksverifierade), REFERENCE
            # (bara kedjans referenspriser) eller MIXED - så UI:t kan säga
            # "Billigast bland dina valda butiker" respektive "Billigast
            # enligt aktuella referenspriser" utan att gissa.
            "priceTiers": {
                "verified": sum(1 for item in matched if item.get("priceTier") == "VERIFIED_STORE_PRICE"),
                "reference": sum(1 for item in matched if item.get("priceTier") == "REFERENCE_PRICE"),
            },
            "pricingBasis": _pricing_basis(matched),
        }
