"""Read-only saved-search comparison from dated local snapshots, on owner demand."""

import csv
import io
import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from statistics import median
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

UK = ZoneInfo("Europe/London")
STAMP = re.compile(r"-(\d{8}T\d{6})(?:\d{1,6})?Z\.sqlite3$")


def _snapshots(path):
    for file in (path.resolve().parent / "backups").glob("*.sqlite3"):
        match = STAMP.search(file.name)
        if match and not file.is_symlink() and file.is_file():
            stamp = datetime.strptime(match[1], "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
            yield stamp, file


def _read(file):
    # A snapshot is a finished SQLite backup. Never attach or write to live storage.
    con = sqlite3.connect(file.as_uri() + "?mode=ro&immutable=1", uri=True)
    con.row_factory = sqlite3.Row
    return closing(con)


def _config(con):
    home = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='vinted_home_guides'").fetchone()
    sql = """SELECT q.id,q.query_name,q.query,p.exclusions,b.max_total,b.postage_estimate
        FROM queries q LEFT JOIN search_dashboard d ON d.query_id=q.id
        LEFT JOIN search_preferences p ON p.query_id=q.id
        LEFT JOIN search_platforms s ON s.query_id=q.id
        LEFT JOIN vinted_search_budgets b ON b.query_id=q.id
        WHERE COALESCE(d.paused,0)=0 AND COALESCE(d.archived,0)=0 AND COALESCE(s.vinted_enabled,1)=1"""
    if home:
        sql += " AND NOT EXISTS(SELECT 1 FROM vinted_home_guides h WHERE h.query_id=q.id)"
    variants = defaultdict(list)
    for v in con.execute("SELECT query_id,keyword,actual_interval FROM vinted_keyword_variants ORDER BY position"):
        variants[v["query_id"]].append(v)
    intervals, rows = [], []
    names = defaultdict(set)
    for r in con.execute(sql):
        qid = r["id"]
        params = parse_qs(urlsplit(r["query"]).query)
        def ids(old, new):
            return ", ".join(params.get(old + "[]", []) + params.get(f"attribute_ids[{new}]", []))
        brands = ids("brand_ids", "brand")
        words = [v["keyword"] for v in variants[qid]] or params.get("search_text", [])
        intervals.extend(v["actual_interval"] for v in variants[qid] if v["actual_interval"])
        label = r["query_name"] or ""
        if brands and " - " in label:
            names[brands].add(re.sub(r"^\d+\s+", "", label.split(" - ", 1)[0]))
        rows.append(dict(id=qid, name=label, keywords=words, checks=max(1, len(words)),
                         order=params.get("order", [""])[0], currency=params.get("currency", [""])[0],
                         brands=brands, categories=ids("catalog", "catalog"), sizes=ids("size_ids", "size"),
                         price=params.get("price_to", [""])[0], total=r["max_total"],
                         postage=r["postage_estimate"], exclusions=json.loads(r["exclusions"] or "[]")))
    for row in rows:
        if not row["name"]:
            labels = names[row["brands"]]
            label = next(iter(labels)) if len(labels) == 1 else "Brand " + (row["brands"] or "open")
            row["name"] = label + " · " + (", ".join(row["keywords"]) or "All styles")
    settings = dict(con.execute("""SELECT key,value FROM parameters WHERE key IN
        ('query_refresh_delay','items_per_query')"""))
    # An activation record is evidence for the earlier days between backups.
    # Only display it if its complete search membership matches the snapshot.
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_audit_runs'").fetchone():
        run = con.execute("""SELECT id,applied_at FROM search_audit_runs
                          WHERE applied_at IS NOT NULL ORDER BY applied_at DESC LIMIT 1""").fetchone()
        if run:
            members = {v[0] for v in con.execute("SELECT query_id FROM search_audit_members WHERE run_id=?",
                                                 (run["id"],))}
            if members and members == {r["id"] for r in rows}:
                settings["activation"] = datetime.fromtimestamp(run["applied_at"], UK)
    return rows, settings, round(median(intervals), 3) if intervals else None


def report(path, start, end):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if not 0 <= (last - first).days < 31:
        raise ValueError("Choose between one and 31 days.")
    since = datetime.combine(first, time.min, UK)
    until = datetime.combine(last + timedelta(days=1), time.min, UK)
    files = sorted(_snapshots(path))
    rules = [s for s in files if since <= s[0] < until]
    receipts = [s for s in files if s[0] >= until]
    if not rules or not receipts:
        raise ValueError("Choose dates with a saved snapshot during the period and a later one for receipts.")
    config_time, config = rules[-1]
    receipt_time, receipt = receipts[0]
    with _read(config) as conn:
        rows, settings, interval = _config(conn)
    by_query, by_day = Counter(), Counter()
    with _read(receipt) as conn:
        # The private listing outbox has one row per item. Home has its own
        # content prefix, and group copies are stored in a separate table.
        for query_id, stamp in conn.execute("""SELECT query_id,sent_at FROM alert_outbox
            WHERE status='sent' AND platform='vinted' AND query_id IS NOT NULL
            AND sent_at>=? AND sent_at<? AND substr(content,1,1)!='🏠'""",
                                           (since.timestamp(), until.timestamp())):
            by_query[query_id] += 1
            by_day[datetime.fromtimestamp(stamp, UK).date()] += 1
    for row in rows:
        row["sent"] = by_query[row["id"]]
    rows.sort(key=lambda row: (-row["sent"], row["id"]))
    days = [first + timedelta(days=i) for i in range((last-first).days + 1)]
    return dict(start=first, end=last, rows=rows, settings=settings, interval=interval,
                config_time=config_time.astimezone(UK), receipt_time=receipt_time.astimezone(UK),
                sent=sum(by_query.values()), days=[(d, by_day[d]) for d in days],
                other=sum(by_query.values()) - sum(r["sent"] for r in rows),
                checks=sum(r["checks"] for r in rows), matched=sum(r["sent"] > 0 for r in rows))


def export_csv(report):
    def safe(value):
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    def pounds(value):
        return "" if value is None else f"{value/100:.2f}"

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["Search ID", "Search", "Telegram sends", "Checks", "Keywords", "Brand IDs",
                     "Category IDs", "Size IDs", "Max listing GBP", "Max total GBP", "Estimated postage GBP",
                     "Excluded title phrases", "Order", "Currency", "Snapshot UK", "From UK", "Through UK"])
    for row in report["rows"]:
        values = (row["id"], row["name"], row["sent"], row["checks"], " | ".join(row["keywords"]),
                  row["brands"], row["categories"], row["sizes"], row["price"], pounds(row["total"]),
                  pounds(row["postage"]), " | ".join(row["exclusions"]),
                  row["order"], row["currency"], report["config_time"].isoformat(),
                  report["start"], report["end"])
        writer.writerow(map(safe, values))
    return output.getvalue().encode("utf-8-sig")
