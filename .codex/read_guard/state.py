"""Transactional, session-scoped evidence; never store source contents."""

import json
import sqlite3
import time
from pathlib import Path

from .files import ReadVersion, Snapshot
from .protocol import PENDING_GUIDANCE, SamplingAttempt, WriteReviewRequired


MAX_READS = 4096
RETENTION_SECONDS = 7 * 24 * 60 * 60


class Evidence:
    def __init__(self, path: Path, session: str, origin: str | None = None):
        self.path = path
        self.session = session
        self.origin = origin
        self.connection = None

    def __enter__(self) -> "Evidence":
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path, timeout=2)
        try:
            self.path.chmod(0o600)
            self.connection.execute("BEGIN IMMEDIATE")
            self.initialize_reads()
            self.connection.execute("CREATE TABLE IF NOT EXISTS contexts ("
                                    "session TEXT, path TEXT, related TEXT, reason TEXT, "
                                    "updated REAL, PRIMARY KEY(session, path))")
        except Exception:
            self.connection.close()
            raise
        return self

    def __exit__(self, kind, value, traceback):
        try:
            self.connection.rollback() if kind else self.connection.commit()
        finally:
            self.connection.close()

    def initialize_reads(self) -> None:
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS reads ("
            "session TEXT, path TEXT, digest TEXT, total INTEGER, ranges TEXT, updated REAL, "
            "required_generation INTEGER, origin TEXT, PRIMARY KEY(session, path))")
        # Earlier caches have no request boundary. NULL marks such rows as
        # unread, including partial ranges that must not feed a new read.
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info(reads)")}
        if "required_generation" not in columns:
            self.connection.execute("ALTER TABLE reads ADD COLUMN required_generation INTEGER")
            self.connection.execute("ALTER TABLE reads ADD COLUMN origin TEXT")
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS sampling (session TEXT PRIMARY KEY, "
            "generation INTEGER NOT NULL DEFAULT 0, completed INTEGER NOT NULL DEFAULT 0, "
            "request TEXT, attempt INTEGER, active INTEGER NOT NULL DEFAULT 0)")

    def reset(self) -> None:
        self.connection.execute("DELETE FROM reads WHERE session = ?", (self.session,))
        self.begin_prompt()

    def begin_prompt(self) -> None:
        # A new request changes what is relevant, not which source versions were
        # delivered. Keep reads but require a fresh related-file declaration.
        self.connection.execute("DELETE FROM contexts WHERE session = ?", (self.session,))
        cutoff = time.time() - RETENTION_SECONDS
        self.connection.execute("DELETE FROM reads WHERE updated < ?", (cutoff,))
        self.connection.execute("DELETE FROM contexts WHERE updated < ?", (cutoff,))
        self.connection.execute("UPDATE sampling SET active = 0, request = NULL WHERE session = ?",
                                (self.session,))
        self.connection.execute("DELETE FROM sampling WHERE NOT EXISTS "
                                "(SELECT 1 FROM reads WHERE reads.session = sampling.session)")

    def start_request(self, attempt: SamplingAttempt) -> None:
        # One row per session. Advancing the generation freezes the set of
        # eligible reads without scanning files or rewriting every pending row.
        # A retry reuses the original input and must never pick up later chunks.
        if attempt.number == 1:
            self.connection.execute(
                "UPDATE sampling SET generation = generation + 1, request = ?, "
                "attempt = 1, active = 1 WHERE session = ? AND request IS NOT ?",
                (attempt.request, self.session, attempt.request))
        else:
            self.connection.execute(
                "UPDATE sampling SET attempt = ?, active = 1 "
                "WHERE session = ? AND request = ? AND attempt < ?",
                (attempt.number, self.session, attempt.request, attempt.number))

    def finish_request(self, attempt: SamplingAttempt, completed: bool) -> None:
        # A failed or cancelled attempt also consumes its start. A late success
        # for that attempt or for a superseded request cannot release any reads.
        self.connection.execute(
            "UPDATE sampling SET active = 0, "
            "completed = CASE WHEN ? THEN generation ELSE completed END "
            "WHERE session = ? AND request = ? AND attempt = ? AND active = 1",
            (completed, self.session, attempt.request, attempt.number))

    def record(self, snapshot: Snapshot, start: int, end: int) -> None:
        row = self.connection.execute(
            "SELECT digest, ranges, required_generation FROM reads WHERE session = ? AND path = ?",
            (self.session, snapshot.path)).fetchone()
        same_version = row and row[0] == snapshot.digest and row[2] is not None
        previous = json.loads(row[1]) if same_version else []
        ranges = merge_ranges(previous + [[start, end]])
        if ranges == previous:
            # A duplicate chunk neither revokes prior credit nor changes origin.
            return
        count = self.connection.execute("SELECT COUNT(*) FROM reads WHERE session = ?",
                                        (self.session,)).fetchone()[0]
        if not row and count >= MAX_READS:
            raise ValueError("Session read limit reached; start a new task/session")
        self.connection.execute("INSERT OR IGNORE INTO sampling(session) VALUES (?)",
                                (self.session,))
        # A request already in progress could not have included this chunk.
        # Require the next generation even when this fills an earlier gap.
        self.connection.execute(
            "INSERT OR REPLACE INTO reads "
            "(session, path, digest, total, ranges, updated, required_generation, origin) "
            "SELECT session, ?, ?, ?, ?, ?, generation + 1, ? FROM sampling WHERE session = ?",
            (snapshot.path, snapshot.digest, len(snapshot.text), json.dumps(ranges),
             time.time(), self.origin, self.session))

    def require_read(self, snapshot: ReadVersion, *, for_write: bool = False) -> None:
        status, _ = self.read_progress(snapshot)
        # Context declarations use the same evidence check without attempting a write.
        error = WriteReviewRequired if for_write else ValueError
        if status == "pending":
            raise error(f"Read pending for {snapshot.path}. {PENDING_GUIDANCE}")
        if status != "complete":
            raise error(f"Read ALL of {snapshot.path} at its current version first. "
                        "Use python3 .codex/guard.py check PATH to find the first "
                        "missing offset, then read PATH following next_offset.")

    def read_progress(self, snapshot: ReadVersion) -> tuple[str, int | None]:
        row = self.connection.execute(
            "SELECT digest, total, ranges, required_generation, completed, origin "
            "FROM reads JOIN sampling USING (session) "
            "WHERE session = ? AND path = ? AND required_generation IS NOT NULL",
            (self.session, snapshot.path)).fetchone()
        if not row:
            return "unread", 0
        digest, total, coverage, required, completed, origin = row
        if digest != snapshot.digest or total != snapshot.total:
            return "changed", 0
        ranges = json.loads(coverage)
        if ranges == [[0, snapshot.total]]:
            # A yielded code-mode cell can continue while the model is sampling.
            # Never let that same cell spend the read it just finished.
            if completed < required or (origin and self.origin == origin):
                return "pending", None
            return "complete", None
        # Coverage is sorted and merged on recording. Resume at the first gap,
        # never at the furthest offset: out-of-order reads may leave a hole.
        offset = 0
        for start, end in ranges:
            if start > offset:
                break
            offset = end
        return "partial", offset

    def declare(self, target: str, related: dict[str, str], reason: str) -> None:
        count = self.connection.execute("SELECT COUNT(*) FROM contexts WHERE session = ?",
                                        (self.session,)).fetchone()[0]
        if count >= MAX_READS:
            raise ValueError("Session context limit reached; start a new task/session")
        self.connection.execute("INSERT OR REPLACE INTO contexts VALUES (?, ?, ?, ?, ?)",
                                (self.session, target, json.dumps(related), reason, time.time()))

    def related(self, target: str) -> dict[str, str]:
        row = self.connection.execute(
            "SELECT related FROM contexts WHERE session = ? AND path = ?",
            (self.session, target)).fetchone()
        if not row:
            raise WriteReviewRequired(
                f"Declare related-file context for {target} first: "
                "python3 .codex/guard.py context PATH --related FILE ... "
                "--reason 'Explain the dependencies/callers/tests/config reviewed'")
        return json.loads(row[0])

    def consume(self, targets: list[str]) -> None:
        # Consume before execution so two concurrent patches cannot spend the
        # same declaration. Keep read versions: unchanged files can be reused
        # after a failed/no-op edit once their related-file review is renewed.
        for path in targets:
            self.connection.execute("DELETE FROM contexts WHERE session = ? AND path = ?",
                                    (self.session, path))


def merge_ranges(ranges: list[list[int]]) -> list[list[int]]:
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(end, merged[-1][1])
        else:
            merged.append([start, end])
    return merged
