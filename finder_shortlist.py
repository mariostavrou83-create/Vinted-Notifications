"""A read-only review of Vinted alerts already delivered by personal Finder."""

import json
import os
import re
from types import SimpleNamespace

import vinted_budget
import vinted_scraper_styles as scraper
import finder_archive_style as archive_style
from alert_images import safe_listing_photo
from vinted_home_feed import item_url
from vinted_home_looks import matching_looks
from vinted_home_sizes import over_limit

PREP_ALLOWANCE = 300
NOVEMBER_RESERVE = 500
MIN_PROFIT = 1500
HIGH_PROFIT = 2000
MIN_STOCK_PROFIT = 800
ROWS_PER_PAGE = 24
FILTERS = (
    ("all", "All picks"),
    ("profit", "£15+ potential"),
    ("vintage", "Vintage & Y2K"),
    ("stock", "Good stock"),
)
NOVEMBER_FILTERS = (
    ("all", "All picks"),
    ("profit", "£20+ potential"),
    ("standout", "Standout pieces"),
)

STYLE_NAMES = {
    "graphic_blazer": "Graphic-print jersey or stretch blazer",
    "crochet_bolero": "Crochet bolero or shrug",
    "military_waistcoat": "Detailed military waistcoat",
    "asymmetric_vest": "Asymmetric vest or cami",
    "embellished_dress": "Embellished cut-out or shaped dress",
    "patchwork_zip_knit": "Patchwork zip knit",
    "embellished_cardigan": "Embellished crochet or lace cardigan",
    "afghan_coat": "Penny Lane or Afghan coat",
    "fur_hood_bomber": "Fitted fur-hood outerwear",
    "leather_jacket": "Shaped leather jacket",
    "funnel_jacket": "Fitted funnel-neck jacket",
    "utility_jacket": "Fitted utility jacket",
    "peacoat": "Shaped double-breasted coat",
    "graphic_mesh_top": "Graphic mesh or stretch top",
    "mesh_top": "Distinctive mesh top",
    "lace_bell_top": "Lace blouse with shaped sleeves",
    "lace_cami": "Detailed babydoll or lace cami",
    "beaded_halter": "Beaded or embellished halter",
    "beaded_evening_top": "Beaded evening top",
    "embellished_top": "Embellished fairy or occasion top",
    "structured_top": "Structured corset or bustier",
    "cowl_top": "Draped neckline or keyhole top",
    "layered_henley": "Fitted layered Henley",
    "herringbone_blazer": "Herringbone blazer",
    "embroidered_blazer": "Fitted embroidered blazer",
    "pinstripe_blazer": "Fitted pinstripe tailoring",
    "ralph_zip": "Ralph Lauren full-zip knit or fitted layer",
    "ralph_cable": "Ralph Lauren cable-knit cardigan",
    "ralph_feminine": "Ralph Lauren shaped pink knit",
    "cable_knit": "Cable-knit jumper or cardigan",
    "zip_knit": "Fitted or detailed zip knit",
    "fine_cardigan": "Tie-front or pointelle cardigan",
    "mesh_midi": "Detailed mesh midi skirt",
    "shaped_skirt": "Shaped or asymmetric midi skirt",
    "sport_capri": "Cropped track trousers",
    "foldover_flares": "Fold-over waistband flares",
    "shaped_trousers": "Tailored flares or utility capris",
    "shaped_dress": "Shaped mesh or jersey dress",
}

