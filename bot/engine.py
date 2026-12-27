"""Runs the Rust engine. It always returns a legal move, whatever the engine process does."""

from __future__ import annotations

import logging
import os
import queue
import random
import signal
import subprocess
import threading
import time
from dataclasses import dataclass

import chess

from .config import ROOT, Config

log = logging.getLogger("bot.engine")

MATE = 100_000


class EngineError(Exception):
    pass


@dataclass
class Reply:
    move: chess.Move
    score: int | None  # centipawns for us; None when the move came from a book
    note: str = ""


class _Process:
    def __init__(self, cfg: Config, game_id: str) -> None:
        env = dict(os.environ)
        # The GUI launcher sets these for the old Python engine.
        for name in ("NNUE_OFF", "SF_NNUE"):
            env.pop(name, None)
        env.update(
            CHESS_BOT_ROOT=str(ROOT),
            V4_EXPERIENCE_BOOK="1",
            V4_EXPERIENCE_BOOK_PATH=str(cfg.experience_db),
            V4_EXPERIENCE_USAGE_LOG=str(cfg.data_dir / "experience_usage.tsv"),
            V4_GAME_ID=game_id,
        )
        self.p = subprocess.Popen(
            [str(cfg.engine)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        self.lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        try:
            self.send("uci")
            self.wait_for("uciok", 10)
            self.send(f"setoption name Level value {cfg.level}")
            self.send("ucinewgame")
            self.send("isready")
            self.wait_for("readyok", 30)
        except EngineError:
            self.kill()
            raise

    def _pump(self) -> None:
        try:
            for line in self.p.stdout:  # type: ignore[union-attr]
                self.lines.put(line.strip())
        except (OSError, ValueError):
            pass
        self.lines.put(None)
        self.p.stdout.close()  # type: ignore[union-attr]

    def send(self, line: str) -> None:
        try:
            self.p.stdin.write(line + "\n")  # type: ignore[union-attr]
            self.p.stdin.flush()  # type: ignore[union-attr]
        except (OSError, ValueError) as e:
            raise EngineError(f"engine stopped: {e}") from e

    def read(self, timeout: float) -> str:
        try:
            line = self.lines.get(timeout=max(0.001, timeout))
        except queue.Empty:
            raise EngineError("engine did not answer in time") from None
        if line is None:
            raise EngineError(f"engine exited (code {self.p.poll()})")
        return line

    def wait_for(self, word: str, timeout: float) -> None:
        end = time.monotonic() + timeout
        while self.read(end - time.monotonic()) != word:
            pass

    def kill(self) -> None:
        """End the process and anything it started."""
        try:
            if os.name == "nt":
                self.p.kill()
            else:
                os.killpg(self.p.pid, signal.SIGKILL)
        except OSError:
            pass
        self.p.wait()

    def close(self) -> None:
        try:
            self.send("quit")
            self.p.wait(1)
        except (EngineError, subprocess.TimeoutExpired):
            self.kill()
        try:
            self.p.stdin.close()  # type: ignore[union-attr]
        except OSError:
            pass


class Engine:
    def __init__(self, cfg: Config, game_id: str) -> None:
        self.cfg = cfg
        self.game_id = game_id
        self._proc: _Process | None = None

    def warm_up(self) -> None:
        if self._proc is None:
            self._proc = _Process(self.cfg, self.game_id)

    def close(self) -> None:
        if self._proc is not None:
            self._proc.close()
            self._proc = None

    def _ask(self, board: chess.Board, go: str, patience: float) -> Reply:
        self.warm_up()
        p = self._proc
        assert p is not None
        start = "startpos" if board.root().fen() == chess.STARTING_FEN else f"fen {board.root().fen()}"
        moves = " ".join(m.uci() for m in board.move_stack)
        p.send(f"position {start}" + (f" moves {moves}" if moves else ""))
        p.send(go)
        end = time.monotonic() + patience
        score: int | None = None
        note = ""
        while True:
            t = p.read(end - time.monotonic()).split()
            if not t:
                continue
            if t[0] == "bestmove":
                move = chess.Move.from_uci(t[1])
                if move not in board.legal_moves:
                    raise EngineError(f"illegal move {t[1]} in {board.fen()}")
                return Reply(move, score, note)
            if t[0] == "info" and "score" in t:
                i = t.index("score")
                v = int(t[i + 2])
                score = v if t[i + 1] == "cp" else (MATE if v > 0 else -MATE)
                note = f"depth {t[t.index('depth') + 1]}" if "depth" in t else note
            elif t[:2] == ["info", "string"] and "nnue" not in t[2]:
                note = " ".join(t[2:])

    def play(self, board: chess.Board, wtime: int, btime: int, winc: int, binc: int) -> Reply:
        """Times in milliseconds, already reduced by network overhead."""
        mine = wtime if board.turn == chess.WHITE else btime
        go = f"go wtime {wtime} btime {btime} winc {winc} binc {binc}"
        # A healthy engine uses at most a third of the clock for one move.
        attempts = [(go, mine / 1000 * 0.45 + 1.0), ("go movetime 100", 5.0)]
        for go, patience in attempts:
            try:
                return self._ask(board, go, patience)
            except (EngineError, ValueError, IndexError, OSError, AssertionError) as e:
                log.error("game %s: %s; restarting the engine", self.game_id, e)
                if self._proc is not None:
                    self._proc.kill()
                    self.close()
        log.error("game %s: engine unavailable, playing a random legal move", self.game_id)
        return Reply(random.choice(list(board.legal_moves)), None, "fallback")
