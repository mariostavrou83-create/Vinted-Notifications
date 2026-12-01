"""Close design matches to the owner's actual Vinted search collection."""

import re
from collections import defaultdict
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from vinted_scraper_styles import words


# Each item must supply the garment and a distinguishing cut, construction or
# material. Each guide must explicitly target the same garment family.
RULES = {
    "afghan_coat": ("afghan|penny lane|shearling", (
        ("afghan|penny lane", "coat|jacket"), ("fur trim|shearling trim", "suede|embroidered", "coat|jacket"))),
    "fur_hood_bomber": ("fur hood|fur trim|bomber|short puffer", (
        ("fur hood|fur hooded|fur trim", "bomber|jacket|puffer", "fitted|short|cropped|ribbed|cinched|bomber"),)),
    "leather_jacket": ("leather|biker", (
        ("genuine leather|real leather|suede|100 leather", "jacket|bomber", "fitted|biker|racer|cropped|bomber|funnel neck"),)),
    "utility_jacket": ("funnel|utility|cargo jacket|short puffer|peacoat", (
        ("funnel neck|stand collar|high collar|utility|cargo|military", "jacket|bomber|zip top", "asymmetric|fitted|cropped|buckle|ribbed|pinstripe|multiple pockets"),
        ("short|cropped|fitted|cinched", "puffer|peacoat|pea coat", "belted|double breasted|fur trim|buckle|ribbed"))),
    "graphic_mesh_top": ("graphic|mesh|tattoo|printed|artwork", (
        ("graphic|tattoo|placement print|artwork|contrast panels|patchwork|embroidered", "mesh|sheer|fitted|asymmetric", "top|tee|shirt|blouse|vest|cami"),
        ("glitter|rhinestone|beaded", "graphic|print", "baby tee|fitted tee|asymmetric top"))),
    "asymmetric_vest": ("asymmetric|asymmetry|shaped|fitted tops", (
        ("asymmetric|asymmetrical|uneven hem", "vest|cami|tank|waistcoat"),)),
    "lace_cami": ("babydoll|camis|cami|milkmaid|lace tops", (
        ("babydoll|baby doll|empire seam|empire waist|gathered underbust", "cami|top|vest|halter", "lace|polka dot|tie back|peplum|ruched|gathered"),
        ("lace trim|lace insert|contrast lace", "cami|vest|halter", "paisley|patchwork|beaded|structured|empire|asymmetric|mesh"))),
    "structured_top": ("corset|bustier|camis|fitted tops|evening tops|babydoll", (
        ("corset|bustier|boned bodice", "lace up|boned|boning|jewelled|beaded|rhinestone|embroidered|ruched|lace corset"),)),
    "beaded_halter": ("halter|embellished|beaded|evening", (
        ("beaded|rhinestone|diamante|sequin|jewelled", "halter|halter neck|halterneck|cami", "draped|asymmetric|lace|silk|satin|fitted|tie back"),)),
    "cowl_top": ("cowl|keyhole|knitwear|knit|square neck", (
        ("cowl|cowl neck|keyhole|bardot|fold over", "cable|side button|beaded|contrast lace|ruched|fitted", "top|jumper|knit|sweater|cardigan"),)),
    "crochet_bolero": ("knitwear|crochet|cardigan|bolero|pointelle", (
        ("crochet|crocheted|pointelle", "bolero|shrug"),
        ("crochet|crocheted|pointelle", "cardigan", "beaded|embroidered|lace up|ribbon tie|wrap|tie front"))),
    "ralph_zip": ("zip knit|knitted zip|zip jackets|full zip", (
        ("knitted|cable knit|ribbed knit|cotton knit|wool knit", "zip|zip up|full zip|zip through|zip front", "cardigan|hoodie|jacket|jumper|top"),)),
    "ralph_feminine": ("baby pink|feminine fitted knit|cable knit cardigan", (
        ("baby pink|light pink|pink", "cable knit|pointelle|peplum", "fitted|cardigan|jumper|sweater"),)),
    "patchwork_zip_knit": ("zip knit|knitted zip|patchwork|knitwear", (
        ("patchwork|mixed knit", "zip|zip up|zip through|zip front", "knit|cardigan|jumper|sweater"),)),
    "shaped_dress": ("mesh and asymmetric dress|shaped mesh dress|milkmaid|crochet and floaty dress|silk dress|occasion", (
        ("mesh|slinky jersey|silk|jersey", "layered|handkerchief|asymmetric|one shoulder|draped|rhinestone|ruched", "dress|mini|maxi"),
        ("milkmaid|cowl|corset|cut out|cutout|cut outs", "contrast lace|rhinestone|structured|ruched|embroidered|shirred|beaded", "dress|mini|maxi"))),
    "shaped_skirt": ("shaped midi skirt|low rise|asymmetric skirt|mesh skirt", (
        ("tiered|handkerchief|hanky hem|asymmetric|bias cut", "midi|maxi|skirt", "mesh|lace|low rise|patchwork|ruched"),)),
    "shaped_trousers": ("pinstripe flare|cargo capri|fold over|flared", (
        ("pinstripe|pinstriped|pin stripe", "flare|flares|flared|bootcut"),
        ("fold over waistband|foldover waistband", "flare|flares|flared"),
        ("cargo|utility|multi pocket", "capri|capris", "fitted|cropped|side pocket|buckle|drawstring"))),
}

