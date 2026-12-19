"""Listings waiting for the owner's review before they go live on Vinted.

Claude writes the copy and sends each new listing or relist here with its
photos in posting order. The owner edits and approves it on the dashboard.
Nothing in this module talks to Vinted.
"""

import base64
import binascii
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing

from PIL import Image, ImageOps, UnidentifiedImageError

from search_settings import connection

TOKEN_ENV = "MSJ_IMPORT_TOKEN"
MAX_PHOTOS = 20
MAX_EDGE = 1600
MAX_PHOTO_BYTES = 8 * 1024 * 1024
KINDS = ("new", "relist")
OPEN_STATES = ("review", "approved")
CONDITIONS = (
    "New with tags",
    "New without tags",
    "Very good",
    "Good",
    "Satisfactory",
)
PARCELS = ("Small", "Medium", "Large")
SKU = re.compile(r"[A-Za-z]{1,3}\d{1,4}")
TEXT_LIMITS = {
    "title": 100,
    "description": 3000,
    "category": 300,
    "brand": 100,
    "size": 60,
    "material": 100,
    "notes": 2000,
}


class ImportRefused(ValueError):
    """The sender's request was malformed or not allowed (HTTP 4xx)."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def migrate(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS msj_listings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sku TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('new','relist')),
        replaces_item_id TEXT,
        title TEXT NOT NULL, description TEXT NOT NULL,
        price INTEGER NOT NULL, cost INTEGER,
        category TEXT NOT NULL DEFAULT '', brand TEXT NOT NULL DEFAULT '',
        size TEXT NOT NULL DEFAULT '', condition TEXT NOT NULL DEFAULT '',
        colours TEXT NOT NULL DEFAULT '[]', material TEXT NOT NULL DEFAULT '',
        parcel TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'review',
        vinted_item_id TEXT, error TEXT NOT NULL DEFAULT '',
        created REAL NOT NULL, updated REAL NOT NULL, posted_at REAL)""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_msj_listings_sku ON msj_listings(sku, kind, status)"
    )
    conn.execute("""CREATE TABLE IF NOT EXISTS msj_listing_photos (
        listing_id INTEGER NOT NULL REFERENCES msj_listings(id) ON DELETE CASCADE,
        position INTEGER NOT NULL, name TEXT NOT NULL, image BLOB NOT NULL,
        PRIMARY KEY(listing_id, position))""")


def token_valid(header):
    """Bearer token from the Railway variable; disabled when it isn't set."""
    expected = os.environ.get(TOKEN_ENV, "")
    if len(expected) < 32:
        raise ImportRefused("Listing import is not set up on this server.", 503)
    scheme, _, supplied = (header or "").partition(" ")
    if scheme != "Bearer" or not supplied:
        return False
    return secrets.compare_digest(
        hashlib.sha256(supplied.encode()).digest(),
        hashlib.sha256(expected.encode()).digest(),
    )


def pennies(value, field, *, required=True):
    if value is None and not required:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ImportRefused(f"{field} must be a price in pounds.")
    text = str(value).strip().lstrip("£")
    if not re.fullmatch(r"\d{1,5}(\.\d{1,2})?", text):
        raise ImportRefused(f"{field} must be a price in pounds.")
    pounds, _, pence = text.partition(".")
    amount = int(pounds) * 100 + int((pence + "00")[:2])
    if required and amount < 100:
        raise ImportRefused(f"{field} must be at least £1.")
    return amount


def clean_text(value, field, *, required=False):
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ImportRefused(f"{field} must be text.")
    value = value.replace("\r\n", "\n").strip()
    if required and not value:
        raise ImportRefused(f"{field} is required.")
    if len(value) > TEXT_LIMITS[field]:
        raise ImportRefused(f"{field} is longer than {TEXT_LIMITS[field]} characters.")
    return value


def prepare_photo(data, name):
    """Decode, fix orientation, shrink and re-encode as a clean JPEG."""
    if not isinstance(data, str) or not isinstance(name, str) or not name.strip():
        raise ImportRefused("Each photo needs a name and base64 data.")
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise ImportRefused(f"Photo {name} is not valid base64.") from None
    if len(raw) > MAX_PHOTO_BYTES:
        raise ImportRefused(f"Photo {name} is too large.")
    try:
        with Image.open(io.BytesIO(raw)) as image:
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((MAX_EDGE, MAX_EDGE))
            out = io.BytesIO()
            image.save(out, "JPEG", quality=88)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise ImportRefused(f"Photo {name} could not be read as an image.") from None
    return name.strip()[:120], out.getvalue()


