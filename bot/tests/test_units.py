"""Fast tests of the parts. Run all: python3 -m unittest discover -s bot/tests -t ."""

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import chess

from bot import plan, state, worker
from bot.config import ROOT, ConfigError, _read_env_file, load_config
from bot.engine import Engine
from bot.game import outcome
from bot.state import INCOMING, OUTGOING, State


def make_config(folder: Path, **env: str):
    base = {
        "LICHESS_TOKEN": "x", "BOT_DATA_DIR": str(folder), "EXPERIENCE_BOOK_DB": str(folder / "exp.sqlite3"),
        "GREETING": "none", "GOODBYE": "none",
    }  # fmt: skip
    return load_config({**base, **env})


class Base(unittest.TestCase):
    def setUp(self) -> None:
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name)


class PlanTest(unittest.TestCase):
    def step(self, **k) -> str:
        return plan.next_step(**{**dict(done=0, cycles=0, per_cycle=25, cycles_per_day=3, capped=False, untrained=0), **k})

    def test_full_day(self) -> None:
        done = cycles = 0
        seen = []
        while (s := self.step(done=done, cycles=cycles, untrained=1)) != plan.REST:
            seen.append(s)
            done += s == plan.PLAY
            cycles += s == plan.TRAIN
        self.assertEqual(seen, ([plan.PLAY] * 25 + [plan.TRAIN]) * 3)

    def test_cap(self) -> None:
        self.assertEqual(self.step(done=40, cycles=1, capped=True, untrained=3), plan.FINAL_TRAIN)
        self.assertEqual(self.step(done=40, cycles=1, capped=True), plan.REST)
        self.assertEqual(self.step(done=50, cycles=1, capped=True), plan.TRAIN)


class ConfigTest(Base):
    def test_env_file(self) -> None:
        f = self.dir / "e"
        f.write_text("# c\nA=1 # note\nB='x # y'\nexport C=3\nD=\nE=a=b\n")
        self.assertEqual(_read_env_file(f), {"A": "1", "B": "x # y", "C": "3", "E": "a=b"})

    def test_problems_are_listed(self) -> None:
        with self.assertRaises(ConfigError) as e:
            make_config(self.dir, LICHESS_TOKEN="", MATCH_TIME_CONTROLS="3min", GAMES_PER_CYCLE="many")
        for word in ("LICHESS_TOKEN", "MATCH_TIME_CONTROLS", "GAMES_PER_CYCLE"):
            self.assertIn(word, str(e.exception))

    def test_secrets_are_not_printed(self) -> None:
        self.assertNotIn("sesame", repr(make_config(self.dir, LICHESS_TOKEN="sesame")))


class StateTest(Base):
    def test_counts_survive_reopening_and_reset_next_day(self) -> None:
        s = State(self.dir / "b.db")
        for i, (origin, bot, result) in enumerate(
            [(OUTGOING, True, "win"), (OUTGOING, True, "loss"), (OUTGOING, True, ""), (INCOMING, False, "draw")]
        ):
            s.add_challenge(f"g{i}", origin, "O", bot)
            s.start_game(f"g{i}")
            self.assertTrue(s.finish_game(f"g{i}", result, "mate", "e2e4"))
            self.assertFalse(s.finish_game(f"g{i}", "loss", "again", ""))
        s.close()
        s = State(self.dir / "b.db")
        day = state.utc_day()
        self.assertEqual((s.goal_games(day), s.bot_games(day), len(s.untrained())), (2, 3, 2))
        tomorrow = state.utc_day(time.time() + 86400)
        self.assertEqual((s.goal_games(tomorrow), s.bot_games(tomorrow), s.cycles(tomorrow)), (0, 0, 0))
        self.assertEqual(len(s.untrained()), 2)  # yesterday's lessons are still used

    def test_game_belongs_to_the_day_it_started(self) -> None:
        s = State(self.dir / "b.db")
        with mock.patch("bot.state.time.time", return_value=86400 * 20000 - 5.0):
            s.start_game("a")
        with mock.patch("bot.state.time.time", return_value=86400 * 20000 + 5.0):
            s.finish_game("a", "win", "mate", "e2e4")
        self.assertEqual(s.game("a")["day"], state.utc_day(86400 * 20000 - 5))

    def test_training_gives_up_after_three_failures(self) -> None:
        s = State(self.dir / "b.db")
        s.start_game("a")
        s.finish_game("a", "loss", "mate", "e2e4")
        for left in (1, 1, 0):
            s.training_failed("a")
            self.assertEqual(len(s.untrained()), left)

    def test_outcome(self) -> None:
        self.assertEqual(outcome("mate", "white", "white"), "win")
        self.assertEqual(outcome("resign", "white", "black"), "loss")
        self.assertEqual(outcome("stalemate", None, "white"), "draw")
        self.assertEqual(outcome("aborted", None, "white"), "")


