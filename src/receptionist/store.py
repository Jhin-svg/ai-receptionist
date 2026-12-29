"""Local records: proposals, and claims on blocks of time.

The claims table is the double-booking guard. Its primary key is the block of
time itself, so SQLite cannot store two claims on one block, however many
programs try at once.
"""

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .business import BLOCK

SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    id         TEXT PRIMARY KEY,
    service    TEXT NOT NULL,
    customer   TEXT NOT NULL,
    start      INTEGER NOT NULL,
    end        INTEGER NOT NULL,
    status     TEXT NOT NULL,
    started_at INTEGER
);
CREATE TABLE IF NOT EXISTS claims (
    block       INTEGER PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES proposals(id)
);
"""

# proposed -> confirmed -> booking -> booked -> cancelled
#                ^------------+  (the write definitely failed)
PROPOSED = "proposed"
CONFIRMED = "confirmed"
BOOKING = "booking"
BOOKED = "booked"
CANCELLED = "cancelled"


@dataclass(frozen=True)
class Proposal:
    id: str
    service: str
    customer: str
    start: datetime
    end: datetime
    status: str = PROPOSED
    started_at: datetime | None = None


def _stamp(moment: datetime) -> int:
    return int(moment.timestamp())


def _moment(stamp: int) -> datetime:
    return datetime.fromtimestamp(stamp, UTC)


def _blocks(start: datetime, end: datetime) -> range:
    size = int(BLOCK.total_seconds())
    return range(_stamp(start) // size, -(-_stamp(end) // size))


class Store:
    def __init__(self, path: Path | str):
        # Autocommit mode, so that _transaction below is the only thing
        # that opens and closes transactions.
        self._db = sqlite3.connect(path, timeout=10, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _transaction(self):
        # IMMEDIATE takes the write lock at the start, so what we read inside
        # the transaction cannot change before we write.
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def add(self, p: Proposal) -> None:
        self._db.execute(
            "INSERT INTO proposals VALUES (?, ?, ?, ?, ?, ?, NULL)",
            (p.id, p.service, p.customer, _stamp(p.start), _stamp(p.end), p.status),
        )

    def get(self, proposal_id: str) -> Proposal | None:
        row = self._db.execute(
            "SELECT * FROM proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
        return self._proposal(row) if row else None

    def move(self, proposal_id: str, old: str, new: str) -> bool:
        """Change status, but only from the status we expect. True if it did."""
        done = self._db.execute(
            "UPDATE proposals SET status = ? WHERE id = ? AND status = ?",
            (new, proposal_id, old),
        )
        return done.rowcount == 1

    def claim(self, p: Proposal, now: datetime) -> bool:
        """Claim every block of a confirmed proposal, or none of them."""
        try:
            with self._transaction():
                moved = self._db.execute(
                    "UPDATE proposals SET status = ?, started_at = ?"
                    " WHERE id = ? AND status = ?",
                    (BOOKING, _stamp(now), p.id, CONFIRMED),
                )
                if moved.rowcount != 1:
                    return False
                self._db.executemany(
                    "INSERT INTO claims VALUES (?, ?)",
                    [(block, p.id) for block in _blocks(p.start, p.end)],
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def take_over(self, p: Proposal, now: datetime) -> bool:
        """Resume an attempt that stopped part-way. Only one caller can win."""
        done = self._db.execute(
            "UPDATE proposals SET started_at = ?"
            " WHERE id = ? AND status = ? AND started_at = ?",
            (_stamp(now), p.id, BOOKING, _stamp(p.started_at)),
        )
        return done.rowcount == 1

    def release(self, proposal_id: str, old: str, new: str) -> None:
        """Give the blocks back, if the proposal is still in status `old`."""
        with self._transaction():
            if self.move(proposal_id, old, new):
                self._db.execute(
                    "DELETE FROM claims WHERE proposal_id = ?", (proposal_id,)
                )

    def holders(self, start: datetime, end: datetime) -> list[Proposal]:
        """Proposals with a claim on any block between start and end."""
        blocks = _blocks(start, end)
        rows = self._db.execute(
            "SELECT DISTINCT p.* FROM proposals p"
            " JOIN claims c ON c.proposal_id = p.id"
            " WHERE c.block >= ? AND c.block < ? ORDER BY p.start",
            (blocks.start, blocks.stop),
        )
        return [self._proposal(row) for row in rows]

    @staticmethod
    def _proposal(row: sqlite3.Row) -> Proposal:
        started = row["started_at"]
        return Proposal(
            id=row["id"],
            service=row["service"],
            customer=row["customer"],
            start=_moment(row["start"]),
            end=_moment(row["end"]),
            status=row["status"],
            started_at=_moment(started) if started is not None else None,
        )