def parse_listing(payload):
    if not isinstance(payload, dict):
        raise ImportRefused("Send one listing as a JSON object.")
    sku = payload.get("sku")
    if not isinstance(sku, str) or not SKU.fullmatch(sku.strip()):
        raise ImportRefused("sku must look like i20 or XL10.")
    kind = payload.get("kind", "new")
    if kind not in KINDS:
        raise ImportRefused("kind must be new or relist.")
    replaces = payload.get("replaces_item_id")
    if kind == "relist":
        if not str(replaces or "").isdigit():
            raise ImportRefused("A relist needs the Vinted item ID it replaces.")
        replaces = str(replaces)
    else:
        replaces = None
    condition = payload.get("condition") or ""
    if condition and condition not in CONDITIONS:
        raise ImportRefused("condition must use Vinted's wording.")
    parcel = payload.get("parcel_size") or ""
    if parcel and parcel not in PARCELS:
        raise ImportRefused("parcel_size must be Small, Medium or Large.")
    colours = payload.get("colours") or []
    if (
        not isinstance(colours, list)
        or len(colours) > 2
        or not all(isinstance(c, str) and 0 < len(c) <= 30 for c in colours)
    ):
        raise ImportRefused("colours must be up to 2 colour names.")
    photos = payload.get("photos")
    if not isinstance(photos, list) or not 1 <= len(photos) <= MAX_PHOTOS:
        raise ImportRefused(f"Send 1 to {MAX_PHOTOS} photos in posting order.")
    size = " ".join(
        part
        for part in (
            clean_text(payload.get("uk_size"), "size"),
            clean_text(payload.get("size_sub_type"), "size"),
        )
        if part
    )
    return {
        "sku": sku.strip().lower(),
        "kind": kind,
        "replaces_item_id": replaces,
        "title": clean_text(payload.get("title"), "title", required=True),
        "description": clean_text(
            payload.get("description"), "description", required=True
        ),
        "price": pennies(payload.get("price_gbp"), "price_gbp"),
        "cost": pennies(payload.get("cost_gbp"), "cost_gbp", required=False),
        "category": clean_text(payload.get("vinted_category"), "category"),
        "brand": clean_text(payload.get("brand"), "brand"),
        "size": clean_text(size, "size"),
        "condition": condition,
        "colours": json.dumps(colours),
        "material": clean_text(payload.get("material"), "material"),
        "parcel": parcel,
        "notes": clean_text(payload.get("notes_for_owner"), "notes"),
        "photos": [
            prepare_photo(
                (p or {}).get("data") if isinstance(p, dict) else None,
                (p or {}).get("name") if isinstance(p, dict) else None,
            )
            for p in photos
        ],
    }


FIELDS = (
    "sku",
    "kind",
    "replaces_item_id",
    "title",
    "description",
    "price",
    "cost",
    "category",
    "brand",
    "size",
    "condition",
    "colours",
    "material",
    "parcel",
    "notes",
)


