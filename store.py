"""Decision store (SQLite). This is what makes daily re-runs safe.

Each proposal is stored under its stable key (see matcher.Proposal.key).
Once a key is approved, applied, rejected or failed it is never re-queued,
so a reviewer never sees the same question twice.

Statuses:
  pending   waiting for a reviewer
  applied   approved and written to the CRM
  rejected  reviewer said no; never proposed again
  failed    approved but the write failed or the CRM had drifted; can retry
  obsolete  pending, but the latest run no longer produces it (the CRM or
            website changed underneath it). Hidden from the queue.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB = Path(os.environ.get("BELLHAVEN_DB", Path(__file__).parent / "state" / "sync.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    key           TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    title         TEXT NOT NULL,
    payload       TEXT NOT NULL,          -- full proposal JSON
    status        TEXT NOT NULL DEFAULT 'pending',
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    decided_at    TEXT,
    reviewer_note TEXT,
    result        TEXT                    -- JSON: ids created, errors
);
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    summary     TEXT NOT NULL             -- JSON
);
"""

DECIDED = ("applied", "rejected")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, path: Path | str = DEFAULT_DB):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # -- pipeline side ---------------------------------------------------
    def sync_proposals(self, proposals: list[dict]) -> dict:
        """Insert new proposals, refresh evidence on pending ones, skip
        anything already decided, and retire pending items the run no longer
        produces."""
        ts = now()
        seen = set()
        counts = {"new": 0, "still_pending": 0, "already_decided": 0, "obsoleted": 0}
        with self.db:
            for p in proposals:
                seen.add(p["key"])
                row = self.db.execute("SELECT status FROM proposals WHERE key=?", (p["key"],)).fetchone()
                if row is None:
                    self.db.execute(
                        "INSERT INTO proposals(key,kind,title,payload,status,first_seen,last_seen)"
                        " VALUES(?,?,?,?, 'pending', ?, ?)",
                        (p["key"], p["kind"], p["title"], json.dumps(p), ts, ts),
                    )
                    counts["new"] += 1
                elif row["status"] in ("pending", "obsolete"):
                    self.db.execute(
                        "UPDATE proposals SET payload=?, title=?, status='pending', last_seen=? WHERE key=?",
                        (json.dumps(p), p["title"], ts, p["key"]),
                    )
                    counts["still_pending"] += 1
                else:
                    self.db.execute("UPDATE proposals SET last_seen=? WHERE key=?", (ts, p["key"]))
                    counts["already_decided"] += 1
            for row in self.db.execute("SELECT key FROM proposals WHERE status='pending'").fetchall():
                if row["key"] not in seen:
                    self.db.execute("UPDATE proposals SET status='obsolete' WHERE key=?", (row["key"],))
                    counts["obsoleted"] += 1
        return counts

    def log_run(self, summary: dict) -> None:
        with self.db:
            self.db.execute("INSERT INTO runs(started_at, summary) VALUES(?,?)", (now(), json.dumps(summary)))

    def last_run(self) -> dict | None:
        r = self.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        return {"started_at": r["started_at"], **json.loads(r["summary"])} if r else None

    # -- review side -----------------------------------------------------
    def list(self, status: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM proposals", ()
        if status:
            q, args = q + " WHERE status=?", (status,)
        rows = self.db.execute(q + " ORDER BY kind, title", args).fetchall()
        return [self._row(r) for r in rows]

    def get(self, key: str) -> dict | None:
        r = self.db.execute("SELECT * FROM proposals WHERE key=?", (key,)).fetchone()
        return self._row(r) if r else None

    def decide(self, key: str, status: str, note: str = "", result: dict | None = None) -> None:
        with self.db:
            self.db.execute(
                "UPDATE proposals SET status=?, decided_at=?, reviewer_note=?, result=? WHERE key=?",
                (status, now(), note, json.dumps(result) if result else None, key),
            )

    def counts(self) -> dict:
        return {r[0]: r[1] for r in self.db.execute("SELECT status, COUNT(*) FROM proposals GROUP BY status")}

    @staticmethod
    def _row(r) -> dict:
        d = dict(r)
        d["payload"] = json.loads(d["payload"])
        d["result"] = json.loads(d["result"]) if d.get("result") else None
        return d