# Distinctive cuts from the collector and the owner's reference wardrobe.
# Existing Home construction rules supply the other styles.
ADDITIONAL_LOOKS = tuple({
    "funnel_jacket": (("funnel neck|stand collar", "fitted|cropped|cinched|bomber"),),
    "leather_jacket": (("leather|suede", "bomber|biker|racer|fitted jacket"),),
    "utility_jacket": (("utility jacket|military jacket", "fitted|cropped|waist|embroidered|camo"),),
    "graphic_mesh_top": (("graphic|tattoo|floral|placement print|face print", "mesh|stretch", "top|blouse|tee"),),
    "lace_bell_top": (("lace|lace blouse", "bell sleeve|bell sleeves|flared sleeves", "top|blouse"),),
    "beaded_halter": (("beaded|beading|sequin|sequins|sequinned|embroidered", "halter|halterneck|halter neck"),),
    "embellished_top": (("beaded|sequinned|embroidered", "fairy|ruffled|asymmetric|lace up|tie back", "top|cami|blouse"),),
    "structured_top": (("corset|bustier|strapless", "boned|boning|lace up|structured|panelled|satin|beaded"),),
    "herringbone_blazer": (("herringbone", "blazer"),),
    "embroidered_blazer": (("embroidered", "fitted|shaped", "blazer"),),
    "pinstripe_blazer": (("pinstripe|pin striping|pin striped|pinstriped", "blazer|jacket", "fitted|waisted|cropped"),),
    "cable_knit": (("cable knit|cableknit|cabled", "jumper|cardigan|sweater"),),
    "mesh_midi": (("mesh", "midi", "skirt", "lace|floral|asymmetric|layered|tiered|ruffled"),),
    "shaped_skirt": (("skirt|skort", "midi|maxi", "asymmetric|asymmetrical|bias cut|hanky hem|tiered|ruffle hem"),),
    "sport_capri": (("capri|capris|cropped|3 4 length", "track pants|track trousers|track bottoms|climacool"),),
}.items())
NOVEMBER_LOOKS = tuple({
    "graphic_blazer": (("graphic|playing card|playing cards|placement print", "jersey|stretch", "blazer|tailored jacket"),),
    "crochet_bolero": (("crochet|crocheted|openwork|pointelle", "bolero|shrug"),),
    "military_waistcoat": (("military|marching band|hussar", "velvet|brocade|embroidered|braided", "waistcoat|vest|gilet"),),
    "asymmetric_vest": (("asymmetric|asymmetrical|uneven hem", "vest|tank top|waistcoat|cami"),),
    "embellished_dress": (("rhinestone|rhinestones|diamante|beaded|sequins|embellished", "cutout|cut out|draped|asymmetric|asymmetrical|bodycon", "dress"),),
    "leather_jacket": (("genuine leather|real leather|suede", "fitted|biker|racer|cropped", "jacket|bomber"),),
    "funnel_jacket": (("funnel neck|stand collar", "biker|racer", "jacket|bomber"),),
    "patchwork_zip_knit": (("patchwork|mixed knit", "zip|zip up|full zip|zip through|zip front", "knit|cardigan|jumper|sweater"),),
    "embellished_cardigan": (("beaded|embroidered|diamante|embellished", "crochet|pointelle|openwork|lace", "cardigan|shrug|bolero"),),
}.items())
Y2K_CUTS = {
    "afghan_coat", "fur_hood_bomber", "leather_jacket", "funnel_jacket",
    "graphic_mesh_top", "mesh_top", "lace_bell_top", "lace_cami",
    "beaded_halter", "embellished_top", "structured_top", "layered_henley", "mesh_midi",
    "shaped_skirt", "foldover_flares", "shaped_dress",
}
OUTERWEAR = {
    "afghan_coat", "fur_hood_bomber", "leather_jacket", "funnel_jacket",
    "utility_jacket", "peacoat", "herringbone_blazer", "embroidered_blazer", "graphic_blazer",
}
STANDOUT_LOOKS = Y2K_CUTS | {
    "beaded_evening_top", "embroidered_blazer", "fine_cardigan", "pinstripe_blazer",
    "ralph_cable", "ralph_feminine", "ralph_zip", "sport_capri", "utility_jacket",
} | {key for key, _ in NOVEMBER_LOOKS}
ERA_PATTERN = r"(?:vintage|y2k|(?:19)?[789]0s|(?:20)?00s|old label)"
PERIOD = re.compile(rf"\b{ERA_PATTERN}\b")
PERIOD_STYLE = r"(?:inspired(?: by)?|style|vibes?|look|aesthetic|effect|wash)"
RISKS = re.compile(
    r"\b(faux leather|pu leather|vegan leather|fake leather|leatherette|pleather|"
    r"replica|counterfeit|dupe|damaged|stained|stains?|rips?|holes?|bobbling|"
    r"missing beads|broken zip|needs repair)\b"
)
TAG_START = re.compile(r"#|\b(?:styled with|paired with|search tags|tags|keywords)\s*:", re.IGNORECASE)


