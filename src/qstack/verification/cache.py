"""Local SQLite storage for versioned rule verdicts."""

import json
import logging
import os
import sqlite3
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Callable, TypeVar

from qstack.verification.plugins import RuleResult

logger = logging.getLogger("qstack.verification")
Verdict = TypeVar("Verdict")


@contextmanager
def open_rule_cache(enabled: bool):
    with ExitStack() as stack:
        db = None
        if enabled:
            try:
                root = Path(os.environ.get("XDG_CACHE_HOME", ""))
                if not root.is_absolute():
                    root = Path.home() / ".cache"
                directory = root / "qstack"
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                db = sqlite3.connect(directory / "rule-verdicts.sqlite3")
                stack.callback(db.close)
                db.execute("""CREATE TABLE IF NOT EXISTS rule_verdicts (
                    rule_id TEXT NOT NULL, backend TEXT NOT NULL, backend_version TEXT NOT NULL, verdict TEXT NOT NULL,
                    PRIMARY KEY (rule_id, backend, backend_version)
                )""")
            except (OSError, RuntimeError, sqlite3.Error) as exc:
                logger.debug("Rule cache unavailable: %s", exc)
                db = None
        yield db


def cached_check(
    db: sqlite3.Connection | None,
    rule_id: str,
    backend: str,
    version: str | None,
    check: Callable[[], Verdict],
    *,
    decode: Callable[[dict], Verdict] = RuleResult.from_dict,
) -> Verdict:
    if db is None or version is None:
        return check()
    key = (rule_id, backend, version)

    def lookup():
        row = db.execute(
            "SELECT verdict FROM rule_verdicts WHERE rule_id=? AND backend=? AND backend_version=?", key
        ).fetchone()
        if row is not None:
            try:
                return decode(json.loads(row[0]))
            except (ValueError, TypeError, KeyError):
                logger.debug("Ignoring unreadable rule verdict for %s %s %s", *key)
        return None

    with db:
        try:
            result = lookup()
            if result is None:
                # Another verifier may have filled the miss while we waited for the write lock.
                while True:
                    try:
                        db.execute("BEGIN IMMEDIATE")
                        break
                    except sqlite3.OperationalError as exc:
                        if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                            raise
                result = lookup()
        except sqlite3.Error as exc:
            logger.debug("Rule cache unavailable: %s", exc)
            return check()
        if result is not None:
            logger.info("rule cache hit %s %s %s", *key)
            return result
        logger.info("rule cache miss %s %s %s", *key)
        result = check()
        try:
            db.execute("INSERT OR REPLACE INTO rule_verdicts VALUES (?, ?, ?, ?)", (*key, json.dumps(asdict(result))))
            db.commit()
        except (sqlite3.Error, ValueError, TypeError) as exc:
            db.rollback()
            logger.debug("Could not store rule verdict: %s", exc)
        return result
