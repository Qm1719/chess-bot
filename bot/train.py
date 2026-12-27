"""Self-training: find our mistakes in drawn and lost games with Stockfish, and
store the better move in the experience book that the engine reads."""

from __future__ import annotations

import logging
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

import chess
import chess.engine

from .config import ROOT, Config
from .state import State

log = logging.getLogger("bot.train")

_MATE = 100_000


class Interrupted(Exception):
    pass


@dataclass
class Summary:
    games: int = 0
    failed: int = 0
    moves: int = 0
    interrupted: bool = False


def _score(sf: chess.engine.SimpleEngine, board: chess.Board, depth: int, us: bool) -> tuple[int, chess.Move | None]:
    outcome = board.outcome(claim_draw=False)
    if outcome is not None:
        return (0 if outcome.winner is None else (_MATE if outcome.winner == us else -_MATE)), None
    # `time` is only a safety net against one endless position.
    info = sf.analyse(board, chess.engine.Limit(depth=depth, time=20))
    pv = info.get("pv") or [None]
    return info["score"].pov(us).score(mate_score=_MATE), pv[0]


def find_mistakes(cfg: Config, moves: list[str], us: bool, stop: threading.Event) -> list[tuple[str, str]]:
    """(position, better move) for each of our mistakes: a quick scan, then a deeper check."""

    def drop(board: chess.Board, played: chess.Move, depth: int) -> tuple[int, chess.Move | None]:
        if stop.is_set():
            raise Interrupted
        best, move = _score(sf, board, depth, us)
        if move is None or move == played:
            return 0, None
        after = board.copy(stack=False)
        after.push(played)
        return best - _score(sf, after, depth - 1, us)[0], move

    found = []
    with chess.engine.SimpleEngine.popen_uci(str(cfg.stockfish), timeout=30) as sf:
        sf.configure({"Threads": 1, "Hash": 64})
        board = chess.Board()
        for u in moves:
            played = chess.Move.from_uci(u)
            if board.turn == us and drop(board, played, cfg.train_depth1)[0] >= cfg.train_mistake_cp:
                loss, better = drop(board, played, cfg.train_depth2)
                if better is not None and loss >= cfg.train_mistake_cp:
                    found.append((board.fen(), better.uci()))
            board.push(played)
    return found


def _store(cfg: Config, found: list[tuple[str, str]]) -> None:
    for p in (ROOT / "engine", ROOT / "data"):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    import experience_book  # type: ignore

    con = experience_book._connect(str(cfg.experience_db))
    try:
        con.execute("PRAGMA busy_timeout=15000")
        for fen, uci in found:
            experience_book.add_entry(con, fen, uci, depth=cfg.train_depth2, score=None)
    finally:
        con.close()


def train(cfg: Config, state: State, stop: threading.Event) -> Summary:
    """Work through every untrained game. Safe to interrupt: each game is saved when done."""
    out = Summary()
    rows = state.untrained()
    if not rows:
        return out
    log.info("training on %d games with %d workers", len(rows), cfg.train_workers)
    with ThreadPoolExecutor(cfg.train_workers) as pool:
        jobs = {pool.submit(find_mistakes, cfg, r["moves"].split(), r["color"] == "white", stop): r for r in rows}
        for job in as_completed(jobs):
            row = jobs[job]
            try:
                found = job.result()
                _store(cfg, found)
            except Interrupted:
                out.interrupted = True
                continue
            except Exception as e:
                if stop.is_set():
                    out.interrupted = True
                    continue
                log.error("training on game %s failed: %s: %s", row["id"], type(e).__name__, e)
                state.training_failed(row["id"])
                out.failed += 1
                continue
            state.mark_trained(row["id"])
            out.games += 1
            out.moves += len(found)
            log.info("trained on %s (%s): %d better moves", row["id"], row["result"], len(found))
    return out
