"""Judge whether a Vinted alert is worth buying, and learn from the owner's answers.

Resale figures are private. They come from ``MSJ_TASTE_GUIDE`` and never belong
in this repository. Without that setting nothing is judged or held back.
"""

import json
import logging
import math
import os
import re
import time
from types import SimpleNamespace

import db
import vinted_budget
from vinted_home_sizes import _XL

logger = logging.getLogger(__name__)

MIN_PROFIT = 1000
HELD = "held"
LOOKBACK = 2 * 86400
PER_PAGE = 24

# Order matters: the first garment found in a title wins.
GARMENTS = (
    ("gilet", r"gill?ets?|body ?warmers?|sleeveless (?:puffer|jacket|coat)"),
    ("waistcoat", r"waist ?coats?"),
    ("blazer", r"blazers?"),
    ("jacket", r"jackets?|coats?|parkas?|bombers?|puff[ae]rs?|afg[h]?ans?|penny lane|peacoats?|trench|aviator|biker|manteau|anorak|mac"),
    ("capri", r"capris?|3 4 (?:length|trousers|leggings|track)|cropped (?:trousers|track)"),
    ("bottoms", r"jeans?|joggers?|leggings?|trousers?|shorts?|pants?|sweatpants|flares|bottoms|tracksuits?|pyjamas?"),
    ("skirt", r"skirts?|skorts?"),
    ("hoodie", r"hood(?:ies?|ys?|ed)|zip(?:py|per)?[ -]?(?:up|hoodie)?|fleeces?"),
    ("cardigan", r"cardigans?|cardis?|shrugs?|boleros?"),
    ("jumper", r"jumpers?|sweaters?|sweatshirts?|knit(?:ted|wear)?|pullovers?|crewneck"),
    ("dress", r"dress(?:es)?|playsuits?|jumpsuits?"),
    ("top", r"tops?|camis?|camisoles?|t ?shirts?|tees?|shirts?|blouses?|vests?|henley|halter(?: ?neck)?|corsets?|bustiers?|polos?|tunics?|bodysuits?"),
)
DETAILS = (
    ("afghan", r"afg[h]?ans?|penny lane|sheepskin|shearling"),
    ("fur", r"fur|furry|fluff(?:y)?|sherpa|borg|teddy|hairy|fauxfur|fur[ -]?(?:trim|hood|lined)"),
    ("leather", r"leather|suede"),
    ("style", r"military|utility|cargo|funnel|biker|moto|bomber|aviator|racer|high neck|corduroy|cord|drummer|peacoat|cropped|fitted"),
    ("embellished", r"sequin(?:s|ed|ned)?|bead(?:s|ed|ing)?|embellished|diamant[eé]|rhinestones?|embroidered|crochet|lace up|patchwork|graphic"),
    ("cable", r"cable"),
)
BRANDS = (
    ("ralph lauren", r"ralph lauren|raplh lauren|lrl ?polo"), ("hollister", r"hollister|holl?ister|holster"),
    ("abercrombie", r"abercrombie|a ?& ?f"), ("jane norman", r"jane norman|jane normal"),
    ("bench", r"bench"), ("morgan", r"morgan"), ("save the queen", r"save the queen"),
    ("cop copine", r"cop ?\.? ?copine"), ("adidas", r"adidas"), ("miss sixty", r"miss sixty"),
    ("diesel", r"diesel"), ("superdry", r"super ?dry"), ("per una", r"per una"),
    ("karen millen", r"karen mill[ea]n"), ("river island", r"river island"), ("next", r"next"),
    ("new look", r"new look"), ("topshop", r"top ?shop"), ("h&m", r"h ?& ?m|h m"), ("oasis", r"oasis"),
    ("roxy", r"roxy"), ("ed hardy", r"ed hardy"), ("desigual", r"desigual|disegual"), ("guess", r"guess"),
    ("allsaints", r"all ?saints"), ("pink", r"victoria s secret|vs pink|victoria secrets?"),
    ("true religion", r"true religion"), ("warehouse", r"warehouse"), ("monsoon", r"monsoon"),
)
WEAK = r"primark|atmosphere|esmara|george|tu|f ?& ?f|shein|boohoo|plt|prettylittlething|papaya|matalan|peacocks|zara|uniqlo|bershka|berska|fatface|fat face|joules|mango|stradivarius|pull ?& ?bear|temu|lidl|cotton traders|bonmarche|mountain warehouse"
JUNK = r"reserved|don t buy|do not buy|scammer|bundle|job lot|set of|x ?[2-9]|girls?|boys?|kids|child(?:ren)?(?: s)?|aged?|mens?|men s|maternity|stain(?:s|ed)?|damaged?|broken|needs cleaning|hole|holes|split|bobbl(?:ed|ing)|replica|dupe|pyjamas?"
PERIOD = r"vintage|y2k|2000 ?s|00 ?s|90 ?s|early 2000s"
STOP = frozenset(
    "size with from very good condition womens women ladies lady brand black white brown blue navy grey gray "
    "green cream pink beige medium small large this that worn once never excellent great lovely".split()
)


