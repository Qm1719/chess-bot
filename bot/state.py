"""Everything the bot must remember across crashes and restarts, in one SQLite file."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

OUTGOING, INCOMING = "outgoing", "incoming"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
  id TEXT PRIMARY KEY,
  origin TEXT NOT NULL,             -- outgoing (we challenged) / incoming
  status TEXT NOT NULL,             -- challenge / playing / finished / aborted
  day TEXT NOT NULL,                -- UTC day the game started, YYYYMMDD
  opponent TEXT DEFAULT '',
  opponent_bot INTEGER DEFAULT 0,
  color TEXT DEFAULT '',            -- our colour
  result TEXT DEFAULT '',           -- win / draw / loss
  ending TEXT DEFAULT '',
  moves TEXT DEFAULT '',            -- UCI, space separated
  created REAL NOT NULL,
  finished REAL,
  trained INTEGER DEFAULT 0,        -- 1 done, -1 given up
  train_tries INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS games_day ON games(day, origin, status);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS avoid (name TEXT PRIMARY KEY, until REAL NOT NULL, reason TEXT);
"""


def utc_day(t: float | None = None) -> str:
    """Lichess counts bot games per UTC day."""
    return time.strftime("%Y%m%d", time.gmtime(time.time() if t is None else t))


def seconds_to_next_day(t: float | None = None) -> float:
    t = time.time() if t is None else t
    return 86400 - t % 86400


class State:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=15)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(_SCHEMA)

    def _run(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _one(self, sql: str, *args: Any) -> int:
        return int(self._run(sql, *args)[0][0] or 0)

    # --- key/value ---------------------------------------------------------
    def get(self, key: str, default: str = "") -> str:
        r = self._run("SELECT value FROM kv WHERE key=?", key)
        return r[0][0] if r else default

    def put(self, key: str, value: Any) -> None:
        self._run("INSERT INTO kv VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, str(value))

    def cycles(self, day: str) -> int:
        return int(self.get(f"cycles:{day}", "0"))

    def finish_cycle(self, day: str) -> int:
        n = self.cycles(day) + 1
        self.put(f"cycles:{day}", n)
        return n

    # --- games -------------------------------------------------------------
    def add_challenge(self, game_id: str, origin: str, opponent: str, bot: bool) -> None:
        """A Lichess challenge id becomes the game id, so the origin survives a restart."""
        self._run(
            "INSERT OR IGNORE INTO games(id,origin,status,day,opponent,opponent_bot,created) VALUES(?,?,?,?,?,?,?)",
            game_id, origin, "challenge", utc_day(), opponent, int(bot), time.time(),
        )  # fmt: skip

    def drop_challenge(self, game_id: str) -> None:
        self._run("DELETE FROM games WHERE id=? AND status='challenge'", game_id)

    def start_game(self, game_id: str) -> str:
        """Mark as playing (idempotent). Returns the origin."""
        with self._lock:
            now = time.time()
            self._run(
                "INSERT OR IGNORE INTO games(id,origin,status,day,created) VALUES(?,?,?,?,?)",
                game_id, INCOMING, "challenge", utc_day(now), now,
            )  # fmt: skip
            self._run(
                "UPDATE games SET status='playing', day=?, created=? WHERE id=? AND status='challenge'",
                utc_day(now), now, game_id,
            )  # fmt: skip
            return self.game(game_id)["origin"]

    def describe(self, game_id: str, opponent: str, bot: bool, color: str) -> None:
        self._run("UPDATE games SET opponent=?, opponent_bot=?, color=? WHERE id=?", opponent, int(bot), color, game_id)

    def finish_game(self, game_id: str, result: str, ending: str, moves: str) -> bool:
        """Record the end once. An empty result means the game was aborted. True if this call did it."""
        with self._lock:
            row = self.game(game_id)
            if row is None or row["status"] in ("finished", "aborted"):
                return False
            # Only draws and losses teach us something.
            self._run(
                "UPDATE games SET status=?, result=?, ending=?, moves=?, finished=?, trained=? WHERE id=?",
                "finished" if result else "aborted", result, ending, moves, time.time(),
                0 if result in ("draw", "loss") and moves else 1, game_id,
            )  # fmt: skip
            return True

    def game(self, game_id: str) -> sqlite3.Row | None:
        r = self._run("SELECT * FROM games WHERE id=?", game_id)
        return r[0] if r else None

    def open_games(self) -> list[sqlite3.Row]:
        return self._run("SELECT * FROM games WHERE status='playing'")

    def goal_games(self, day: str) -> int:
        return self._one("SELECT COUNT(*) FROM games WHERE day=? AND origin=? AND status='finished'", day, OUTGOING)

    def bot_games(self, day: str) -> int:
        """Games that use up Lichess's daily bot-versus-bot allowance."""
        return self._one(
            "SELECT COUNT(*) FROM games WHERE day=? AND opponent_bot=1 AND status IN ('playing','finished','aborted')", day
        )

    def results(self, day: str) -> dict[str, int]:
        return dict(
            self._run("SELECT result, COUNT(*) FROM games WHERE day=? AND status='finished' GROUP BY result", day)
        )  # type: ignore[arg-type]

    def games_against(self, day: str) -> dict[str, int]:
        rows = self._run("SELECT lower(opponent), COUNT(*) FROM games WHERE day=? GROUP BY 1", day)
        return {r[0]: r[1] for r in rows}

    # --- training ----------------------------------------------------------
    def untrained(self) -> list[sqlite3.Row]:
        return self._run("SELECT * FROM games WHERE status='finished' AND trained=0 ORDER BY finished")

    def mark_trained(self, game_id: str) -> None:
        self._run("UPDATE games SET trained=1 WHERE id=?", game_id)

    def training_failed(self, game_id: str, max_tries: int = 3) -> None:
        self._run(
            "UPDATE games SET train_tries=train_tries+1, trained=CASE WHEN train_tries+1>=? THEN -1 ELSE 0 END WHERE id=?",
            max_tries, game_id,
        )  # fmt: skip

    # --- opponents to leave alone for a while ------------------------------
    def avoid(self, name: str, seconds: float, reason: str) -> None:
        self._run(
            "INSERT INTO avoid VALUES(?,?,?) ON CONFLICT(name) DO UPDATE "
            "SET reason=CASE WHEN excluded.until>until THEN excluded.reason ELSE reason END, until=MAX(until,excluded.until)",
            name.lower(), time.time() + seconds, reason,
        )  # fmt: skip

    def avoided(self) -> set[str]:
        return {r[0] for r in self._run("SELECT name FROM avoid WHERE until>?", time.time())}

    def close(self) -> None:
        with self._lock:
            self._db.close()