def import_listing(payload, *, now=None):
    """Add a listing for review, or replace the same SKU's unposted one."""
    listing = parse_listing(payload)
    now = now if now is not None else time.time()
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        busy = conn.execute(
            "SELECT 1 FROM msj_listings WHERE sku=? AND kind=? AND status='posting'",
            (listing["sku"], listing["kind"]),
        ).fetchone()
        if busy:
            raise ImportRefused("This SKU is being posted right now.", 409)
        if listing["kind"] == "relist":
            done = conn.execute(
                "SELECT 1 FROM msj_listings WHERE kind='relist' AND replaces_item_id=? "
                "AND status='live'",
                (listing["replaces_item_id"],),
            ).fetchone()
            if done:
                raise ImportRefused("That Vinted item has already been relisted.", 409)
        existing = conn.execute(
            "SELECT id FROM msj_listings WHERE sku=? AND kind=? AND status IN (?,?) "
            "ORDER BY id DESC LIMIT 1",
            (listing["sku"], listing["kind"], *OPEN_STATES),
        ).fetchone()
        values = [listing[f] for f in FIELDS]
        if existing:
            listing_id = existing[0]
            conn.execute(
                "UPDATE msj_listings SET "
                + ",".join(f"{f}=?" for f in FIELDS)
                + ",status='review',error='',updated=? WHERE id=?",
                (*values, now, listing_id),
            )
            conn.execute(
                "DELETE FROM msj_listing_photos WHERE listing_id=?", (listing_id,)
            )
            replaced = True
        else:
            listing_id = conn.execute(
                "INSERT INTO msj_listings("
                + ",".join(FIELDS)
                + ",created,updated) VALUES ("
                + ",".join("?" * (len(FIELDS) + 2))
                + ")",
                (*values, now, now),
            ).lastrowid
            replaced = False
        conn.executemany(
            "INSERT INTO msj_listing_photos(listing_id,position,name,image) VALUES (?,?,?,?)",
            [
                (listing_id, position, name, image)
                for position, (name, image) in enumerate(listing["photos"])
            ],
        )
    return {"id": listing_id, "status": "review", "replaced": replaced}


def listings(status=None):
    query = (
        "SELECT l.*, (SELECT COUNT(*) FROM msj_listing_photos p WHERE p.listing_id=l.id) "
        "AS photo_count FROM msj_listings l"
    )
    args = ()
    if status:
        query += " WHERE l.status=?"
        args = (status,)
    with closing(connection()) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            query + " ORDER BY l.kind, l.created, l.id", args
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["colours"] = json.loads(item["colours"] or "[]")
        result.append(item)
    return result


def photo(listing_id, position):
    with closing(connection()) as conn:
        row = conn.execute(
            "SELECT image FROM msj_listing_photos WHERE listing_id=? AND position=?",
            (listing_id, position),
        ).fetchone()
    return row[0] if row else None


def _open_listing(conn, listing_id):
    row = conn.execute(
        "SELECT status FROM msj_listings WHERE id=?", (listing_id,)
    ).fetchone()
    if not row:
        raise ValueError("That listing no longer exists.")
    if row[0] not in OPEN_STATES:
        raise ValueError("That listing can no longer be changed here.")
    return row[0]


def save_edits(listing_id, form):
    """Owner's edits from the review page. Approval stays as it was."""
    colours = [c.strip() for c in form.get("colours", "").split(",") if c.strip()]
    payload = {
        "title": form.get("title"),
        "description": form.get("description"),
        "price": pennies(form.get("price", ""), "Price"),
        "category": form.get("category"),
        "brand": form.get("brand"),
        "size": form.get("size"),
        "material": form.get("material"),
    }
    condition = form.get("condition", "")
    parcel = form.get("parcel", "")
    if condition and condition not in CONDITIONS:
        raise ValueError("Choose one of Vinted's conditions.")
    if parcel and parcel not in PARCELS:
        raise ValueError("Choose Small, Medium or Large.")
    if len(colours) > 2:
        raise ValueError("Choose up to 2 colours.")
    values = {
        key: (
            value
            if key == "price"
            else clean_text(value, key, required=key in ("title", "description"))
        )
        for key, value in payload.items()
    }
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _open_listing(conn, listing_id)
        conn.execute(
            "UPDATE msj_listings SET title=?,description=?,price=?,category=?,brand=?,"
            "size=?,material=?,condition=?,parcel=?,colours=?,updated=? WHERE id=?",
            (
                values["title"],
                values["description"],
                values["price"],
                values["category"],
                values["brand"],
                values["size"],
                values["material"],
                condition,
                parcel,
                json.dumps(colours),
                time.time(),
                listing_id,
            ),
        )


def set_status(listing_id, status):
    if status not in ("review", "approved", "rejected"):
        raise ValueError("Unknown listing action.")
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _open_listing(conn, listing_id)
        if status == "approved":
            row = conn.execute(
                "SELECT price, (SELECT COUNT(*) FROM msj_listing_photos WHERE listing_id=?) "
                "FROM msj_listings WHERE id=?",
                (listing_id, listing_id),
            ).fetchone()
            if not row[0] or not row[1]:
                raise ValueError("A listing needs a price and photos before approval.")
        conn.execute(
            "UPDATE msj_listings SET status=?,updated=? WHERE id=?",
            (status, time.time(), listing_id),
        )
