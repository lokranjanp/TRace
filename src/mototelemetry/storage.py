"""Crash-recoverable SQLite journal. A recorder owns a database for one session."""

import asyncio
import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .clock import Clock
from .signals import Field
from .transports import exclusive

SCHEMA = """
CREATE TABLE IF NOT EXISTS session (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, profile TEXT NOT NULL, config TEXT NOT NULL,
    started_utc_us INTEGER NOT NULL, ended_utc_us INTEGER, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS event (
    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES session, epoch INTEGER NOT NULL,
    elapsed_us INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS exchange (
    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES session, epoch INTEGER NOT NULL,
    sent_us INTEGER NOT NULL, received_us INTEGER NOT NULL, utc_us INTEGER NOT NULL,
    tx BLOB NOT NULL, rx BLOB NOT NULL, framing TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS capability (
    session_id TEXT NOT NULL REFERENCES session, epoch INTEGER NOT NULL, pid INTEGER NOT NULL,
    advertised INTEGER NOT NULL, selected INTEGER NOT NULL,
    PRIMARY KEY(session_id, epoch, pid));
CREATE TABLE IF NOT EXISTS oxygen_location (
    session_id TEXT NOT NULL REFERENCES session, epoch INTEGER NOT NULL, slot INTEGER NOT NULL,
    bank INTEGER NOT NULL, sensor INTEGER NOT NULL, PRIMARY KEY(session_id,epoch,slot));
CREATE TABLE IF NOT EXISTS sample (
    exchange_id INTEGER NOT NULL REFERENCES exchange, channel TEXT NOT NULL, value REAL,
    unit TEXT NOT NULL, derivation TEXT NOT NULL, quality TEXT NOT NULL,
    prior_exchange_id INTEGER REFERENCES exchange, PRIMARY KEY(exchange_id, channel));
CREATE TABLE IF NOT EXISTS dtc_snapshot (
    exchange_id INTEGER PRIMARY KEY REFERENCES exchange, codes TEXT, quality TEXT NOT NULL);
CREATE VIEW IF NOT EXISTS observations AS
    SELECT e.session_id,e.epoch,s.source,s.profile,e.received_us AS elapsed_us,e.utc_us,
           e.received_us-e.sent_us AS latency_us,p.*,o.bank,o.sensor
    FROM sample p JOIN exchange e ON p.exchange_id=e.id JOIN session s ON s.id=e.session_id
    LEFT JOIN oxygen_location o ON o.session_id=e.session_id AND o.epoch=e.epoch
      AND substr(p.channel,1,8)='o2_slot_' AND o.slot=CAST(substr(p.channel,9,1) AS INTEGER);
CREATE INDEX IF NOT EXISTS exchange_time ON exchange(session_id, received_us);
CREATE INDEX IF NOT EXISTS sample_channel ON sample(channel,exchange_id);
"""


class Journal:
    def __init__(self, db: sqlite3.Connection, clock: Clock, session_id: str) -> None:
        self.db = db
        self.clock = clock
        self.session_id = session_id
        self.start = clock.now()
        self.epoch = 0
        self.sent_us = 0
        self.received_us = 0
        self.exchange_id = 0
        self.clock_offset = clock.utc_us()

    def elapsed_us(self) -> int:
        return round((self.clock.now() - self.start) * 1e6)

    def event(self, kind: str, detail: object = None) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO event VALUES(NULL,?,?,?,?,?)",
                (self.session_id, self.epoch, self.elapsed_us(), kind, json.dumps(detail)),
            )

    def exchange(self, request: bytes, reply: bytes, status: str) -> None:
        received = self.received_us = self.elapsed_us()
        utc = self.clock.utc_us()
        offset = utc - received
        if abs(offset - self.clock_offset) > 500_000:
            self.event("clock_step", {"delta_us": offset - self.clock_offset})
            self.clock_offset = offset
        with self.db:
            cursor = self.db.execute(
                "INSERT INTO exchange VALUES(NULL,?,?,?,?,?,?,?,?)",
                (self.session_id, self.epoch, self.sent_us, received, utc, request, reply, status),
            )
            assert cursor.lastrowid is not None
            self.exchange_id = cursor.lastrowid

    def capabilities(self, advertised: frozenset[int], selected: set[int]) -> None:
        with self.db:
            self.db.executemany(
                "INSERT INTO capability VALUES(?,?,?,?,?)",
                [
                    (self.session_id, self.epoch, pid, pid in advertised, pid in selected)
                    for pid in sorted(advertised | selected)
                ],
            )

            layout = advertised & {0x13, 0x1D}
            if len(layout) == 1:
                per_bank = 4 if 0x13 in layout else 2
                self.db.executemany(
                    "INSERT INTO oxygen_location VALUES(?,?,?,?,?)",
                    [
                        (self.session_id, self.epoch, i + 1, 1 + i // per_bank, 1 + i % per_bank)
                        for i in range(8)
                    ],
                )

    def sample(
        self, field: Field, value: float | None, quality: str, prior_exchange: int | None = None
    ) -> None:
        self.db.execute(
            "INSERT INTO sample VALUES(?,?,?,?,?,?,?)",
            (
                self.exchange_id,
                field.name,
                value,
                field.unit,
                field.origin,
                quality,
                prior_exchange,
            ),
        )

    def codes(self, codes: tuple[str, ...] | None, quality: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO dtc_snapshot VALUES(?,?,?)",
                (self.exchange_id, None if codes is None else json.dumps(codes), quality),
            )


@contextmanager
def recording(
    path: Path, clock: Clock, source: str, profile: str, config: dict[str, object]
) -> Iterator[Journal]:
    path = path.resolve()
    with exclusive(Path(str(path) + ".lock")), closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        session_id = str(uuid.uuid4())
        with db:
            # Owning the file lock proves these earlier sessions have lost their writer.
            db.execute("UPDATE session SET status='interrupted' WHERE status='recording'")
            db.execute(
                "INSERT INTO session VALUES(?,?,?,?,?,NULL,'recording')",
                (session_id, source, profile, json.dumps(config, sort_keys=True), clock.utc_us()),
            )
        journal = Journal(db, clock, session_id)
        status = "failed"
        try:
            yield journal
            status = "closed"
        except (asyncio.CancelledError, KeyboardInterrupt):
            status = "stopped"
            raise
        finally:
            with db:
                db.execute(
                    "UPDATE session SET ended_utc_us=?, status=? WHERE id=?",
                    (clock.utc_us(), status, session_id),
                )
