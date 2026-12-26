"""Create one reviewed, fully paused search cohort without touching live work."""

import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import db
import vinted_keywords
from dashboard_store import normalize_url
from ebay_store import DEFAULTS
from search_settings import excluded_by, parse_exclusions, tokens

MAX_MANIFEST_BYTES = 400_000
COUNT = 100
FILTERS = {
    "brand": "brand_ids[]", "catalog": "catalog[]", "size": "size_ids[]",
    "status": "status_ids[]", "color": "color_ids[]", "material": "material_ids[]",
    "video_game_platform": "video_game_platform_ids[]",
}
SCHEMA = """CREATE TABLE IF NOT EXISTS search_draft_batches (
    batch_id TEXT PRIMARY KEY, manifest_sha TEXT NOT NULL, created_at REAL NOT NULL,
    summary TEXT NOT NULL)"""


def _text(value, maximum, label, *, empty=False):
    if (not isinstance(value, str) or len(value) > maximum
            or (not empty and not value.strip()) or "\x00" in value):
        raise ValueError(f"Invalid {label}.")
    return value.strip()


def _url(raw, keyword, maximum):
    """Keep only supported, explicitly supplied numeric catalogue filters."""
    normalized = normalize_url(_text(raw, 6000, "filter URL"))
    values = parse_qs(urlsplit(normalized).query, keep_blank_values=True)
    if values.get("price_from"):
        raise ValueError("Draft searches do not use minimum prices; remove price_from from the filter URL.")
    allowed = {"search_text", "price_from", "price_to", "currency", "order"}
    fields = []
    found = set()
    for name, legacy in FILTERS.items():
        direct = f"attribute_ids[{name}]"
        allowed.update((legacy, direct))
        supplied = values.get(legacy, []) + values.get(direct, [])
        if not supplied:
            continue
        identities = {part.strip() for value in supplied for part in value.split(",")}
        if (len(identities) > 100 or any(not re.fullmatch(r"[1-9][0-9]{0,19}", i)
                                       for i in identities)):
            raise ValueError("Catalogue filters must contain verified positive numeric IDs.")
        found.add(name)
        fields.extend((legacy, i) for i in sorted(identities, key=int))
    if set(values) - allowed or not {"brand", "catalog"} <= found:
        raise ValueError("Use a supported filter URL containing verified brand and category IDs.")
    if values.get("currency", ["GBP"]) != ["GBP"]:
        raise ValueError("Draft searches must use GBP.")
    if values.get("search_text") and values["search_text"] != [keyword]:
        raise ValueError("The URL search text must match the single keyword phrase or be absent.")
    fields.extend((('currency', 'GBP'), ('order', 'newest_first'),
                   ('price_to', f"{maximum / 100:.2f}")))
    return "https://www.vinted.co.uk/catalog?" + urlencode(fields)


