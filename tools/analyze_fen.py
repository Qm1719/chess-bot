"""
analyze_fen.py (v5)

Quick analysis driver for your submission v5 engine from a single FEN.

Configure these at the top:
- FEN: position to analyze
- MODE: "time", "depth", or "both"
- TIME_LIMIT_S: seconds for choose_move()
- DEPTH: fixed depth for alpha-beta (ply depth)

Run:
  py analyze_fen.py
  py analyze_fen.py "<fen>"
  py analyze_fen.py --rust
  py analyze_fen.py --rust "<fen>"
  py analyze_fen.py --rust --moves "e2e4 e7e5 ..." --go "go wtime 250713 winc 3000"
  py repro_blunders.py yu4sNOJm
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

# ──────────────────────────────────────────────────────────────────────────────
# Config (edit these)

# 5b2/8/r5k1/p4p2/P2R4/2PK4/1P4P1/8 b - - 0 40
# rn1qk2r/pQ2b3/2p2pp1/8/8/2N5/PPP2PPP/R3K2R b KQkq - 4 17
# rn1qkb1r/pp3pp1/2p1pnp1/8/2BP4/2N5/PPP1QPPP/R1B1K2R w KQkq - 0 10

FEN = "r1bqkb1r/2ppnppp/2n5/1p1B4/p2NP3/8/PPP2PPP/RNBQK2R w KQkq - 1 9"
MODE = "time"  # "time" | "depth" | "both"

TIME_LIMIT_S = 60
DEPTH = 4  # ply depth (>= 1). Depth 7-9 can be slow.
TOP_N = 3  # how many root moves to print for depth mode
PRINT_TOP_N_IN_TIME_MODE = True  # print top-N from time-bounded search (MultiPV-ish)
TIME_MODE_MAX_DEPTH = 99  # hard cap for time-bounded iterative deepening

LEVEL = 10  # engine level (affects choose_move max depth)
ENGINE_INFO = True  # set V4_SEARCH_INFO=1 to print depth/score/nodes during choose_move
USE_EXPERIENCE_BOOK = True  # use experience_book.sqlite3 if present

# ──────────────────────────────────────────────────────────────────────────────


def _v5_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _add_paths() -> None:
    v5_root = _v5_root()
    engine = v5_root / "engine"
    data = v5_root / "data"
    for p in (engine, data, v5_root):
        s = str(p)
        if s not in sys.path:
            sys.path.insert(0, s)


def _first_existing(*candidates: Path) -> Path | None:
    for p in candidates:
        if p.is_file() or p.is_dir():
            return p
    return None


def _setup_python_env() -> None:
    root = _v5_root()
    os.environ.setdefault("OPPOCHESS_CHESS_ROOT", str(root))
    if USE_EXPERIENCE_BOOK:
        os.environ.setdefault("V4_EXPERIENCE_BOOK", "1")
    os.environ.setdefault("SF_NNUE", "1")
    os.environ.pop("NNUE_OFF", None)

    tb = _first_existing(
        root / "data" / "3-4-5_pieces_Syzygy" / "3-4-5",
        root / "chess" / "data" / "3-4-5_pieces_Syzygy" / "3-4-5",
    )
    if tb is not None:
        os.environ.setdefault("SYZYGY_PATH", str(tb))

    nnue = _first_existing(
        root / "data" / "nnue" / "nn-c288c895ea92.nnue",
        root / "chess" / "data" / "nnue" / "nn-c288c895ea92.nnue",
        root / "nn-c288c895ea92.nnue",
    )
    if nnue is not None:
        os.environ.setdefault("OPPOCHESS_NNUE_PATH", str(nnue))
        os.environ.setdefault("SF_NNUE_FILE", str(nnue))

    exp = _first_existing(
        root / "data" / "experience_book.sqlite3",
        root / "chess" / "data" / "experience_book.sqlite3",
    )
    if exp is not None:
        os.environ.setdefault("V4_EXPERIENCE_BOOK_PATH", str(exp))


def _rust_binary(*, phone: bool = False) -> Path:
    env = os.environ.get("OPPOCHESS_RUST", "").strip()
    if env:
        return Path(env)
    root = _v5_root()
    candidates: list[Path] = []
    if phone:
        candidates.extend(
            (
                root / "rustchess" / "target" / "aarch64-unknown-linux-gnu" / "release" / "oppochess",
                root / "rustchess" / "target" / "aarch64-unknown-linux-gnu" / "release" / "oppochess.exe",
            )
        )
    exe = "chess-bot-rust.exe" if os.name == "nt" else "chess-bot-rust"
    candidates.append(root / "engine" / "rust" / "bin" / exe)
    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[-1]


def fen_from_uci_moves(uci_moves: list[str]) -> str:
    import chess

    b = chess.Board()
    for u in uci_moves:
        b.push_uci(u)
    return b.fen()


def _rust_dll_candidates(binary: Path) -> list[Path]:
    root = _v5_root()
    out: list[Path] = []
    lib = "sf_nnue_bridge.dll" if os.name == "nt" else "sf_nnue_bridge.so"
    if binary.parent:
        out.append(binary.parent / lib)
    env_dll = os.environ.get("OPPOCHESS_NNUE_DLL", "").strip()
    if env_dll:
        out.append(Path(env_dll))
    out.append(root / "engine" / "sf_nnue_bridge" / lib)
    # De-dupe while preserving order.
    seen: set[str] = set()
    unique: list[Path] = []
    for p in out:
        key = str(p.resolve()) if p.exists() else str(p)
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return unique


def _rust_dll_path(binary: Path) -> Path | None:
    for p in _rust_dll_candidates(binary):
        if p.is_file():
            return p
    return None


def _rust_env(*, binary: Path, allow_nnue: bool = True) -> dict[str, str]:
    env = os.environ.copy()
    _setup_python_env()
    env.update(os.environ)
    env.setdefault("OPPOCHESS_CHESS_ROOT", str(_v5_root()))
    env.setdefault("CHESS_BOT_ROOT", str(_v5_root()))
    env.setdefault("V4_EXPERIENCE_BOOK", "1")
    if allow_nnue:
        env["SF_NNUE"] = "1"
        dll = _rust_dll_path(binary)
        if dll is not None:
            env["OPPOCHESS_NNUE_DLL"] = str(dll)
    else:
        env["SF_NNUE"] = "0"
    return env


def _rust_run(
    binary: Path,
    args: list[str],
    *,
    allow_nnue: bool,
    timeout_s: float,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    if not binary.is_file():
        raise FileNotFoundError(f"Rust engine not found: {binary}")
    cwd = binary.parent if binary.parent.is_dir() else None
    return subprocess.run(
        [str(binary), *args],
        input=input_text,
        capture_output=True,
        text=True,
        env=_rust_env(binary=binary, allow_nnue=allow_nnue),
        cwd=str(cwd) if cwd else None,
        timeout=max(10.0, timeout_s + 5.0),
    )


def _print_rust_uci_line(line: str) -> None:
    if line.startswith("info string [v4-info]"):
        print(line[len("info string ") :])
    elif line.startswith("info string "):
        print(line.replace("info string ", "[rust-info] ", 1))
    elif line.startswith("info depth "):
        print(line)


def _rust_uci(
    go_line: str,
    *,
    fen: str | None = None,
    uci_moves: list[str] | None = None,
    timeout_s: float,
    allow_nnue: bool = True,
    stream_info: bool = False,
    phone_binary: bool = False,
    game_id: str = "",
) -> tuple[str | None, list[str]]:
    if fen is None and not uci_moves:
        raise ValueError("need fen or uci_moves")
    binary = _rust_binary(phone=phone_binary)
    if uci_moves:
        pos_line = "position startpos moves " + " ".join(uci_moves)
    else:
        pos_line = f"position fen {fen}"
    opts = [f"setoption name Level value {LEVEL}"]
    if game_id:
        opts.append(f'setoption name GameId value {game_id}')
    cmd = (
        "uci\n"
        + "\n".join(opts)
        + "\n"
        "isready\n"
        f"{pos_line}\n"
        f"{go_line}\n"
    )
    if ENGINE_INFO:
        os.environ["V4_SEARCH_INFO"] = "1"
    env = _rust_env(binary=binary, allow_nnue=allow_nnue)
    cwd = binary.parent if binary.parent.is_dir() else None
    if not binary.is_file():
        raise FileNotFoundError(f"Rust engine not found: {binary}")

    proc = subprocess.Popen(
        [str(binary)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=str(cwd) if cwd else None,
        bufsize=1,
    )
    assert proc.stdin is not None
    # "quit" or a closed stdin stops the search, so wait for bestmove first.
    proc.stdin.write(cmd)
    proc.stdin.flush()

    info_lines: list[str] = []
    best: str | None = None
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\n\r")
        if line.startswith("info "):
            info_lines.append(line)
            if stream_info:
                _print_rust_uci_line(line)
        elif line.startswith("bestmove "):
            parts = line.split()
            if len(parts) >= 2:
                best = parts[1].strip()
            proc.stdin.write("quit\n")
            proc.stdin.close()
            break

    try:
        proc.wait(timeout=max(10.0, timeout_s + 5.0))
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError(f"rust uci timed out after {timeout_s:.1f}s") from None

    if proc.returncode != 0:
        err = (proc.stderr.read() if proc.stderr else "")[:300]
        raise RuntimeError(f"rust exit={proc.returncode} stderr={err.strip()}")
    return best, info_lines


def print_static_eval_rust(fen: str, *, allow_nnue: bool = True) -> None:
    """Handcrafted static eval; the engine only reports NNUE through its search scores."""
    try:
        proc = _rust_run(_rust_binary(), ["--eval", fen], allow_nnue=allow_nnue, timeout_s=30.0)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip()[:200])
        cp_white = int(proc.stdout.split()[0])
    except Exception as e:
        print(f"[rust-static] eval failed: {e}")
        return
    stm = _stm_from_fen(fen)
    print(f"[rust-static] stm={stm} eval_stm_cp={_cp_stm(cp_white, stm)} eval_white_cp={cp_white} (handcrafted, not NNUE)")


def _stm_from_fen(fen: str) -> str:
    parts = fen.split()
    return parts[1] if len(parts) > 1 else "w"


def _cp_stm(cp_white: int, stm: str) -> int:
    return cp_white if stm == "w" else -cp_white


def print_pst_eval(fen: str) -> None:
    try:
        from position import Position  # type: ignore
        from evaluation import evaluate  # type: ignore

        pos0 = Position.from_fen(fen)
        cp_white = int(evaluate(pos0))
        stm = _stm_from_fen(fen)
        print(f"[pst] stm={stm} eval_stm_cp={_cp_stm(cp_white, stm)} eval_white_cp={cp_white}")
    except Exception as e:
        print(f"[pst] eval failed: {e}")


def print_python_nnue_eval(fen: str) -> None:
    try:
        from position import Position  # type: ignore
        from agents_v4 import _sf_nnue_eval_white_cp  # type: ignore

        pos0 = Position.from_fen(fen)
        cp_white = _sf_nnue_eval_white_cp(pos0)
        stm = _stm_from_fen(fen)
        if cp_white is None:
            print("[python-nnue] unavailable (SF_NNUE off or bridge missing)")
            return
        cp_white = int(cp_white)
        print(
            f"[python-nnue] stm={stm} eval_stm_cp={_cp_stm(cp_white, stm)} "
            f"eval_white_cp={cp_white}"
        )
    except Exception as e:
        print(f"[python-nnue] eval failed: {e}")


def print_search_eval(fen: str) -> None:
    """Blended eval used inside alpha-beta (_eval_current)."""
    try:
        from position import Position, WHITE  # type: ignore
        from agents_v4 import _eval_current  # type: ignore

        pos0 = Position.from_fen(fen)
        cp_stm = int(_eval_current(pos0))
        stm = "w" if pos0.side == WHITE else "b"
        cp_white = cp_stm if stm == "w" else -cp_stm
        print(f"[search-eval] stm={stm} eval_stm_cp={cp_stm} eval_white_cp={cp_white}")
    except Exception as e:
        print(f"[search-eval] eval failed: {e}")


def bestmove_by_time(fen: str, time_limit_s: float) -> str | None:
    from position import Position  # type: ignore
    from agents_v4 import get_agent  # type: ignore

    pos = Position.from_fen(fen)
    agent = get_agent(LEVEL)
    if ENGINE_INFO:
        os.environ["V4_SEARCH_INFO"] = "1"
    t0 = time.perf_counter()
    mv = agent.choose_move(pos, time_limit_s=time_limit_s, repetition_base={pos.key: 1})
    dt = time.perf_counter() - t0
    print(f"[time]  think={time_limit_s:.2f}s elapsed={dt:.2f}s bestmove={mv.uci() if mv else None}")
    return mv.uci() if mv else None


def bestmove_by_time_rust(
    fen: str | None,
    time_limit_s: float,
    *,
    allow_nnue: bool = True,
    uci_moves: list[str] | None = None,
    go_line: str | None = None,
    phone_binary: bool = False,
    game_id: str = "",
) -> str | None:
    if go_line is None:
        ms = max(50, int(time_limit_s * 1000))
        go_line = f"go movetime {ms}"
    t0 = time.perf_counter()
    best, _info_lines = _rust_uci(
        go_line,
        fen=fen,
        uci_moves=uci_moves,
        timeout_s=time_limit_s,
        allow_nnue=allow_nnue,
        stream_info=ENGINE_INFO,
        phone_binary=phone_binary,
        game_id=game_id,
    )
    dt = time.perf_counter() - t0
    print(f"[time]  {go_line} elapsed={dt:.2f}s bestmove={best}")
    return best


def top_moves_by_time(fen: str, time_limit_s: float, top_n: int) -> list[tuple[str, int, int]]:
    """
    Time-bounded iterative deepening at the root using the engine's alpha-beta.
    Returns list of (uci, score, depth_reached) from the last fully-completed depth.
    Score is in centipawns from the side-to-move perspective.
    """
    from position import Position  # type: ignore
    from agents_v4 import _alpha_beta, _MAX_PLY, _SearchTimeout  # type: ignore
    from tt import TranspositionTable  # type: ignore

    pos = Position.from_fen(fen)
    root_moves = list(pos.legal_moves())
    if not root_moves:
        return []

    deadline = time.perf_counter() + max(0.0, float(time_limit_s))
    tt = TranspositionTable()

    root_order = [m for m in root_moves]
    last_completed: list[tuple[str, int, int]] = []

    for depth in range(1, max(1, int(TIME_MODE_MAX_DEPTH)) + 1):
        if time.perf_counter() >= deadline:
            break

        scored: list[tuple[int, str]] = []
        if last_completed:
            prev_rank = {uci: i for i, (uci, _, _) in enumerate(last_completed)}
            root_order.sort(key=lambda m: prev_rank.get(m.uci(), 9999))

        try:
            for mv in root_order:
                nodes_ref = [0]
                killers = [[None, None] for _ in range(_MAX_PLY)]
                history: dict[tuple[int, int, int], int] = {}
                rep = {pos.key: 1}

                u = pos.push(mv)
                rep[pos.key] = rep.get(pos.key, 0) + 1
                try:
                    score = -_alpha_beta(
                        pos,
                        depth - 1,
                        -10**9,
                        10**9,
                        nodes_ref,
                        tt,
                        killers,
                        history,
                        rep,
                        1,
                        deadline,
                        False,
                    )
                finally:
                    rep[pos.key] -= 1
                    if rep[pos.key] <= 0:
                        rep.pop(pos.key, None)
                    pos.pop(u)

                scored.append((int(score), mv.uci()))
        except _SearchTimeout:
            break

        scored.sort(reverse=True, key=lambda x: x[0])
        last_completed = [(uci, s, depth) for (s, uci) in scored[: max(1, int(top_n))]]

    return last_completed


def bestmove_by_depth(fen: str, depth: int) -> tuple[str | None, int | None]:
    """
    Fixed-depth root search using internal alpha-beta.
    Returns (uci, score_cp_from_side_to_move).
    """
    from position import Position  # type: ignore
    from agents_v4 import _alpha_beta, _MAX_PLY  # type: ignore
    from tt import TranspositionTable  # type: ignore

    if depth < 1:
        raise ValueError("DEPTH must be >= 1")

    pos = Position.from_fen(fen)
    moves = list(pos.legal_moves())
    if not moves:
        print("[depth] no legal moves")
        return None, None

    scored: list[tuple[int, str]] = []
    tt = TranspositionTable()

    t0 = time.perf_counter()
    for mv in moves:
        nodes_ref = [0]
        killers = [[None, None] for _ in range(_MAX_PLY)]
        history: dict[tuple[int, int, int], int] = {}
        rep = {pos.key: 1}

        u = pos.push(mv)
        rep[pos.key] = rep.get(pos.key, 0) + 1
        try:
            score = -_alpha_beta(
                pos,
                depth - 1,
                -10**9,
                10**9,
                nodes_ref,
                tt,
                killers,
                history,
                rep,
                1,
                None,
                False,
            )
        finally:
            rep[pos.key] -= 1
            if rep[pos.key] <= 0:
                rep.pop(pos.key, None)
            pos.pop(u)

        scored.append((int(score), mv.uci()))

    dt = time.perf_counter() - t0
    scored.sort(reverse=True, key=lambda x: x[0])
    best_score, best_uci = scored[0]
    print(f"[depth] depth={depth} elapsed={dt:.2f}s top{TOP_N}:")
    for i, (s, uci) in enumerate(scored[: max(1, TOP_N)], start=1):
        print(f"  {i}. {uci}  score={s}")
    return best_uci, int(best_score)


def bestmove_by_depth_rust(
    fen: str | None,
    depth: int,
    *,
    allow_nnue: bool = True,
    uci_moves: list[str] | None = None,
    phone_binary: bool = False,
    game_id: str = "",
) -> tuple[str | None, None]:
    if depth < 1:
        raise ValueError("DEPTH must be >= 1")
    t0 = time.perf_counter()
    best, _info_lines = _rust_uci(
        f"go depth {depth}",
        fen=fen,
        uci_moves=uci_moves,
        timeout_s=600.0,
        allow_nnue=allow_nnue,
        stream_info=ENGINE_INFO,
        phone_binary=phone_binary,
        game_id=game_id,
    )
    dt = time.perf_counter() - t0
    print(f"[depth] depth={depth} elapsed={dt:.2f}s bestmove={best}")
    print("[depth] top-N root scores not available in --rust mode")
    return best, None


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze a FEN with Python or Rust L10")
    parser.add_argument(
        "--rust",
        action="store_true",
        help="Use the Rust engine (engine/rust/bin) instead of Python agents_v4",
    )
    parser.add_argument(
        "--rust-no-nnue",
        action="store_true",
        help="Disable SF_NNUE for Rust analysis",
    )
    parser.add_argument(
        "--phone",
        action="store_true",
        help="Use aarch64 phone build (target/aarch64-unknown-linux-gnu/release/oppochess)",
    )
    parser.add_argument(
        "--moves",
        metavar="UCI",
        help="UCI move list (space-separated); uses position startpos moves like lichess-bot",
    )
    parser.add_argument(
        "--go",
        metavar="LINE",
        help='UCI go line, e.g. "go wtime 250713 winc 3000" or "go movetime 5000"',
    )
    parser.add_argument(
        "--game-id",
        default="",
        help="Set GameId UCI option (matches phone logs)",
    )
    parser.add_argument(
        "--no-exp-book",
        action="store_true",
        help="Disable experience book (V4_EXPERIENCE_BOOK=0)",
    )
    parser.add_argument(
        "fen",
        nargs="*",
        help="FEN to analyze (default: FEN constant at top of script)",
    )
    args = parser.parse_args()

    fen = " ".join(args.fen).strip() if args.fen else FEN
    uci_moves = args.moves.split() if args.moves else None
    if uci_moves:
        fen = fen_from_uci_moves(uci_moves)
    use_rust = bool(args.rust)
    rust_nnue = not bool(args.rust_no_nnue)
    if args.no_exp_book:
        os.environ["V4_EXPERIENCE_BOOK"] = "0"

    mode = MODE.strip().lower()
    if mode not in {"time", "depth", "both"}:
        raise ValueError('MODE must be "time", "depth", or "both"')

    _add_paths()
    _setup_python_env()

    print("fen", fen)
    if uci_moves:
        print("uci_moves", len(uci_moves), "plies")
    print("engine", "rust" if use_rust else "python")
    if use_rust:
        binary = _rust_binary(phone=bool(args.phone))
        print("binary", binary)
        print("rust_nnue", "on" if rust_nnue else "off (SF_NNUE=0)")
        if rust_nnue:
            dll = _rust_dll_path(binary)
            nnue = _first_existing(
                _v5_root() / "data" / "nnue" / "nn-c288c895ea92.nnue",
                _v5_root() / "chess" / "data" / "nnue" / "nn-c288c895ea92.nnue",
            )
            print("nnue_net", nnue or "(missing)")
            if dll is None:
                print(
                    "[warn] sf_nnue_bridge library not found — "
                    "run: bash engine/rust/build.sh"
                )
    else:
        from agents_v4 import sf_nnue_status  # type: ignore

        nnue = _first_existing(
            _v5_root() / "data" / "nnue" / "nn-c288c895ea92.nnue",
            _v5_root() / "chess" / "data" / "nnue" / "nn-c288c895ea92.nnue",
        )
        print("nnue_net", nnue or "(missing)")
        print(sf_nnue_status())
        print_python_nnue_eval(fen)
        print_pst_eval(fen)

    if use_rust:
        print_static_eval_rust(fen, allow_nnue=rust_nnue)
        print_pst_eval(fen)

    if mode in {"time", "both"}:
        if use_rust:
            if args.go:
                bestmove_by_time_rust(
                    fen,
                    TIME_LIMIT_S,
                    allow_nnue=rust_nnue,
                    uci_moves=uci_moves,
                    go_line=args.go,
                    phone_binary=bool(args.phone),
                    game_id=args.game_id,
                )
            else:
                bestmove_by_time_rust(
                    fen,
                    TIME_LIMIT_S,
                    allow_nnue=rust_nnue,
                    uci_moves=uci_moves,
                    phone_binary=bool(args.phone),
                    game_id=args.game_id,
                )
            if mode == "time" and PRINT_TOP_N_IN_TIME_MODE:
                print("[time-top] not available in --rust mode (use python mode)")
        else:
            bestmove_by_time(fen, TIME_LIMIT_S)
            if mode == "time" and PRINT_TOP_N_IN_TIME_MODE:
                t0 = time.perf_counter()
                top = top_moves_by_time(fen, TIME_LIMIT_S, TOP_N)
                dt = time.perf_counter() - t0
                if top:
                    d = top[0][2]
                    print(f"[time-top] elapsed={dt:.2f}s last_completed_depth={d} top{TOP_N}:")
                    for i, (uci, s, _d) in enumerate(top, start=1):
                        print(f"  {i}. {uci}  score={s}")
                else:
                    print("[time-top] no legal moves")

    if mode in {"depth", "both"}:
        if use_rust:
            bestmove_by_depth_rust(
                fen,
                DEPTH,
                allow_nnue=rust_nnue,
                uci_moves=uci_moves,
                phone_binary=bool(args.phone),
                game_id=args.game_id,
            )
        else:
            bestmove_by_depth(fen, DEPTH)


if __name__ == "__main__":
    main()
