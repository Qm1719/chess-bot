"""Decides what the matchmaking slot should do next. No I/O, so it is easy to test."""

from __future__ import annotations

PLAY, TRAIN, FINAL_TRAIN, REST = "play", "train", "final-train", "rest"


def next_step(*, done: int, cycles: int, per_cycle: int, cycles_per_day: int, capped: bool, untrained: int) -> str:
    """
    done      matchmaking games finished today
    cycles    training rounds finished today
    capped    Lichess's daily bot-game allowance is used up
    untrained drawn/lost games waiting for training
    """
    if cycles >= cycles_per_day:
        return REST
    if done >= (cycles + 1) * per_cycle:
        return TRAIN
    if capped:
        # No more games today, but do not leave today's lessons unused.
        return FINAL_TRAIN if untrained else REST
    return PLAY