FUR_OR_LEATHER = {"afghan_coat", "fur_hood_bomber", "leather_jacket", "utility_jacket"}
REJECTED_LABELS = {
    "motel", "motel rocks", "motelrocks", "misspap", "tu", "boohoo", "shein",
    "pretty little thing", "prettylittlething", "primark", "missguided",
}
AMBIGUOUS_BRANDS = {"", "no brand", "unbranded", "not specified", "other"}
GENERIC_GUIDE_LABELS = {"named brands", "high street labels", "y2k style", "home only"}


def normalise(value):
    return " ".join(words(value or ""))


def _phrases(value):
    terms = "|".join(re.escape(x) for x in value.split("|"))
    return re.compile(r"\b(?:" + terms + r")\b")


SIGNATURES = {
    family: (_phrases(hint), tuple(tuple(_phrases(group) for group in look) for look in signatures))
    for family, (hint, signatures) in RULES.items()
}
UNCERTAIN = re.compile(r"\b(?:inspired by|style like|dupe for|similar to|no|not|without)\b")


def _positive(pattern, field):
    return any(not UNCERTAIN.search(field[max(0, found.start()-23):found.start()])
               for found in pattern.finditer(field))


def excluded(title, brand):
    label, title = normalise(brand), normalise(title)
    return (
        label in REJECTED_LABELS
        or any(title == banned or title.startswith(banned + " ") for banned in REJECTED_LABELS)
        or bool(re.search(r"\bmotel\s*rocks\b", label + " " + title))
    )


@dataclass(frozen=True)
class Guide:
    id: int
    title: str
    brand: str
    cap: int | None


def read_guides(conn):
    rows = conn.execute("""SELECT q.id, q.query, q.query_name, d.display_name, d.style_alert_cap, b.max_total
        FROM queries q LEFT JOIN finder_buy_guides d ON d.query_id=q.id
        LEFT JOIN vinted_search_budgets b ON b.query_id=q.id
        LEFT JOIN search_dashboard s ON s.query_id=q.id
        LEFT JOIN search_platforms p ON p.query_id=q.id
        WHERE COALESCE(s.archived,0)=0 AND COALESCE(p.vinted_enabled,1)=1""")
    guides = defaultdict(list)
    for query_id, url, title, display, style_cap, budget in rows:
        title = title or display or ""
        named, separator, suffix = re.sub(r"^\s*\d+[. ]+\s*", "", title).partition(" - ")
        name = normalise(named)
        try:
            filters = parse_qs(urlsplit(url or "").query)
        except ValueError:
            continue
        has_brand = bool(filters.get("brand_ids[]") or filters.get("attribute_ids[brand]"))
        brand = name if separator and has_brand and name not in GENERIC_GUIDE_LABELS else ""
        if has_brand and not brand and name not in GENERIC_GUIDE_LABELS:
            continue
        target = normalise(suffix if separator else title)
        caps = [cap for cap in (style_cap, budget) if type(cap) is int and cap > 0]
        guide = Guide(query_id, title, brand, min(caps, default=None))
        for family, (hints, _) in SIGNATURES.items():
            if hints.search(target):
                guides[family].append(guide)
    return guides


def _same_brand(guide, item, title):
    if not guide:
        return True
    if item in AMBIGUOUS_BRANDS:
        return title.startswith(guide + " ") and not UNCERTAIN.search(title[len(guide):len(guide)+20])
    return item == guide or (guide == "ralph lauren" and item == "polo ralph lauren")


def close_match(title, description, brand, total, origin_id, guides):
    title, brand = normalise(title), normalise(brand)
    fields = (title, *(normalise(fragment) for fragment in re.split(r"[.!?\n]", description)[:12]))
    matches = []
    for family, options in guides.items():
        identity = title if brand in AMBIGUOUS_BRANDS else brand
        if family.startswith("ralph_") and "ralph lauren" not in identity:
            continue
        if family == "ralph_zip" and re.search(r"\b(?:half|quarter|partial) zip\b", title):
            continue
        signatures = SIGNATURES[family][1]
        if not any(all(_positive(pattern, field) for pattern in signature)
                   for signature in signatures for field in fields if field):
            continue
        for guide in options:
            if not _same_brand(guide.brand, brand, title):
                continue
            fallback_cap = 2000 if family in FUR_OR_LEATHER else 1500
            if total > (guide.cap or fallback_cap):
                continue
            score = (int(bool(guide.brand)), int(origin_id == guide.id), -total, -guide.id)
            matches.append((score, family, guide))
    return max(matches, key=lambda match: match[0], default=None)