def _pattern(value):
    return re.compile(rf"(?<![a-z0-9])(?:{value})(?![a-z0-9])")


GARMENTS = tuple((key, _pattern(value)) for key, value in GARMENTS)
DETAILS = tuple((key, _pattern(value)) for key, value in DETAILS)
BRANDS = tuple((key, _pattern(value)) for key, value in BRANDS)
WEAK, JUNK, PERIOD = map(_pattern, (WEAK, JUNK, PERIOD))
SIZE_WORDS = re.compile(r"\bsize\s+(?:uk\s*)?\w+(?:\s*[-/]\s*\d+)?|\b(?:uk|eu)\s*\d+\b")


def enabled():
    return os.environ.get("MSJ_ALERT_TASTE", "0") == "1" and bool(guide())


def guide():
    """{"brand|garment|detail": pence}; "*" matches anything."""
    raw = os.environ.get("MSJ_TASTE_GUIDE", "")
    if not raw or len(raw) > 12000:
        return {}
    try:
        values = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(values, dict):
        return {}
    return {k: v for k, v in values.items()
            if k.count("|") == 2 and type(v) is int and 0 <= v <= 50000}


def install(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS alert_taste_feedback (
        item_id TEXT PRIMARY KEY, answer INTEGER NOT NULL CHECK(answer IN (0,1)),
        verdict INTEGER, features TEXT NOT NULL, answered_at REAL NOT NULL)""")


def _plain(value):
    return " ".join(re.sub(r"[^a-z0-9£&é]+", " ", (value or "").lower().replace("'", " ")).split())


def _first(table, *fields):
    for field in fields:
        for key, pattern in table:
            if pattern.search(field):
                return key
    return ""


def describe(title, brand="", search=""):
    """Read the garment, brand and standout detail from what an alert shows."""
    name, label, source = _plain(title), _plain(brand), _plain(search)
    garment = _first(GARMENTS, name)
    if garment in ("", "hoodie", "top") and "hoodie" not in name:
        # "Hollister zip up" from a jackets search is a jacket.
        fallback = _first(GARMENTS, source)
        garment = fallback if fallback in ("jacket", "gilet", "cardigan") or not garment else garment
    found = _first(BRANDS, label, name) or ("" if label and label not in ("not specified", "unbranded") else _first(BRANDS, source))
    words = sorted({w for w in name.split() if len(w) > 3 and w not in STOP and not w.isdigit()})[:12]
    return {
        "garment": garment, "detail": _first(DETAILS, name), "brand": found,
        "weak": bool(WEAK.search(label) or WEAK.search(name)) and not found,
        "period": bool(PERIOD.search(name)), "words": words,
        "faux_leather": bool(re.search(r"\b(?:faux|fake|pu|vegan|look) (?:leather|suede)", name)),
    }


def features(seen, query_id=None):
    brand, garment, detail = (seen[k] or "none" for k in ("brand", "garment", "detail"))
    out = [f"b:{brand}", f"g:{garment}", f"bg:{brand}|{garment}", f"gd:{garment}|{detail}"]
    if query_id:
        out.append(f"q:{query_id}")
    return out + [f"w:{word}" for word in seen["words"]]


_cache = {"key": None, "weights": {}}


def weights(conn):
    """Small, explainable log-odds per feature. Two answers are needed to count."""
    install(conn)
    key = (db.DB_PATH, *conn.execute(
        "SELECT COUNT(*),COALESCE(MAX(answered_at),0),COALESCE(SUM(answer),0) FROM alert_taste_feedback").fetchone())
    if _cache["key"] == key:
        return _cache["weights"]
    tally, totals = {}, [0, 0]
    for answer, raw in conn.execute("SELECT answer,features FROM alert_taste_feedback"):
        totals[answer] += 1
        for feature in set(json.loads(raw)):
            tally.setdefault(feature, [0, 0])[answer] += 1
    usual = math.log((totals[1] + 1) / (totals[0] + 1)) / 2
    learned = {f: (math.log((yes + 1) / (no + 1)) - usual) / 2
               for f, (no, yes) in tally.items() if yes + no >= 2}
    _cache.update(key=key, weights=learned)
    return learned


def resale(seen, prices):
    brand, garment, detail = seen["brand"], seen["garment"], seen["detail"]
    for key in (f"{brand}|{garment}|{detail}", f"{brand}|{garment}|*", f"*|{garment}|{detail}", f"*|{garment}|*"):
        if key in prices:
            value = prices[key]
            if key[0] == "*":
                if seen["weak"]:
                    value = value * 7 // 10
                elif seen["period"]:
                    value = value * 23 // 20
            if seen["faux_leather"] and detail == "leather":
                value = value * 3 // 4
            return value
    return None


def judge(title, brand, size, price, *, search="", query_id=None, total=None, learned=None, prices=None):
    prices = guide() if prices is None else prices
    item = vinted_budget.money({"amount": price, "currency_code": "GBP"})
    seen = describe(title, brand, search)
    result = {"good": False, "total": None, "resale": None, "profit": None, "reason": "",
              "score": -9.0, "features": features(seen, query_id)}
    if item is None:
        return dict(result, good=True, reason="Price not in pounds", score=0.0)
    if total is None:
        total = vinted_budget.estimate(SimpleNamespace(price=price, currency="GBP"), {}, display=True)["total"]
    result["total"] = total
    if _XL.search(size or "") or _XL.search(title or ""):
        return dict(result, reason="Size XL or bigger")
    blocked = JUNK.search(SIZE_WORDS.sub(" ", _plain(title)))
    if blocked:
        return dict(result, reason=f"Title says “{blocked.group()}”")
    expected = resale(seen, prices)
    if expected is None:
        result["reason"] = "Can't tell what it is from the title"
        base = -1.0
    else:
        profit = expected - total
        result.update(resale=expected, profit=profit)
        base = max(-2.0, min(2.0, (profit - MIN_PROFIT) / 500))
        what = " ".join(filter(None, (seen["brand"].title(), seen["detail"] if seen["detail"] != "style" else "", seen["garment"])))
        result["reason"] = (f"{what}: about £{expected // 100} resale" if profit >= MIN_PROFIT else
                            f"{what}: only about £{expected // 100} resale, so under £10 profit")
    learned = learned or {}
    parts = [(learned[f], f) for f in result["features"] if f in learned]
    shift = max(-3.0, min(3.0, sum(value for value, _ in parts)))
    score = base + shift
    good = score >= 0
    if parts and good != (base >= 0):
        result["reason"] += ". Your answers changed this to " + ("buy" if good else "skip")
    return dict(result, good=good, score=round(score, 2))


def _judge_row(row, learned, prices):
    try:
        details = json.loads(row["payload"] or "{}")
    except ValueError:
        details = {}
    budget = details.get("budget") if isinstance(details.get("budget"), dict) else {}
    total = budget.get("total") if type(budget.get("total")) is int else None
    home = details.get("home_discovery") or {}
    brand = details.get("brand") if isinstance(details.get("brand"), str) else ""
    size = details.get("size_title") or home.get("size_title") or ""
    return judge(row["title"], brand, size, row["price"], query_id=row["query_id"], total=total,
                 search=(row["search_name"] or "") if row["query_id"] else "", learned=learned, prices=prices), brand, size


_ROW = """SELECT a.item_id,a.query_id,a.search_name,a.title,a.price,a.currency,a.url,a.photo_url,a.found_at,
    a.status,v.payload FROM alert_outbox a LEFT JOIN vinted_alert_details v ON v.item_id=a.item_id"""


def _rows(cursor):
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def gate(conn, item_id):
    """Hold a weak alert back before delivery. A fault always lets alerts through."""
    if not enabled():
        return
    try:
        found = _rows(conn.execute(
            _ROW + " WHERE a.item_id=? AND a.platform='vinted' AND a.status IN ('pending',?)"
            " AND a.telegram_message_id IS NULL AND a.leased_until<=?", (str(item_id), HELD, time.time())))
        if not found or found[0]["currency"] != "GBP":
            return
        verdict, _, _ = _judge_row(found[0], weights(conn), guide())
        status = "pending" if verdict["good"] else HELD
        if status != found[0]["status"]:
            conn.execute("UPDATE alert_outbox SET status=?,error=? WHERE item_id=?",
                         (status, "" if verdict["good"] else verdict["reason"][:200], str(item_id)))
    except Exception:
        logger.exception("Good-or-bad check failed; alert sent as normal")


def answer(conn, item_id, yes, now=None):
    install(conn)
    found = _rows(conn.execute(_ROW + " WHERE a.item_id=? AND a.platform='vinted'", (str(item_id),)))
    if not found:
        return False
    verdict, _, _ = _judge_row(found[0], weights(conn), guide())
    conn.execute("""INSERT INTO alert_taste_feedback(item_id,answer,verdict,features,answered_at) VALUES (?,?,?,?,?)
        ON CONFLICT(item_id) DO UPDATE SET answer=excluded.answer,answered_at=excluded.answered_at""",
        (str(item_id), int(yes), int(verdict["good"]), json.dumps(verdict["features"]), now or time.time()))
    return True


def page(conn, view, now=None):
    """Recent unanswered picks, mixed so one busy search cannot fill the page."""
    now = now or time.time()
    install(conn)
    learned, prices = weights(conn), guide()
    rows = _rows(conn.execute(
        _ROW + """ WHERE a.platform='vinted' AND a.currency='GBP' AND a.found_at>=?
            AND a.item_id NOT IN (SELECT item_id FROM alert_taste_feedback) ORDER BY a.found_at DESC LIMIT 7000""",
        (now - LOOKBACK,)))
    cards, spare, used, counts = [], [], {}, {"buy": 0, "skip": 0}
    for row in rows:
        verdict, brand, size = _judge_row(row, learned, prices)
        group = "buy" if verdict["good"] else "skip"
        counts[group] += 1
        # XL and blocked titles are fixed rules, so there is nothing to ask.
        if group != view or verdict["score"] <= -9 or len(cards) >= PER_PAGE:
            continue
        card = dict(row, **verdict, brand="" if brand == "Not specified" else brand, size=size)
        source = row["query_id"] or ("home", tuple(verdict["features"][2:3]))
        used[source] = used.get(source, 0) + 1
        (cards if used[source] <= 2 else spare).append(card)
    cards += spare[:PER_PAGE - len(cards)]
    told = conn.execute("""SELECT COUNT(*),COALESCE(SUM(answer=verdict),0) FROM alert_taste_feedback""").fetchone()
    return cards, counts, {"answers": told[0], "agreed": told[1]}


def lessons(conn, limit=6):
    """What the answers have taught so far, in plain words."""
    good, bad = [], []
    for feature, value in sorted(weights(conn).items(), key=lambda pair: -abs(pair[1])):
        kind, _, name = feature.partition(":")
        if kind not in ("bg", "gd", "w") or abs(value) < 0.3 or "none" in name:
            continue
        (good if value > 0 else bad).append(name.replace("|", " "))
    return good[:limit], bad[:limit]
