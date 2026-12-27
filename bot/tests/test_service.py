"""The real background service against the fake server: crashes, restarts, a new day."""

import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from bot import state
from bot.config import ROOT
from bot.tests.fake_lichess import FakeLichess


class ServiceTest(unittest.TestCase):
    def begin(self, server: FakeLichess, **env: str) -> None:
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir, self.server = Path(t.name), server
        settings = {
            "LICHESS_TOKEN": "fake", "LICHESS_URL": server.url, "BOT_DATA_DIR": self.dir / "data",
            "EXPERIENCE_BOOK_DB": self.dir / "exp.sqlite3", "GAMES_PER_CYCLE": 2, "CYCLES_PER_DAY": 2,
            "MATCH_CHALLENGE_DELAY": 0, "MATCH_CHALLENGE_WAIT": 1, "MOVE_OVERHEAD_MS": 0,
            "TRAIN_DEPTH_SCAN": 6, "TRAIN_DEPTH_CHECK": 8, **env,
        }  # fmt: skip
        (self.dir / "env").write_text("".join(f"{k}={v}\n" for k, v in settings.items()))
        self.addCleanup(self.cli, "stop", "--now")

    def cli(self, *args: str) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LICHESS", "SELFTRAIN", "DISCORD", "TELEGRAM"))}
        env["BOT_ENV_FILE"] = str(self.dir / "env")
        r = subprocess.run(
            [sys.executable, "main.py", "bot", *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=90
        )
        return r.stdout + r.stderr

    def db(self, sql: str) -> list:
        con = sqlite3.connect(self.dir / "data" / "bot.db", timeout=10)
        try:
            with con:
                return con.execute(sql).fetchall()
        finally:
            con.close()

    def log(self) -> str:
        return "".join((self.dir / "data" / n).read_text() for n in ("supervisor.log", "bot.log") if (self.dir / "data" / n).exists())

    def until(self, what: str, test, seconds: float = 60) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                if test():
                    return
            except sqlite3.OperationalError:
                pass
            time.sleep(0.1)
        self.fail(f"timed out waiting for: {what}\n{self.cli('status')}\n{self.log()[-6000:]}")

    def supervisor(self) -> int:
        return int((self.dir / "data" / "supervisor.pid").read_text())

    def worker(self) -> int:
        out = subprocess.run(["pgrep", "-P", str(self.supervisor())], capture_output=True, text=True).stdout.split()
        return int(out[0])

    def resting(self) -> bool:
        return "done for today" in self.cli("status")

    def goal_done(self) -> bool:
        return self.db("SELECT value FROM kv WHERE key LIKE 'cycles:%'") == [("2",)] and self.resting()

    def test_day_with_crashes_and_new_day(self) -> None:
        sv = FakeLichess(faults=0.15)
        self.begin(sv)
        self.assertIn("running in the background", self.cli("start"))
        self.assertIn("already running", self.cli("start"))
        self.until("first game", lambda: any(g.board.ply() >= 4 for g in sv.live()))
        sv.visitor()
        os.kill(self.worker(), signal.SIGKILL)  # the bot crashes in the middle of a game
        self.until("one game finished", lambda: sv.ended("outgoing") >= 1)
        old = self.worker()
        os.kill(self.supervisor(), signal.SIGKILL)  # power cut
        self.until("orphan gone", lambda: not Path(f"/proc/{old}").exists() or "Z" in Path(f"/proc/{old}/stat").read_text().split()[2], 40)
        self.assertIn("not running", self.cli("status"))
        self.assertIn("running in the background", self.cli("start"))
        self.until("both rounds", self.goal_done, 90)
        self.assertEqual(self.db("SELECT COUNT(*) FROM games WHERE origin='outgoing' AND status='finished'"), [(4,)])
        self.assertEqual(self.db("SELECT COUNT(*) FROM games WHERE status='finished' AND trained=0"), [(0,)])
        self.assertEqual(sv.ended("outgoing"), 4)
        self.assertEqual(sv.illegal, [])
        self.assertEqual(sv.max_live["outgoing"], 1)
        self.assertTrue(list((self.dir / "data" / "games").rglob("*.pgn")))
        # Midnight: yesterday's games stay booked, today starts from zero.
        yesterday = state.utc_day(time.time() - 86400)
        self.db(f"UPDATE games SET day='{yesterday}'")
        self.db(f"UPDATE kv SET key='cycles:{yesterday}' WHERE key LIKE 'cycles:%'")
        self.until("next day's games", lambda: sv.ended("outgoing") >= 5)
        self.cli("stop", "--now")
        self.assertIn("not running", self.cli("status"))

    def test_two_slots_and_graceful_stop(self) -> None:
        sv = FakeLichess(plies=40)
        self.begin(sv, ACCEPT_MIN_RATING="1400", ACCEPT_MAX_RATING="1600")
        self.cli("start")
        self.until("matchmaking game", lambda: sv.live())
        weak, first = sv.visitor("Weak", 1300), sv.visitor("Human", 1500)
        self.until("both slots busy", lambda: len(sv.live()) == 2)
        second = sv.visitor("Late", 1500)
        self.until("declines", lambda: "declined" in sv.challenges[second] and "declined" in sv.challenges[weak])
        self.assertEqual((sv.challenges[weak]["declined"], sv.challenges[second]["declined"]), ("generic", "later"))
        self.assertIn(first, sv.games)
        self.assertIn("finish", self.cli("stop"))
        self.until("stopped", lambda: "not running" in self.cli("status"))
        self.assertEqual(sv.live(), [])  # games were finished, not abandoned
        self.assertEqual(sv.max_live, {"outgoing": 1, "incoming": 1})

    def test_daily_limit_and_outage(self) -> None:
        sv = FakeLichess(daily_cap=1, plies=20)
        self.begin(sv)
        self.cli("start")
        self.until("a game", lambda: any(g.board.ply() >= 2 for g in sv.live()))
        sv.down = True  # internet gone
        time.sleep(4)
        sv.down = False
        self.until("limit respected", self.resting)
        self.assertEqual(sv.ended("outgoing"), 1)
        tries = sum(1 for m, p in sv.log if m == "POST" and p.startswith("/api/challenge/Bot"))
        time.sleep(3)
        self.assertEqual(sum(1 for m, p in sv.log if m == "POST" and p.startswith("/api/challenge/Bot")), tries)
        sv.visitor("Human", 1500)
        self.until("human game after the limit", lambda: sv.ended("incoming") == 1)

    def test_bad_token_stops_with_a_message(self) -> None:
        sv = FakeLichess()
        sv.token_ok = False
        self.begin(sv)
        self.cli("start")
        self.until("gives up", lambda: "not running" in self.cli("status"))
        self.assertIn("rejected the token", self.log())

    def test_declined_challenges_move_on_to_others(self) -> None:
        sv = FakeLichess(answer="decline")
        self.begin(sv)
        self.cli("start")
        names = lambda: [p for m, p in sv.log if m == "POST" and p.startswith("/api/challenge/Bot")]  # noqa: E731
        self.until("several bots asked", lambda: len(names()) >= 4)
        self.assertEqual(len(names()), len(set(names())))


if __name__ == "__main__":
    unittest.main()