class ChallengeTest(Base):
    def ask(self, w: worker.Worker, **k) -> str:
        c = {
            "challenger": {"id": "a", "name": "A", "rating": k.get("rating", 1800), "title": "BOT" if k.get("bot") else None},
            "variant": {"key": k.get("variant", "standard")}, "rated": k.get("rated", True),
            "timeControl": {"type": k.get("type", "clock"), "limit": k.get("base", 180), "increment": k.get("inc", 0)},
        }  # fmt: skip
        return w.refusal(c)

    def test_rules(self) -> None:
        w = worker.Worker(make_config(self.dir, ACCEPT_MIN_RATING="1700", ACCEPT_MAX_RATING="1900", ACCEPT_MODES="rated"))
        self.assertEqual(self.ask(w), "")
        self.assertEqual(self.ask(w, bot=True), "")
        for k, reason in [
            ({"rating": 1699}, "generic"), ({"rating": 1901}, "generic"), ({"variant": "atomic"}, "standard"),
            ({"type": "correspondence"}, "timeControl"), ({"base": 60}, "tooFast"), ({"base": 900}, "tooSlow"),
            ({"rated": False}, "rated"),
        ]:  # fmt: skip
            self.assertEqual(self.ask(w, **k), reason, k)
        w.accepted["x"] = 0.0
        self.assertEqual(self.ask(w), "later")

    def test_bot_cap_does_not_block_humans(self) -> None:
        w = worker.Worker(make_config(self.dir))
        w.state.put("capped_until", time.time() + 100)
        self.assertEqual((self.ask(w), self.ask(w, bot=True)), ("", "later"))

    def test_opponents_are_filtered_and_rotated(self) -> None:
        w = worker.Worker(make_config(self.dir, MATCH_MIN_RATING="1600", MATCH_MAX_RATING="1700"))
        bots = [{"id": n.lower(), "username": n, "perfs": {"blitz": {"rating": r}}} for n, r in
                [("Low", 1599), ("A", 1600), ("B", 1700), ("C", 1650), ("High", 1701)]]  # fmt: skip
        w.state.add_challenge("g", OUTGOING, "A", True)
        w.state.avoid("C", 100, "test")
        self.assertEqual({w.pick_opponent(bots, "blitz")["username"] for _ in range(20)}, {"B"})
        self.assertIsNone(w.pick_opponent(bots, "rapid"))


