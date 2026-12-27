"""Bot settings. Everything comes from environment variables or an env file.

Order (first one that sets a value wins): process environment, `.env`, `selftrain.env`.
Set BOT_ENV_FILE to read only that file instead.
"""

from __future__ import annotations

import os
import platform
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ConfigError(Exception):
    """A setting is missing or wrong; restarting will not help."""


def _read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip().removeprefix("export ").strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        elif " #" in v:
            v = v.split(" #", 1)[0].rstrip()
        elif v.startswith("#"):
            v = ""
        if v:
            out[k] = v
    return out


def load_env() -> dict[str, str]:
    only = os.environ.get("BOT_ENV_FILE", "").strip()
    files = [Path(only)] if only else [ROOT / "selftrain.env", ROOT / ".env"]
    merged: dict[str, str] = {}
    for f in files:
        merged.update(_read_env_file(f))
    merged.update({k: v for k, v in os.environ.items() if v.strip()})
    return merged


@dataclass(frozen=True, repr=False)  # no repr: it holds secrets
class Config:
    token: str
    url: str
    # daily plan
    games_per_cycle: int
    cycles_per_day: int
    max_bot_games_per_day: int
    # incoming challenges
    accept: bool
    accept_after_goal: bool
    accept_bots: bool
    accept_humans: bool
    accept_min_rating: int
    accept_max_rating: int
    accept_modes: tuple[str, ...]
    accept_base: tuple[int, int]
    accept_inc: tuple[int, int]
    # matchmaking
    matchmaking: bool
    match_min_rating: int
    match_max_rating: int
    match_clocks: tuple[tuple[int, int], ...]
    match_rated: bool
    match_delay: float
    match_wait: float
    # engine
    engine: Path
    level: int
    overhead_ms: int
    # training
    stockfish: Path
    train_depth1: int
    train_depth2: int
    train_mistake_cp: int
    train_workers: int
    experience_db: Path
    # misc
    data_dir: Path
    greeting: str
    goodbye: str
    discord: str
    telegram: tuple[str, str]

    @property
    def daily_goal(self) -> int:
        return self.games_per_cycle * self.cycles_per_day


def _default_stockfish() -> Path:
    d = ROOT / "engine" / "stockfish"
    if platform.system() == "Windows":
        return next(iter(sorted(d.glob("*.exe"))), d / "stockfish.exe")
    native = d / "stockfish-native"
    return native if native.is_file() else next(iter(sorted(d.glob("stockfish-*[!e]"))), native)


