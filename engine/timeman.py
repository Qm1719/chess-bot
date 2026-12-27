"""Stockfish-style time management (ported from engine/stockfish/src/timeman.cpp)."""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class SearchTime:
    """Per-move search budget in milliseconds."""

    optimum_ms: float
    maximum_ms: float
    move_overhead_ms: int = 120
    ponder: bool = False

    @property
    def optimum_s(self) -> float:
        return self.optimum_ms / 1000.0

    @property
    def maximum_s(self) -> float:
        return self.maximum_ms / 1000.0

    @classmethod
    def from_seconds(cls, secs: float, *, move_overhead_ms: int = 120) -> SearchTime:
        ms = max(1.0, secs * 1000.0)
        return cls(optimum_ms=ms, maximum_ms=ms, move_overhead_ms=move_overhead_ms)


def init(
    *,
    time_ms: int,
    inc_ms: int = 0,
    movestogo: int | None = None,
    ply: int = 0,
    move_overhead_ms: int = 120,
    ponder: bool = False,
    original_time_adjust: float | None = None,
) -> SearchTime | None:
    """Compute optimum / maximum think time for one move (SF timeman::init)."""
    if time_ms <= 0:
        return None

    scaled_time = time_ms
    if movestogo is None or movestogo <= 0:
        centi_mtg = 5051
    else:
        centi_mtg = min(movestogo * 100, 5000)
    if scaled_time < 1000:
        centi_mtg = int(scaled_time * 5.051)

    time_left = max(
        1,
        time_ms
        + (inc_ms * (centi_mtg - 100) - move_overhead_ms * (200 + centi_mtg)) // 100,
    )

    if movestogo is None or movestogo <= 0:
        ota = original_time_adjust
        if ota is None or ota < 0:
            ota = 0.3128 * math.log10(time_left) - 0.4354
        log_time_in_sec = math.log10(scaled_time / 1000.0)
        opt_constant = min(0.0032116 + 0.000321123 * log_time_in_sec, 0.00508017)
        max_constant = max(3.3977 + 3.03950 * log_time_in_sec, 2.94761)
        opt_scale = min(
            0.0121431 + (ply + 2.94693) ** 0.461073 * opt_constant,
            0.213035 * time_ms / time_left,
        ) * ota
        max_scale = min(6.67704, max_constant + ply / 11.9847)
    else:
        opt_scale = min(
            (0.88 + ply / 116.4) / (centi_mtg / 100.0),
            0.88 * time_ms / time_left,
        )
        max_scale = 1.3 + 0.11 * (centi_mtg / 100.0)

    optimum_ms = float(opt_scale * time_left)
    maximum_ms = float(min(0.825179 * time_ms - move_overhead_ms, max_scale * optimum_ms)) - 10.0
    if ponder:
        optimum_ms += optimum_ms / 4.0

    return SearchTime(
        optimum_ms=max(1.0, optimum_ms),
        maximum_ms=max(1.0, maximum_ms),
        move_overhead_ms=move_overhead_ms,
        ponder=ponder,
    )


def should_stop_iteration(
    *,
    elapsed_ms: float,
    search_time: SearchTime,
    completed_depth: int,
    best_value: int,
    iter_value_at_idx: int,
    best_previous_average_score: float,
    last_best_move_depth: int,
    best_move_changes: int,
    previous_time_reduction: float,
    n_root_moves: int,
    nodes_this_depth: int = 0,
    total_nodes: int = 0,
    static_root_gap_cp: int = 0,
) -> tuple[bool, float]:
    """
    SF search.cpp per-depth stop. Returns (stop, time_reduction for next iter).
  """
    falling_eval = (
        11.85
        + 2.24 * (best_previous_average_score - best_value)
        + 0.93 * (iter_value_at_idx - best_value)
    ) / 100.0
    falling_eval = max(0.57, min(1.70, falling_eval))

    k = 0.51
    center = last_best_move_depth + 12.15
    time_reduction = 0.66 + 0.85 / (0.98 + math.exp(-k * (completed_depth - center)))
    reduction = (1.43 + previous_time_reduction) / (2.28 * time_reduction)
    best_move_instability = 1.02 + 2.14 * float(best_move_changes)

    nodes_effort = (nodes_this_depth * 100_000) // max(1, total_nodes)
    high_best_move_effort = 0.76 if nodes_effort >= 93_340 else 1.0

    eval_stable = abs(best_value - iter_value_at_idx) <= 12
    best_stable_depths = max(0, completed_depth - last_best_move_depth)
    easy_factor = 1.0
    if best_move_changes == 0 and best_stable_depths >= 2 and eval_stable and completed_depth >= 4:
        easy_factor = 0.55
    if best_move_changes == 0 and best_stable_depths >= 3 and eval_stable and completed_depth >= 5:
        easy_factor = min(easy_factor, 0.42)
    if static_root_gap_cp >= 40 and best_move_changes == 0 and best_stable_depths >= 1 and completed_depth >= 4:
        easy_factor = min(easy_factor, 0.48)
    if high_best_move_effort < 1.0 and easy_factor < 1.0:
        easy_factor *= 0.88

    total_time = (
        search_time.optimum_ms
        * falling_eval
        * reduction
        * best_move_instability
        * high_best_move_effort
        * easy_factor
    )
    if n_root_moves == 1:
        total_time = min(502.0, total_time)

    cap = min(total_time, search_time.maximum_ms)
    return elapsed_ms > cap, time_reduction