class EngineTest(Base):
    def fake(self, body: str) -> str:
        f = self.dir / "engine.sh"
        f.write_text("#!/bin/bash\n" + body)
        f.chmod(0o755)
        return str(f)

    def play(self, path: str | None = None) -> tuple:
        cfg = make_config(self.dir, **({"ENGINE_PATH": path} if path else {}))
        e = Engine(cfg, "g")
        self.addCleanup(e.close)
        t = time.monotonic()
        board = chess.Board("r1bq1rk1/pp2bppp/2n1pn2/2pp4/3P1B2/2PBPN2/PP1N1PPP/R2QK2R w KQ - 0 9")
        r = e.play(board, 2000, 2000, 0, 0)
        self.assertIn(r.move, board.legal_moves)
        return r, time.monotonic() - t

    def test_real_engine(self) -> None:
        r, dt = self.play()
        self.assertTrue(r.note.startswith("depth"))
        self.assertLess(dt, 3)

    def test_broken_engines_still_give_a_legal_move(self) -> None:
        with self.assertLogs("bot.engine", "ERROR"):
            for body in ("exit 1\n", 'read a; echo uciok; read b; read c; read d; echo readyok; read e; read f; echo "bestmove a1a8"\n'):
                self.assertEqual(self.play(self.fake(body))[0].note, "fallback")

    def test_hung_engine_is_replaced_in_time(self) -> None:
        body = "read a; echo uciok; read b; read c; read d; echo readyok; sleep 1000\n"
        with self.assertLogs("bot.engine", "ERROR"):
            r, dt = self.play(self.fake(body))
        self.assertEqual(r.note, "fallback")
        self.assertLess(dt, 12)


class TrainTest(Base):
    def test_learns_and_engine_uses_it(self) -> None:
        import sys

        from bot.train import train

        cfg = make_config(self.dir, TRAIN_DEPTH_SCAN="10", TRAIN_DEPTH_CHECK="12")
        if not cfg.stockfish.is_file():
            self.skipTest("no Stockfish")
        s = State(self.dir / "bot.db")
        # Black (us) overlooks the attack on f7: 3...Nf6?? 4.Qxf7#
        moves = "e2e4 e7e5 d1h5 b8c6 f1c4 g8f6 h5f7"
        s.start_game("a")
        s.describe("a", "Opp", False, "black")
        s.finish_game("a", "loss", "mate", moves)
        out = train(cfg, s, threading.Event())
        self.assertEqual((out.games, out.failed, len(s.untrained())), (1, 0, 0))
        self.assertGreaterEqual(out.moves, 1)
        sys.path[:0] = [str(ROOT / "engine"), str(ROOT / "data")]
        import experience_book

        board = chess.Board()
        for u in moves.split()[:5]:
            board.push_uci(u)
        con = experience_book._connect(str(cfg.experience_db))
        # Teach an odd but legal move, to prove the engine reads the same position key.
        experience_book.add_entry(con, board.fen(), "a7a5", 1, None)
        con.close()
        with mock.patch.dict(os.environ, {"CHESS_BOT_ROOT": str(ROOT)}):
            e = Engine(cfg, "g")
            self.addCleanup(e.close)
            # Skip the opening book by using a later move number.
            late = chess.Board(board.fen().rsplit(" ", 1)[0] + " 20")
            r = e.play(late, 5000, 5000, 0, 0)
        self.assertEqual((r.move.uci(), r.note), ("a7a5", "experience book"))

    def test_lessons_after_a_double_pawn_push_are_found(self) -> None:
        import sys

        sys.path[:0] = [str(ROOT / "engine"), str(ROOT / "data")]
        import experience_book

        cfg = make_config(self.dir)
        board = chess.Board()
        for san in "Nf3 Nf6 Ng1 Ng8".split() * 3 + ["a4", "a6", "h4"]:
            board.push_san(san)
        con = experience_book._connect(str(cfg.experience_db))
        experience_book.add_entry(con, board.fen(), "h7h6", 1, None)
        con.close()
        e = Engine(cfg, "g")
        self.addCleanup(e.close)
        r = e.play(board, 3000, 3000, 0, 0)
        self.assertEqual((r.move.uci(), r.note), ("h7h6", "experience book"))

    def test_interrupted_training_keeps_the_game(self) -> None:
        from bot.train import train

        s = State(self.dir / "bot.db")
        s.start_game("a")
        s.describe("a", "Opp", False, "black")
        s.finish_game("a", "loss", "mate", "e2e4 e7e5")
        stop = threading.Event()
        stop.set()
        self.assertTrue(train(make_config(self.dir), s, stop).interrupted)
        self.assertEqual((len(s.untrained()), s.untrained()[0]["train_tries"]), (1, 0))


if __name__ == "__main__":
    unittest.main()
