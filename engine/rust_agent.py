"""Rust oppochess UCI wrapper for local GUI / match use."""

from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

from position import Position


def _v5_root() -> Path:
    return Path(__file__).resolve().parents[1]


def rust_binary_path() -> Path:
    env = os.environ.get("OPPOCHESS_RUST", "").strip()
    if env:
        return Path(env)
    root = _v5_root()
    for cand in (
        root / "engine" / "rust" / "bin" / "chess-bot-rust",
        root / "engine" / "rust" / "bin" / "chess-bot-rust.exe",
        root / "rustchess" / "target" / "release" / "oppochess",
        root / "rustchess" / "target" / "release" / "oppochess.exe",
        root / "rustchess" / "target_fix" / "release" / "oppochess",
        root / "rustchess" / "target_fix" / "release" / "oppochess.exe",
        root / "lichess-bot" / "engines" / "oppochess",
        root / "chess" / "lichess-bot" / "engines" / "oppochess",
    ):
        if cand.is_file() and cand.stat().st_size > 500_000:
            return cand
    return root / "engine" / "rust" / "bin" / "chess-bot-rust"


def rust_available() -> bool:
    p = rust_binary_path()
    return p.is_file() and p.stat().st_size > 500_000


def _rust_env(*, binary: Path) -> dict[str, str]:
    env = os.environ.copy()
    root = _v5_root()
    env.setdefault("OPPOCHESS_CHESS_ROOT", str(root))
    env.setdefault("CHESS_BOT_ROOT", str(root))
    env.setdefault("V4_EXPERIENCE_BOOK", "1")
    env.setdefault("SF_NNUE", "1")
    dll_dirs = (
        binary.parent,
        root / "rustchess" / "target" / "release",
        root / "rustchess" / "target_fix" / "release",
        root / "engine" / "sf_nnue_bridge",
    )
    for base in dll_dirs:
        for name in ("sf_nnue_bridge.dll", "sf_nnue_bridge.so"):
            dll = base / name
            if dll.is_file():
                env["OPPOCHESS_NNUE_DLL"] = str(dll)
                break
        if "OPPOCHESS_NNUE_DLL" in env:
            break
    return env


def _find_move_by_uci(pos: Position, uci: str):
    for m in pos.legal_moves():
        if m.uci() == uci:
            return m
    return None


class RustMinimaxAgent:
    """Level N via oppochess UCI binary (same interface as agents_v4 MinimaxAgent)."""

    def __init__(self, level: int):
        self.level = max(1, min(10, int(level)))
        self.last_info_string: str | None = None
        self._binary = rust_binary_path()

    @property
    def name(self) -> str:
        return f"Rust-L{self.level}"

    def ponder(self, *args, **kwargs) -> None:
        return None

    def choose_move(
        self,
        pos: Position,
        time_limit_s: float | None = None,
        stop_event=None,
        repetition_base=None,
        key_history=None,
        search_time=None,
    ):
        del repetition_base, key_history, search_time
        if stop_event is not None and getattr(stop_event, "is_set", lambda: False)():
            return None
        if not self._binary.is_file():
            self.last_info_string = f"Rust engine missing: {self._binary}"
            return None

        tl = max(0.05, float(time_limit_s or 1.0))
        movetime_ms = max(50, int(tl * 1000))
        fen = pos.to_fen()
        cmd = (
            "uci\n"
            f"setoption name Level value {self.level}\n"
            "isready\n"
            f"position fen {fen}\n"
            f"go movetime {movetime_ms}\n"
        )

        proc = subprocess.Popen(
            [str(self._binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_rust_env(binary=self._binary),
            cwd=str(self._binary.parent) if self._binary.parent.is_dir() else None,
            bufsize=1,
        )
        assert proc.stdin is not None
        # Keep stdin open while thinking: end of input makes the engine stop at once.
        proc.stdin.write(cmd)
        proc.stdin.flush()

        best: str | None = None
        done = threading.Event()

        def _reader() -> None:
            nonlocal best
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.rstrip("\n\r")
                if line.startswith("info string "):
                    self.last_info_string = line[len("info string ") :]
                elif line.startswith("bestmove "):
                    parts = line.split()
                    if len(parts) >= 2:
                        best = parts[1].strip()
                    break
            done.set()

        threading.Thread(target=_reader, daemon=True).start()
        deadline = tl + 8.0
        try:
            while not done.is_set():
                if stop_event is not None and getattr(stop_event, "is_set", lambda: False)():
                    proc.kill()
                    return None
                if not done.wait(timeout=0.05):
                    deadline -= 0.05
                    if deadline <= 0:
                        proc.kill()
                        raise RuntimeError("rust uci timed out")
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()

        if not best or best in ("0000", "(none)"):
            return None
        return _find_move_by_uci(pos, best)


def get_rust_agent(level: int) -> RustMinimaxAgent:
    if not rust_available():
        raise FileNotFoundError(
            f"Rust engine not found at {rust_binary_path()}. "
            "Build with: bash engine/rust/build.sh"
        )
    return RustMinimaxAgent(level)