def prepare(raw):
    """Validate the complete manifest before opening a write transaction."""
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_MANIFEST_BYTES:
        raise ValueError("Draft manifest is missing or too large.")
    try:
        manifest = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("Use a valid JSON draft manifest.") from None
    if (not isinstance(manifest, dict)
            or set(manifest) != {"schema_version", "batch_id", "folder_name",
                                 "expected_active_scheduler_ids", "entries"}
            or type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1):
        raise ValueError("Unknown draft manifest schema.")
    batch = manifest["batch_id"]
    if not isinstance(batch, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", batch):
        raise ValueError("Use a short unique draft batch ID.")
    folder = _text(manifest["folder_name"], 60, "review folder")
    active = manifest["expected_active_scheduler_ids"]
    if (not isinstance(active, list) or len(active) != 40
            or any(type(i) is not int or i == 0 for i in active) or len(set(active)) != 40):
        raise ValueError("The manifest must identify the forty current expanded searches.")
    entries = manifest["entries"]
    if not isinstance(entries, list) or len(entries) != COUNT:
        raise ValueError("A draft batch must contain exactly 100 entries.")
    prepared, ranks, identities, names = [], set(), set(), set()
    required = {"rank", "name", "filter_url", "keyword", "max_total_pence", "exclusions", "notes"}
    for row in entries:
        if (not isinstance(row, dict) or not required <= set(row)
                or set(row) - required - {"reference_source_id"}):
            raise ValueError("Each draft needs its rank, name, filters, keyword, budget, exclusions and notes.")
        rank = row["rank"]
        if type(rank) is not int or not 1 <= rank <= COUNT or rank in ranks:
            raise ValueError("Use each draft rank from 1 to 100 exactly once.")
        ranks.add(rank)
        name = _text(row["name"], 94, f"name for rank {rank}")
        keyword = _text(row["keyword"], 100, f"keyword for rank {rank}")
        words = vinted_keywords.parse(keyword)
        if words != [keyword] or any(ch in keyword for ch in (",", "\n", "\r", ";", "|")) or not tokens(keyword):
            raise ValueError(f"Rank {rank} needs exactly one keyword phrase; spaces are allowed.")
        maximum = row["max_total_pence"]
        if type(maximum) is not int or not 220 < maximum <= 100000:
            raise ValueError(f"Rank {rank} needs an all-in budget above £2.20 and at most £1,000.")
        blocks = row["exclusions"]
        if (not isinstance(blocks, list) or len(blocks) > 60
                or any(not isinstance(p, str) or len(p) > 60 or p != p.strip() for p in blocks)
                or parse_exclusions("\n".join(blocks)) != blocks
                or len({tuple(tokens(p)) for p in blocks}) != len(blocks)):
            raise ValueError(f"Rank {rank} needs up to sixty distinct exclusion phrases.")
        if excluded_by(keyword, blocks):
            raise ValueError(f"Rank {rank} excludes its own positive keyword phrase.")
        notes = _text(row["notes"], 800, f"notes for rank {rank}")
        source = row.get("reference_source_id")
        if source is not None and (type(source) is not int or source <= 0):
            raise ValueError(f"Rank {rank} has an invalid reference source.")
        url = _url(row["filter_url"], keyword, maximum)
        effective = vinted_keywords.with_keyword(url, keyword)
        identity = (tuple((key, tuple(values)) for key, values in
                          sorted(parse_qs(urlsplit(url).query).items())
                          if key not in {"price_from", "price_to"}), tuple(tokens(keyword)))
        if identity in identities or name.casefold() in names:
            raise ValueError("Duplicate effective search or name within the draft batch.")
        identities.add(identity)
        names.add(name.casefold())
        prepared.append(dict(rank=rank, name=name, keyword=keyword, url=url,
                             effective_url=effective, max_total_pence=maximum,
                             exclusions=blocks, notes=notes, reference_source_id=source))
    result = dict(schema_version=1, batch_id=batch, folder_name=folder,
                  expected_active_scheduler_ids=sorted(active),
                  entries=sorted(prepared, key=lambda r: r["rank"]))
    digest = hashlib.sha256(json.dumps(result, sort_keys=True, ensure_ascii=False,
                                      separators=(",", ":")).encode()).hexdigest()
    return result, digest


def _active(conn):
    """The production active_queries + keyword expansion predicate, in this transaction."""
    rows = conn.execute("""SELECT q.id, v.id FROM queries q
        LEFT JOIN search_dashboard d ON d.query_id=q.id
        LEFT JOIN search_platforms s ON s.query_id=q.id
        LEFT JOIN vinted_keyword_variants v ON v.query_id=q.id
        WHERE COALESCE(d.paused,0)=0 AND COALESCE(d.archived,0)=0
        AND COALESCE(s.vinted_enabled,1)=1 AND NOT EXISTS
        (SELECT 1 FROM vinted_home_guides h WHERE h.query_id=q.id)""").fetchall()
    return sorted(-variant if variant is not None else query for query, variant in rows)


def _backup(conn):
    directory = Path(db.DB_PATH).resolve().parent / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    path = directory / f"before-search-drafts-{stamp}.sqlite3"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path)) as destination:
        conn.backup(destination)
        if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Draft import backup failed its integrity check.")
    return str(path)


def _references(conn, source):
    if source is None:
        return None, []
    row = conn.execute("""SELECT COALESCE(d.reference_id,g.reference_id)
        FROM queries q LEFT JOIN search_dashboard d ON d.query_id=q.id
        LEFT JOIN finder_buy_guides g ON g.query_id=q.id WHERE q.id=?""", (source,)).fetchone()
    if not row or not row[0]:
        raise ValueError(f"Reference source #{source} has no saved comparison image.")
    reference = row[0]
    photos = list(conn.execute("SELECT position,media_id FROM search_reference_photos WHERE query_id=? ORDER BY position", (source,)))
    if not photos:
        photos = [(0, reference)]
    pages = [r[0] for r in conn.execute("SELECT media_id FROM dashboard_reference_pages WHERE reference_id=?", (reference,))]
    ids = {reference, *(media for _, media in photos), *pages}
    if (len(photos) > 8 or any(not 0 <= position <= 7 for position, _ in photos)
            or any(not conn.execute("SELECT 1 FROM dashboard_media WHERE id=?", (media,)).fetchone()
                   for media in ids)):
        raise ValueError(f"Reference source #{source} has incomplete saved images.")
    return reference, photos


