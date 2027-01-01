"""Local paper audit log, restart interlock and offline reports."""
import argparse
import csv
import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from html import escape
from pathlib import Path

D = Decimal


class Journal:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=2)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, ts REAL, kind TEXT, data TEXT);
            CREATE INDEX IF NOT EXISTS event_time ON events(kind, ts);
            CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
        """)

    def bind(self, pair, venues):
        identity = json.dumps([pair, sorted(venues)])
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO state VALUES('market', ?)", (identity,))
            if self.state("market") != identity:
                raise ValueError("Use a separate journal for each pair and venue set")

    def state(self, key):
        row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return row[0] if row else ""

    def record(self, now, kind, **fields):
        data = json.dumps(fields, default=str, allow_nan=False)
        with self.db:
            self.db.execute("INSERT INTO events(ts, kind, data) VALUES(?,?,?)", (now, kind, data))
            if kind == "begin":
                self.db.execute("INSERT INTO state VALUES('pending', ?)", (data,))
            elif kind == "halt":
                self.db.execute("INSERT OR REPLACE INTO state VALUES('halt', ?)", (fields["reason"],))
            elif kind == "close":
                self.db.execute("DELETE FROM state WHERE key='pending'")
            elif kind == "review":
                self.db.execute("DELETE FROM state WHERE key IN ('pending','halt')")

    def rows(self, kind, start, end):
        for ts, data in self.db.execute(
            "SELECT ts,data FROM events WHERE kind=? AND ts BETWEEN ? AND ? ORDER BY ts,id",
            (kind, start, end)
        ):
            yield ts, json.loads(data)

    def daily_net(self, now):
        return sum((D(r["realised"]) for _, r in self.rows("close", now - now % 86400, now)), D(0))

    def volume(self, now, venue):
        return sum((D(r["price"]) * D(r["amount"]) for _, r in self.rows(
            "fill", now - 30 * 86400, now) if r["venue"] == venue), D(0))

    def export(self, prefix):
        # Stream the full ledger to CSV. Keep the browser view bounded.
        fields = ["id", "utc", "kind", "venue", "oid", "trade", "amount", "price", "net",
                  "delta", "realised", "recovery_cost", "details"]
        recent = []
        total = recovery = D(0)
        with open(f"{prefix}.csv", "w", newline="", encoding="utf-8") as out:
            writer = csv.writer(out)
            writer.writerow(fields)
            for key, ts, kind, data in self.db.execute(
                "SELECT * FROM events WHERE kind != 'book' ORDER BY id DESC"
            ):
                r = json.loads(data)
                if kind == "close":
                    total += D(r["realised"])
                    recovery += D(r["recovery_cost"])
                row = [key, datetime.fromtimestamp(ts, timezone.utc).isoformat(), kind,
                       *(r.get(f, "") for f in fields[3:-1]), data]
                writer.writerow(row)
                if len(recent) < 200:
                    recent.append(row)
        with open(f"{prefix}.html", "w", encoding="utf-8") as page:
            page.write('<meta charset="utf-8"><title>Paper arbitrage</title><style>'
                       'body{background:#101923;color:white;font:15px system-ui}td,th{padding:8px;'
                       'border-bottom:1px solid #456}th,h1{color:#75dbc8}th{position:sticky;top:0;'
                       'background:#192a37}td:last-child{min-width:24em;overflow-wrap:anywhere}</style>')
            page.write(f"<h1>Paper arbitrage</h1><p>Realised {total} quote · Recovery slippage {recovery}"
                       f" · {escape(self.state('halt') or ('Pending' if self.state('pending') else 'Idle'))}</p>"
                       "<p>Latest 200 events · UTC</p><table><tr>")
            page.write("".join(f"<th>{f}</th>" for f in fields) + "</tr>")
            for row in recent:
                page.write("<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in row) + "</tr>")
            page.write("</table>")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--export", metavar="PREFIX")
    action.add_argument("--review", metavar="RECONCILIATION_NOTE")
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error("Missing paper journal")
    journal = Journal(args.database)
    try:
        if args.export:
            journal.export(args.export)
        elif args.review and args.review.strip():
            journal.record(datetime.now(timezone.utc).timestamp(), "review", note=args.review)
        else:
            parser.error("Provide a reconciliation note")
    finally:
        journal.db.close()


if __name__ == "__main__":
    main()