def load_config(env: dict[str, str] | None = None) -> Config:
    e = load_env() if env is None else env
    problems: list[str] = []

    def text(name: str, default: str = "", *aliases: str) -> str:
        for n in (name, *aliases):
            if e.get(n, "").strip():
                return e[n].strip()
        return default

    def num(name: str, default: float, lo: float, hi: float, *aliases: str) -> float:
        v = text(name, str(default), *aliases)
        try:
            x = float(v)
        except ValueError:
            problems.append(f"{name}={v!r} is not a number")
            return default
        if not lo <= x <= hi:
            problems.append(f"{name}={v} must be between {lo:g} and {hi:g}")
        return x

    def integer(name: str, default: int, lo: int, hi: int, *aliases: str) -> int:
        return int(num(name, default, lo, hi, *aliases))

    def flag(name: str, default: bool) -> bool:
        v = text(name, "1" if default else "0").lower()
        if v in {"1", "true", "yes", "on"}:
            return True
        if v in {"0", "false", "no", "off"}:
            return False
        problems.append(f"{name}={v!r} must be 1 or 0")
        return default

    clocks: list[tuple[int, int]] = []
    for part in text("MATCH_TIME_CONTROLS", "180+2").split(","):
        try:
            base, inc = part.strip().split("+")
            clocks.append((int(base), int(inc)))
        except ValueError:
            problems.append(f"MATCH_TIME_CONTROLS: {part.strip()!r} should look like 180+2 (seconds)")
    modes = tuple(m.strip() for m in text("ACCEPT_MODES", "rated,casual").lower().split(",") if m.strip())
    if not modes or set(modes) - {"rated", "casual"}:
        problems.append("ACCEPT_MODES must be rated, casual, or rated,casual")

    token = text("LICHESS_TOKEN", "", "LICHESS_BOT_TOKEN", "LICHESS_API_TOKEN")
    if not token:
        problems.append("LICHESS_TOKEN is empty: put your Lichess token in .env")

    cpus = os.cpu_count() or 2
    exe = "chess-bot-rust.exe" if platform.system() == "Windows" else "chess-bot-rust"
    cfg = Config(
        token=token,
        url=text("LICHESS_URL", "https://lichess.org", "LICHESS_BASE").rstrip("/"),
        games_per_cycle=integer("GAMES_PER_CYCLE", 25, 1, 100),
        cycles_per_day=integer("CYCLES_PER_DAY", 3, 1, 100),
        max_bot_games_per_day=integer("MAX_BOT_GAMES_PER_DAY", 100, 1, 100),
        accept=flag("ACCEPT_CHALLENGES", True),
        accept_after_goal=flag("ACCEPT_AFTER_DAILY_GOAL", True),
        accept_bots=flag("ACCEPT_BOTS", True),
        accept_humans=flag("ACCEPT_HUMANS", True),
        accept_min_rating=integer("ACCEPT_MIN_RATING", 0, 0, 5000),
        accept_max_rating=integer("ACCEPT_MAX_RATING", 5000, 0, 5000),
        accept_modes=modes,
        accept_base=(integer("ACCEPT_MIN_BASE", 180, 0, 10800), integer("ACCEPT_MAX_BASE", 300, 0, 10800)),
        accept_inc=(integer("ACCEPT_MIN_INC", 0, 0, 180), integer("ACCEPT_MAX_INC", 3, 0, 180)),
        matchmaking=flag("MATCHMAKING", True),
        match_min_rating=integer("MATCH_MIN_RATING", 1600, 0, 5000),
        match_max_rating=integer("MATCH_MAX_RATING", 2050, 0, 5000),
        match_clocks=tuple(clocks),
        match_rated=flag("MATCH_RATED", True),
        match_delay=num("MATCH_CHALLENGE_DELAY", 30, 0, 3600),
        match_wait=num("MATCH_CHALLENGE_WAIT", 25, 1, 300),
        engine=Path(text("ENGINE_PATH", str(ROOT / "engine" / "rust" / "bin" / exe))),
        level=integer("ENGINE_LEVEL", 10, 1, 10),
        overhead_ms=integer("MOVE_OVERHEAD_MS", 400, 0, 5000),
        stockfish=Path(text("STOCKFISH_PATH", str(_default_stockfish()), "SELFTRAIN_STOCKFISH_PATH")),
        train_depth1=integer("TRAIN_DEPTH_SCAN", 12, 1, 40, "SELFTRAIN_SF_PASS1_DEPTH"),
        train_depth2=integer("TRAIN_DEPTH_CHECK", 18, 1, 40, "SELFTRAIN_SF_PASS2_DEPTH"),
        train_mistake_cp=integer("TRAIN_MISTAKE_CP", 80, 10, 1000, "SELFTRAIN_SF_MISTAKE_CP"),
        train_workers=integer("TRAIN_WORKERS", max(1, min(4, cpus // 4)), 1, 64),
        experience_db=Path(text("EXPERIENCE_BOOK_DB", str(ROOT / "data" / "experience_book.sqlite3"))),
        data_dir=Path(text("BOT_DATA_DIR", str(ROOT / "data" / "bot"))),
        greeting=text("GREETING", "Hi! I'm a bot. Good luck!"),
        goodbye=text("GOODBYE", "Good game!"),
        discord=text("DISCORD_WEBHOOK_URL"),
        telegram=(text("TELEGRAM_BOT_TOKEN"), text("TELEGRAM_CHAT_ID")),
    )
    if cfg.accept_min_rating > cfg.accept_max_rating:
        problems.append("ACCEPT_MIN_RATING is higher than ACCEPT_MAX_RATING")
    if cfg.match_min_rating > cfg.match_max_rating:
        problems.append("MATCH_MIN_RATING is higher than MATCH_MAX_RATING")
    if not cfg.engine.is_file():
        problems.append(f"engine not found: {cfg.engine} (run: bash engine/rust/build.sh)")
    if problems:
        raise ConfigError("\n".join(problems))
    return cfg