def apply(raw):
    manifest, digest = prepare(raw)
    with closing(sqlite3.connect(db.DB_PATH, timeout=.05)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_draft_batches'").fetchone()
        if exists:
            previous = conn.execute("SELECT manifest_sha,summary FROM search_draft_batches WHERE batch_id=?", (manifest["batch_id"],)).fetchone()
            if previous:
                if previous[0] != digest:
                    raise ValueError("This batch ID was already used for different drafts.")
                return dict(json.loads(previous[1]), replayed=True)
        if _active(conn) != manifest["expected_active_scheduler_ids"]:
            raise ValueError("The active search assignment changed; no drafts were created.")
        backup = _backup(conn)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(SCHEMA)
            previous = conn.execute("SELECT manifest_sha,summary FROM search_draft_batches WHERE batch_id=?", (manifest["batch_id"],)).fetchone()
            if previous:
                if previous[0] != digest:
                    raise ValueError("This batch ID was already used for different drafts.")
                return dict(json.loads(previous[1]), replayed=True)
            before = _active(conn)
            if before != manifest["expected_active_scheduler_ids"]:
                raise ValueError("The active search assignment changed; no drafts were created.")
            if conn.execute("SELECT 1 FROM search_folders WHERE name=? COLLATE NOCASE", (manifest["folder_name"],)).fetchone():
                raise ValueError("Choose a new review folder; an existing folder is never overwritten.")
            # Read every source before creating rows so a new draft can never be
            # used as another draft's source, even with a guessed future ID.
            references = {r["rank"]: _references(conn, r["reference_source_id"])
                          for r in manifest["entries"]}
            folder = conn.execute("INSERT INTO search_folders(name) VALUES(?)", (manifest["folder_name"],)).lastrowid
            identifiers = []
            for row in manifest["entries"]:
                query_id = conn.execute("INSERT INTO queries(query,query_name) VALUES(?,?)",
                    (row["url"], f"{row['rank']:03d} · {row['name']}")).lastrowid
                identifiers.append(query_id)
                reference, photos = references[row["rank"]]
                conn.execute("""INSERT INTO search_dashboard
                    (query_id,paused,archived,revision,rebaseline,reference_id) VALUES(?,1,0,1,1,?)""", (query_id, reference))
                conn.execute("INSERT INTO search_preferences(query_id,reminder,exclusions) VALUES(?,?,?)",
                             (query_id, row["notes"], json.dumps(row["exclusions"], ensure_ascii=False)))
                conn.execute("INSERT INTO search_buying_guide(query_id,folder_id) VALUES(?,?)", (query_id, folder))
                conn.execute("INSERT INTO vinted_search_budgets(query_id,max_total,postage_estimate) VALUES(?,?,220)",
                             (query_id, row["max_total_pence"]))
                config = dict(DEFAULTS, shared_alert_version=1, shared_keywords=[row["keyword"]],
                              max_price=row["max_total_pence"], include_shipping=True)
                conn.execute("""INSERT INTO search_platforms
                    (query_id,vinted_enabled,ebay_enabled,ebay_generation,ebay_config) VALUES(?,1,0,1,?)""",
                             (query_id, json.dumps(config, sort_keys=True)))
                # This helper only writes on the provided connection and cannot commit.
                vinted_keywords.save(conn, query_id, row["url"], [row["keyword"]])
                conn.executemany("INSERT INTO search_reference_photos(query_id,position,media_id) VALUES(?,?,?)",
                                 [(query_id, position, media) for position, media in photos])
            if _active(conn) != before:
                raise ValueError("Drafts changed the active search assignment; import rolled back.")
            summary = dict(batch_id=manifest["batch_id"], manifest_sha=digest, created=COUNT,
                           query_ids=identifiers, folder_id=folder, folder_name=manifest["folder_name"],
                           paused=COUNT, active_scheduler_ids=before, backup=backup)
            conn.execute("INSERT INTO search_draft_batches VALUES(?,?,?,?)",
                         (manifest["batch_id"], digest, time.time(), json.dumps(summary, sort_keys=True)))
        return dict(summary, replayed=False)
