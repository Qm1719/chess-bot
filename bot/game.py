"""Plays one Lichess game in its own thread and survives connection losses."""

from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

import chess
import chess.pgn

from .api import ApiError, Lichess, RateLimited
from .config import Config
from .engine import Engine
from .state import State

log = logging.getLogger("bot.game")

ONGOING = {"created", "started"}
NO_GAME = {"aborted", "noStart"}


def outcome(status: str, winner: str | None, color: str) -> str:
    """win / loss / draw, or '' if there was no real game."""
    if status in NO_GAME:
        return ""
    if winner:
        return "win" if winner == color else "loss"
    return "draw"


def save_pgn(cfg: Config, row: Any, me: str) -> None:
    """A readable copy for you; training uses the database."""
    board = chess.Board()
    for u in row["moves"].split():
        board.push_uci(u)
    pgn = chess.pgn.Game.from_board(board)
    white, black = (me, row["opponent"]) if row["color"] == "white" else (row["opponent"], me)
    result = {"draw": "1/2-1/2", "win": "1-0", "loss": "0-1"}[row["result"]]
    if row["color"] == "black" and row["result"] != "draw":
        result = {"1-0": "0-1", "0-1": "1-0"}[result]
    pgn.headers.update(
        Event="Lichess", Site=f"{cfg.url}/{row['id']}", White=white, Black=black, Result=result, Termination=row["ending"]
    )
    pgn.headers["Date"] = f"{row['day'][:4]}.{row['day'][4:6]}.{row['day'][6:]}"
    folder = cfg.data_dir / "games" / row["day"]
    folder.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^\w .-]", "_", f"{white} vs {black} - {row['id']}.pgn")
    Path(folder / name).write_text(f"{pgn}\n", encoding="utf-8")