def clean(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else ""


def normalise(value):
    return " ".join(scraper.words(value))


def positive(pattern, field):
    for match in pattern.finditer(field):
        before = field[:match.start()].split()[-3:]
        if not {"not", "no", "without", "non", "never"}.intersection(before):
            return True
    return False


def listed_period(field):
    field = re.sub(
        rf"\b{PERIOD_STYLE} (?:the )?{ERA_PATTERN}\b|\b{ERA_PATTERN} {PERIOD_STYLE}\b",
        "", field,
    )
    return positive(PERIOD, field)


def object_from_json(value):
    try:
        obj = json.loads(value or "{}")
    except (ValueError, TypeError):
        return {}
    return obj if isinstance(obj, dict) else {}


def pence(value, minimum=0, maximum=100000):
    return type(value) is int and minimum <= value <= maximum


def sale_references():
    # Only rounded price and count per comparable style are stored on the
    # private service. The workbook, photos and sales rows stay off the repo.
    raw = os.environ.get("MSJ_SHORTLIST_SALES", "")
    if len(raw) > 6000:
        return {}
    return object_from_json(raw)


def similar_sale(looks, brand, references, *, branded_only=False):
    branded, general = [], []
    for key in looks:
        for prices, index, minimum in ((branded, f"{key}:{brand}", 1), (general, key, 2)):
            example = references.get(index)
            if (
                isinstance(example, list) and len(example) == 2
                and pence(example[0], 100, 50000)
                and pence(example[1], minimum, 100)
            ):
                prices.append(tuple(example))
    return min(branded if branded_only else branded or general, default=None)


def estimate_total(details, row, price):
    stored = details.get("budget")
    total = stored.get("total") if isinstance(stored, dict) else None
    if isinstance(stored, dict) and stored.get("item") == price and pence(total, price):
        return total
    postage = row["postage"]
    estimate = vinted_budget.estimate(
        SimpleNamespace(price=row["price"], currency="GBP"),
        {"vinted_postage_estimate": postage if pence(postage, 0, 10000) else vinted_budget.DEFAULT_POSTAGE},
        display=True,
    )
    return estimate["total"]


def shortlist_entry(row, references, *, historical=False, margin_floor=None, archive_guides=None):
    url = item_url(row["url"], row["item_id"])
    title = clean(row["title"], 500)
    price = vinted_budget.money({"amount": row["price"], "currency_code": "GBP"})
    if not url or not title or price is None or not 0 < price <= 100000:
        return None
    details = object_from_json(row["payload"])
    home = details.get("home_discovery")
    home = home if isinstance(home, dict) else {}
    from_home = bool(home) or row["is_home"]
    brand = clean(details.get("brand"), 120)
    brand_key = normalise(brand)
    size = clean(details.get("size_title") or home.get("size_title"), 80)
    condition = normalise(clean(details.get("condition"), 60))
    desc = TAG_START.split(clean(details.get("description"), 900), maxsplit=1)[0]
    name = TAG_START.split(title, maxsplit=1)[0]
    label = normalise(name)
    garment = label.replace(brand_key, "", 1) if brand_key else label
    fields = (label, normalise(desc))
    if (
        over_limit(size, title)
        or re.search(r"\b(jeans|mens|men s|kids|children s|maternity)\b", garment)
        or condition in {"satisfactory", "fair", "poor"}
        or any(positive(RISKS, field) for field in fields)
    ):
        return None
    quality = scraper.brand_quality(name, desc, brand)
    if quality in {"blocked", "weak_high_street"}:
        return None
    if historical and archive_style.excluded(name, brand):
        return None

    additional = ADDITIONAL_LOOKS + NOVEMBER_LOOKS if historical else ADDITIONAL_LOOKS
    looks = set(matching_looks(name, desc, additional=additional))
    if "ralph lauren" not in brand_key:
        looks.difference_update({"ralph_cable", "ralph_zip", "ralph_feminine"})
    if quality == "period_high_street" and not looks:
        return None
    photo_match = home.get("reason") == "scraper_photo" and bool(row["reference_id"])
    guide_match = bool(row["guide_name"] or row["reference_id"])
    style = next((key for key in STYLE_NAMES if key in looks), None)
    period_claim = bool(looks and any(listed_period(field) for field in fields))
    vintage = period_claim or bool(looks & Y2K_CUTS)
    total = estimate_total(details, row, price)
    archive_match = None
    if archive_guides is not None:
        reason = home.get("reason")
        origin = row["query_id"] if not from_home or reason in {
            "also_saved_search", "scraper_photo", "scraper_look", "scraper_style",
        } else None
        archive_match = archive_style.close_match(name, desc, brand, total, origin, archive_guides)
        if not archive_match:
            return None
        style = archive_match[1]
    caps = [v for v in (row["style_cap"], row["max_total"]) if pence(v, 100)]
    # Require either a reference match or a recognisable shape at a trade price.
    default_cap = 2000 if looks & OUTERWEAR else 1800 if "ralph lauren" in brand_key else 1200
    stock_cap = min(caps, default=default_cap)
    within_buy_cap = not pence(row["max_buy"], 100) or price <= row["max_buy"]
    stock = bool(looks or photo_match) and total <= stock_cap and within_buy_cap

    resale = basis = None
    similar_brand = brand_key
    if brand_key == "ralph lauren" and "polo ralph lauren" in label:
        similar_brand = "polo ralph lauren"
    comparable = similar_sale(
        {style} if archive_match else looks, similar_brand, references, branded_only=historical,
    )
    if not historical and pence(row["resale_low"], 1000) and (guide_match or looks):
        resale, basis = row["resale_low"], "Low end of your buying guide"
    if comparable and (resale is None or comparable[0] <= resale):
        resale, count = comparable
        basis = f"From {count} similar completed sale{'s' if count != 1 else ''}"
    reserve = NOVEMBER_RESERVE if historical else PREP_ALLOWANCE
    profit = resale - total - reserve if resale is not None else None
    minimum_profit = margin_floor if margin_floor is not None else (HIGH_PROFIT if historical else MIN_PROFIT)
    high_margin = profit is not None and profit >= minimum_profit
    if profit is not None and profit < MIN_STOCK_PROFIT:
        stock = False
    standout = False
    if historical:
        guide_style = guide_match and home.get("reason") in {"scraper_look", "scraper_style"}
        standout = bool(archive_match or looks & STANDOUT_LOOKS or period_claim or photo_match or guide_style)
        if not (high_margin or standout):
            return None
    elif not (high_margin or vintage or stock):
        return None
    label = home.get("source_role")
    source = {"seller": "MSJ Home", "buyer": "Buying account Home"}.get(label, "Vinted Home") if from_home else "Saved search"
    photo = safe_listing_photo(row["photo_url"])
    extra_photos = details.get("photos")
    if not photo and isinstance(extra_photos, list):
        photo = next((safe for value in extra_photos[:5] if (safe := safe_listing_photo(value))), None)
    guide = archive_match[2] if archive_match else None
    return {
        "title": title,
        "brand": brand if brand_key not in {"not specified", "unbranded", "no brand"} else "",
        "size": size,
        "url": url,
        "photo": photo,
        "reference_id": row["reference_id"],
        "guide_name": guide.title if guide else (row["guide_name"] or (row["search_name"] if row["query_id"] else None)),
        "guide_id": guide.id if guide else None,
        "archive_rank": archive_match[0] if archive_match else (),
        "reason": "Matches your reference photos" if photo_match else (
            STYLE_NAMES.get(style) or ("Matches your buying guide" if standout else None)
        ),
        "source": source,
        "seen": row["seen_at"],
        "price": price,
        "total": total,
        "resale": resale,
        "basis": basis,
        "profit": profit,
        "needed": total + reserve + minimum_profit,
        "profit_band": HIGH_PROFIT if high_margin and profit >= HIGH_PROFIT else MIN_PROFIT if high_margin else 0,
        "vintage": vintage,
        "vintage_label": "Vintage listed" if period_claim else "Y2K cut",
        "stock": stock,
        "standout": standout,
    }


def buyer_comparison_picks(cards):
    """Review distinctive buying Home cards with completed-sale support."""
    references = sale_references()
    if not references:
        return []
    picks = []
    for card in cards:
        if card["also_seen_on_msj"] or card["already_alerted"]:
            continue
        price = vinted_budget.money({"amount": card["price"], "currency_code": "GBP"})
        protected = vinted_budget.money({"amount": card["total_price"], "currency_code": "GBP"})
        details = {
            "brand": card["brand"], "size_title": card["size"], "condition": card["condition"],
            "home_discovery": {"source_role": "buyer"},
        }
        if price is not None and protected is not None and protected >= price:
            details["budget"] = {"item": price, "total": protected + vinted_budget.DEFAULT_POSTAGE}
        row = {
            "item_id": card["item_id"], "title": card["title"], "url": card["url"],
            "price": card["price"], "photo_url": card["photo_url"], "seen_at": card["first_at"],
            "is_home": True, "payload": json.dumps(details), "reference_id": None,
            "guide_name": None, "style_cap": None, "max_total": None, "max_buy": None,
            "resale_low": None, "postage": None, "query_id": None, "search_name": None,
        }
        pick = shortlist_entry(row, references, historical=True, margin_floor=MIN_PROFIT)
        if pick and pick["standout"] and pick["profit_band"]:
            pick["listed_at"] = card["created_at"]
            picks.append(pick)
    return sorted(picks, key=lambda card: (card["profit"], card["seen"]), reverse=True)


def review(conn, start, end, selected, page, *, historical=False):
    """Read alert history without changing alert state or refreshing listings."""
    references = sale_references()
    timestamp = "a.sent_at" if historical else "a.found_at"
    reference = "a.reference_id" if historical else "COALESCE(d.reference_id,vg.reference_id,a.reference_id)"
    archive_guides = archive_style.read_guides(conn) if historical else None
    rows = conn.execute(
        f"""SELECT a.item_id,a.query_id,a.search_name,a.title,a.url,a.price,a.photo_url,{timestamp} AS seen_at,
                  substr(a.content,1,1)='🏠' AS is_home,v.payload,
                  {reference} AS reference_id,
                  vg.display_name AS guide_name,vg.style_alert_cap AS style_cap,
                  g.resale_low,g.max_buy,b.max_total,b.postage_estimate AS postage
           FROM alert_outbox a
           LEFT JOIN vinted_alert_details v ON v.item_id=a.item_id
           LEFT JOIN search_dashboard d ON d.query_id=a.query_id
           LEFT JOIN finder_buy_guides vg ON vg.query_id=a.query_id
           LEFT JOIN search_buying_guide g ON g.query_id=a.query_id
           LEFT JOIN vinted_search_budgets b ON b.query_id=a.query_id
           WHERE a.platform='vinted' AND a.currency='GBP' AND a.status='sent'
             AND a.user_status NOT IN ('pass','bought') AND {timestamp}>=? AND {timestamp}<?""",
        (start, end),
    ).fetchall()
    cards = [entry for row in rows if (entry := shortlist_entry(
        row, references, historical=historical, archive_guides=archive_guides,
    ))]
    counts = {
        "all": len(cards),
        "profit": sum(bool(card["profit_band"]) for card in cards),
        "vintage": sum(card["vintage"] for card in cards),
        "stock": sum(card["stock"] for card in cards),
        "standout": sum(card["standout"] for card in cards),
    }
    if selected == "profit":
        cards = [card for card in cards if card["profit_band"]]
    elif selected != "all":
        cards = [card for card in cards if card[selected]]
    if historical:
        cards.sort(key=lambda card: (
            card["profit_band"], card["profit"] if card["profit_band"] else 0,
            card["archive_rank"], card["seen"], card["url"],
        ), reverse=True)
    else:
        cards.sort(key=lambda card: (card["profit_band"], card["vintage"], card["seen"], card["url"]), reverse=True)
    pages = max(1, (len(cards) + ROWS_PER_PAGE - 1) // ROWS_PER_PAGE)
    page = min(page, pages)
    offset = (page - 1) * ROWS_PER_PAGE
    return cards[offset:offset + ROWS_PER_PAGE], counts, page, pages
