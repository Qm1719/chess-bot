"""Which GUI/Lichess levels are available when Stockfish NNUE assets are missing."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Levels whose SkillConfig does not set disable_nnue (assignment handicaps 3–4, 7–10).
LEVELS_REQUIRING_NNUE: frozenset[int] = frozenset({3, 4, 7, 8, 9, 10})

# Playable without the NNUE bridge (L1 random; L2/L5/L6 are explicit non-NNUE presets).
LEVELS_WITHOUT_NNUE: frozenset[int] = frozenset({1, 2, 5, 6})

LEVEL_RESTRICTED_NOTE = (
    "Levels 3, 4, 7, 8, 9, 10 require Stockfish NNUE "
    "(run: python install.py or python main.py install)."
)


def nnue_available() -> bool:
    """True when SF NNUE is enabled and bridge + net files are present."""
    v = os.environ.get("SF_NNUE", "").strip().lower()
    if v in ("0", "false", "no", "off"):
        return False
    try:
        root = Path(__file__).resolve().parents[1]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from install import asset_status  # type: ignore

        return bool(asset_status().nnue_ok)
    except Exception:
        return False


def allowed_levels(*, nnue_ok: bool | None = None) -> frozenset[int]:
    ok = nnue_available() if nnue_ok is None else bool(nnue_ok)
    if ok:
        return frozenset(range(1, 11))
    return LEVELS_WITHOUT_NNUE


def is_level_allowed(level: int, *, nnue_ok: bool | None = None) -> bool:
    lv = max(1, min(10, int(level)))
    return lv in allowed_levels(nnue_ok=nnue_ok)


def clamp_level(level: int, *, nnue_ok: bool | None = None) -> int:
    """Nearest allowed level (prefers lowering when NNUE levels are locked)."""
    lv = max(1, min(10, int(level)))
    allow = sorted(allowed_levels(nnue_ok=nnue_ok))
    if lv in allow:
        return lv
    for a in reversed(allow):
        if a <= lv:
            return a
    return allow[0]


def step_level(level: int, delta: int, *, nnue_ok: bool | None = None) -> int:
    """Move level up/down skipping NNUE-only presets when unavailable."""
    allow = sorted(allowed_levels(nnue_ok=nnue_ok))
    lv = clamp_level(level, nnue_ok=nnue_ok)
    try:
        i = allow.index(lv)
    except ValueError:
        i = 0
    j = max(0, min(len(allow) - 1, i + int(delta)))
    return allow[j]


def max_allowed_level(*, nnue_ok: bool | None = None) -> int:
    return max(allowed_levels(nnue_ok=nnue_ok))


def restricted_levels_text() -> str:
    if nnue_available():
        return ""
    return "Levels 3,4,7–10 locked (NNUE not installed)"