class GameThread(threading.Thread):
    def __init__(self, cfg: Config, api: Lichess, state: State, me: str, game_id: str, origin: str) -> None:
        super().__init__(name=f"game-{game_id}", daemon=True)
        self.cfg, self.api, self.state, self.me = cfg, api, state, me
        self.id, self.origin = game_id, origin
        self.engine = Engine(cfg, game_id)
        self.quit = threading.Event()  # leave without finishing (bot is shutting down)
        self.color = ""
        self.opponent = "?"
        self.start_fen = "startpos"
        self.ply = 0
        self.scores: list[int] = []
        self.answered = -1  # ply we already replied to on this connection
        self.last_progress = time.monotonic()
        self._claim: threading.Timer | None = None

    # --- connection loop ---------------------------------------------------
    def run(self) -> None:
        log.info("game %s (%s) started: %s/%s", self.id, self.origin, self.cfg.url, self.id)
        delay = 1.0
        try:
            while not self.quit.is_set():
                connected = time.monotonic()
                try:
                    if self._follow():
                        return
                    log.warning("game %s: stream closed", self.id)
                except RateLimited as e:
                    delay = max(delay, min(e.seconds, 60))
                    log.warning("game %s: %s", self.id, e)
                except ApiError as e:
                    log.warning("game %s: %s", self.id, e)
                    if e.status == 404:
                        return  # the main loop looks up how it ended
                if time.monotonic() - connected > 30:
                    delay = 1.0
                if self.quit.wait(delay):
                    return
                delay = min(delay * 2, 15)
        except Exception:
            log.exception("game %s: unexpected error; the main loop will reopen it", self.id)
        finally:
            self._cancel_claim()
            self.engine.close()

    def _follow(self) -> bool:
        """Read the game until it ends. True when it is over."""
        self.answered = -1
        inc = (0, 0)
        for event in self.api.game(self.id):
            received = time.monotonic()
            if self.quit.is_set():
                return True
            if event is None:
                continue
            kind = event.get("type")
            if kind == "gameFull":
                self._meet(event)
                self.start_fen = event.get("initialFen", "startpos")
                event = event["state"]
                kind = "gameState"
            if kind == "gameState":
                inc = (int(event.get("winc") or 0), int(event.get("binc") or 0))
                if self._update(event, inc, received):
                    return True
            elif kind == "opponentGone":
                self._opponent_gone(event)
        return False

    def _meet(self, full: dict[str, Any]) -> None:
        white, black = full.get("white") or {}, full.get("black") or {}
        self.color = "white" if str(white.get("id", "")).lower() == self.me.lower() else "black"
        other = black if self.color == "white" else white
        self.opponent = str(other.get("name") or other.get("id") or "anonymous")
        self.state.describe(self.id, self.opponent, other.get("title") == "BOT", self.color)
        if not (full.get("state") or {}).get("moves") and self.cfg.greeting.lower() != "none":
            self._quietly(self.api.chat, self.id, self.cfg.greeting)

    # --- one position ------------------------------------------------------
    def _update(self, s: dict[str, Any], inc: tuple[int, int], received: float) -> bool:
        moves = str(s.get("moves") or "").split()
        if len(moves) != self.ply:
            self.last_progress = time.monotonic()
        self.ply = len(moves)
        status = str(s.get("status") or "started")
        if status not in ONGOING:
            self._finish(status, s.get("winner"), " ".join(moves))
            return True
        self._cancel_claim()

        theirs = "b" if self.color == "white" else "w"
        if s.get(f"{theirs}draw"):
            fine = len(self.scores) >= 3 and max(self.scores[-3:]) <= 10
            self._quietly(self.api.game_action, self.id, "draw/yes" if fine else "draw/no")
        if s.get(f"{theirs}takeback"):
            self._quietly(self.api.game_action, self.id, "takeback/no")

        if self.answered == len(moves):
            return False
        board = chess.Board() if self.start_fen == "startpos" else chess.Board(self.start_fen)
        for u in moves:
            board.push_uci(u)
        my_turn = board.turn == (self.color == "white")
        if not my_turn or not any(board.legal_moves):
            return False

        times = [int(s.get("wtime") or 60_000), int(s.get("btime") or 60_000)]
        mine = 0 if board.turn else 1
        lag = int((time.monotonic() - received) * 1000)
        # Never hand the engine less than a sliver, or it cannot think at all.
        times[mine] = max(times[mine] - lag - self.cfg.overhead_ms, times[mine] // 4, 50)
        reply = self.engine.play(board, times[0], times[1], *inc)
        if reply.score is not None:
            self.scores.append(reply.score)
        self.api.move(self.id, reply.move.uci(), self._offer_draw(board))
        self.answered = len(moves)
        self.last_progress = time.monotonic()
        log.debug("game %s ply %d: %s (%s, %s)", self.id, len(moves), reply.move, reply.score, reply.note)
        return False

    def _offer_draw(self, board: chess.Board) -> bool:
        last = self.scores[-10:]
        return (
            board.ply() % 20 < 2
            and chess.popcount(board.occupied) <= 10
            and len(last) == 10
            and all(abs(x) <= 5 for x in last)
        )

    def _finish(self, status: str, winner: str | None, moves: str) -> None:
        result = outcome(status, winner, self.color)
        if record_end(self.cfg, self.state, self.me, self.id, result, status, moves) and result:
            if self.cfg.goodbye.lower() != "none":
                self._quietly(self.api.chat, self.id, self.cfg.goodbye)

    # --- absent opponents --------------------------------------------------
    def _opponent_gone(self, e: dict[str, Any]) -> None:
        self._cancel_claim()
        if e.get("gone") and e.get("claimWinInSeconds") is not None:
            self._claim = threading.Timer(
                float(e["claimWinInSeconds"]) + 0.5, self._quietly, (self.api.game_action, self.id, "claim-victory")
            )
            self._claim.daemon = True
            self._claim.start()

    def _cancel_claim(self) -> None:
        if self._claim is not None:
            self._claim.cancel()
            self._claim = None

    def abort_if_idle(self, seconds: float) -> None:
        if self.ply < 2 and time.monotonic() - self.last_progress > seconds:
            log.info("game %s: opponent never moved, aborting", self.id)
            self.last_progress = time.monotonic()
            self._quietly(self.api.game_action, self.id, "abort")

    def _quietly(self, fn: Any, *args: Any) -> None:
        """For calls that must never disturb the game."""
        try:
            fn(*args)
        except ApiError as e:
            log.debug("game %s: %s", self.id, e)


def record_end(cfg: Config, state: State, me: str, game_id: str, result: str, ending: str, moves: str) -> bool:
    if not state.finish_game(game_id, result, ending, moves):
        return False
    row = state.game(game_id)
    assert row is not None
    log.info("game %s vs %s ended: %s (%s)", game_id, row["opponent"], result or "no result", ending)
    if result:
        try:
            save_pgn(cfg, row, me)
        except Exception as e:  # a bad file name or full disk must not stop the bot
            log.warning("could not save PGN for %s: %s", game_id, e)
    return True
