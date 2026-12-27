"""The bot's main loop. Runs under the supervisor (see service.py)."""

from __future__ import annotations

import json
import logging
import os
import queue
import random
import threading
import time
from typing import Any

import chess

from . import plan
from .api import ApiError, AuthError, Lichess, RateLimited
from .config import Config, ConfigError
from .game import GameThread, outcome, record_end
from .notify import notify
from .state import INCOMING, OUTGOING, State, seconds_to_next_day, utc_day
from .train import Summary, train

log = logging.getLogger("bot")

HOUR = 3600.0
# How long to leave a bot alone after it declines.
DECLINE_PAUSE = {"later": HOUR, "generic": 6 * HOUR, "nobot": 30 * 24 * HOUR}


class Worker:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self.state = State(cfg.data_dir / "bot.db")
        self.api = Lichess(cfg.token, cfg.url)
        self.me = ""
        self.events: queue.Queue[dict[str, Any]] = queue.Queue()
        self.games: dict[str, GameThread] = {}
        self.accepted: dict[str, float] = {}  # incoming, accepted, waiting for the game to start
        self.pending: tuple[str, str, float] | None = None  # our open challenge: id, opponent, time
        self.next_challenge = 0.0
        self.next_sync = 0.0
        self.challenge_trouble = 0
        self.stopping = threading.Event()  # interrupts training
        self.training: threading.Thread | None = None
        self.trained: Summary | None = None
        self.parent = os.getppid()
        self.note = "starting"

    # --- start and stop ----------------------------------------------------
    def stop_request(self) -> str:
        """'' / 'graceful' / 'now', written by `bot stop`."""
        if os.getppid() != self.parent:
            return "now"  # the supervisor is gone; a new one will start a new worker
        try:
            return (self.cfg.data_dir / "stop").read_text().strip() or "graceful"
        except OSError:
            return ""

    def _login(self) -> bool:
        delay, rejected = 2.0, 0
        while not self.stop_request():
            try:
                a = self.api.account()
            except AuthError as e:
                rejected += 1
                if rejected >= 3:
                    raise ConfigError("Lichess rejected the token. Create a new one and put it in .env") from e
            except ApiError as e:
                log.warning("cannot reach Lichess: %s", e)
            else:
                if a.get("title") != "BOT":
                    raise ConfigError(f"{a.get('username')} is not a BOT account; see bot/README.md for the upgrade step")
                self.me = str(a["id"])
                log.info("logged in as %s", a["username"])
                return True
            self.note = "waiting for Lichess"
            self._heartbeat()
            time.sleep(delay)
            delay = min(delay * 2, 60)
        return False

    def run(self) -> int:
        if not self._login():
            return 0
        threading.Thread(target=self._listen, name="events", daemon=True).start()
        while True:
            stop = self.stop_request()
            if stop:
                self.stopping.set()
                self._cancel_pending()
                if stop == "now" or not (self.games or self.accepted):
                    break
            try:
                self._tick(bool(stop))
            except ApiError as e:
                log.warning("%s", e)
            except Exception:
                log.exception("error in the main loop; continuing")
            self._heartbeat()
            self._wait_for_event(1.0)
        for g in self.games.values():
            g.quit.set()
        if self.training is not None:
            self.training.join(30)
        self.note = "stopped"
        self._heartbeat()
        log.info("stopped")
        return 0

    def _heartbeat(self) -> None:
        day = utc_day()
        s = {
            "time": time.time(),
            "note": self.note,
            "account": self.me,
            "day": day,
            "games": [
                {"id": g.id, "origin": g.origin, "opponent": g.opponent, "ply": g.ply} for g in list(self.games.values())
            ],
            "done": self.state.goal_games(day),
            "goal": self.cfg.daily_goal,
            "cycles": self.state.cycles(day),
            "cycles_goal": self.cfg.cycles_per_day,
            "bot_games": self.state.bot_games(day),
            "bot_games_max": self.cfg.max_bot_games_per_day,
            "results": self.state.results(day),
            "untrained": len(self.state.untrained()),
        }
        tmp = self.cfg.data_dir / "status.tmp"
        tmp.write_text(json.dumps(s))
        tmp.replace(self.cfg.data_dir / "status.json")

    # --- Lichess events ----------------------------------------------------
    def _listen(self) -> None:
        delay = 1.0
        while True:
            opened = time.monotonic()
            try:
                for e in self.api.events():
                    delay = 1.0
                    if e is not None:
                        self.events.put(e)
                log.warning("event stream closed; reconnecting")
            except RateLimited as e:
                delay = max(delay, e.seconds)
            except Exception as e:
                log.warning("event stream: %s; reconnecting", e)
            if time.monotonic() - opened < 5:
                delay = min(delay * 2, 60)
            # Something may have been missed while disconnected.
            self.next_sync = 0.0
            time.sleep(delay)

    def _wait_for_event(self, timeout: float) -> None:
        try:
            e = self.events.get(timeout=timeout)
        except queue.Empty:
            return
        while True:
            try:
                self._handle(e)
            except ApiError as x:
                log.warning("event %s: %s", e.get("type"), x)
            except Exception:
                log.exception("could not handle event %s", e.get("type"))
            try:
                e = self.events.get_nowait()
            except queue.Empty:
                return

    def _handle(self, e: dict[str, Any]) -> None:
        kind = e.get("type")
        if kind == "gameStart":
            self._open(str(e["game"].get("gameId") or e["game"]["id"]))
            return
        c = e.get("challenge") or {}
        cid = str(c.get("id") or "")
        ours = str((c.get("challenger") or {}).get("id", "")).lower() == self.me.lower()
        if kind == "challenge":
            if ours:
                # Also covers a challenge whose HTTP reply was lost.
                other = c.get("destUser") or {}
                self.state.add_challenge(cid, OUTGOING, str(other.get("name", "")), other.get("title") == "BOT")
            else:
                self._consider(c)
        elif kind in ("challengeDeclined", "challengeCanceled"):
            self.accepted.pop(cid, None)
            self.state.drop_challenge(cid)
            if self.pending and self.pending[0] == cid:
                name = self.pending[1]
                self.pending = None
                if kind == "challengeDeclined":
                    reason = str(c.get("declineReasonKey") or "generic").lower()
                    self.state.avoid(name, DECLINE_PAUSE.get(reason, 24 * HOUR), f"declined: {reason}")
                    log.info("%s declined (%s)", name, reason)

    # --- incoming challenges -----------------------------------------------
    def refusal(self, c: dict[str, Any]) -> str:
        """'' to accept, otherwise the Lichess decline reason."""
        cfg = self.cfg
        who = c.get("challenger") or {}
        bot = who.get("title") == "BOT"
        clock = c.get("timeControl") or {}
        if not cfg.accept or (bot and not cfg.accept_bots):
            return "nobot" if bot else "generic"
        if not bot and not cfg.accept_humans:
            return "onlybot"
        if (c.get("variant") or {}).get("key") != "standard":
            return "standard"
        if clock.get("type") != "clock":
            return "timeControl"
        base, inc = int(clock.get("limit") or 0), int(clock.get("increment") or 0)
        if base < cfg.accept_base[0] or inc < cfg.accept_inc[0]:
            return "tooFast"
        if base > cfg.accept_base[1] or inc > cfg.accept_inc[1]:
            return "tooSlow"
        mode = "rated" if c.get("rated") else "casual"
        if mode not in cfg.accept_modes:
            return "casual" if mode == "rated" else "rated"
        if not cfg.accept_min_rating <= int(who.get("rating") or 0) <= cfg.accept_max_rating:
            return "generic"
        if self.stop_request() or (bot and self._capped()) or (self._resting() and not cfg.accept_after_goal):
            return "later"
        if self.accepted or any(g.origin == INCOMING for g in self.games.values()):
            return "later"  # the slot is taken
        return ""

    def _consider(self, c: dict[str, Any]) -> None:
        cid, who = str(c["id"]), c.get("challenger") or {}
        if cid in self.accepted:
            return
        label = f"{who.get('name', '?')} ({who.get('rating', '?')})"
        reason = self.refusal(c)
        if reason:
            log.info("declining %s: %s", label, reason)
            self.api.decline(cid, reason)
            return
        log.info("accepting %s", label)
        self.state.add_challenge(cid, INCOMING, str(who.get("name", "")), who.get("title") == "BOT")
        self.accepted[cid] = time.monotonic()
        try:
            self.api.accept(cid)
        except ApiError as e:
            if e.status:  # a clear "no"; after a lost connection the game may still start
                self.accepted.pop(cid, None)
                self.state.drop_challenge(cid)
            raise

    # --- games -------------------------------------------------------------
    def _open(self, game_id: str) -> None:
        self.accepted.pop(game_id, None)
        if self.pending and self.pending[0] == game_id:
            self.pending = None
            self.challenge_trouble = 0
        old = self.games.get(game_id)
        if old is not None and old.is_alive():
            return
        row = self.state.game(game_id)
        if row is not None and row["status"] in ("finished", "aborted"):
            return
        origin = self.state.start_game(game_id)
        g = GameThread(self.cfg, self.api, self.state, self.me, game_id, origin)
        self.games[game_id] = g
        g.start()

    def _sync(self) -> None:
        """Compare our records with Lichess: reopen lost games, close finished ones."""
        live = {str(g["gameId"]) for g in self.api.playing()}
        for game_id in live:
            self._open(game_id)
        for row in self.state.open_games():
            g = self.games.get(row["id"])
            if row["id"] in live or (g is not None and g.is_alive()):
                continue
            self._close_from_export(row["id"])

    def _close_from_export(self, game_id: str) -> None:
        try:
            e = self.api.export(game_id)
        except RateLimited:
            raise
        except ApiError as x:
            if x.status == 404:
                record_end(self.cfg, self.state, self.me, game_id, "", "missing", "")
            return
        status = str(e.get("status"))
        if status in ("created", "started"):
            return
        players = e.get("players") or {}
        white = ((players.get("white") or {}).get("user") or {}).get("id", "")
        color = "white" if str(white).lower() == self.me.lower() else "black"
        other = players.get("black" if color == "white" else "white") or {}
        user = other.get("user") or {}
        self.state.describe(game_id, str(user.get("name") or "anonymous"), user.get("title") == "BOT", color)
        board = chess.Board()
        for san in str(e.get("moves") or "").split():
            board.push_san(san)
        moves = " ".join(m.uci() for m in board.move_stack)
        record_end(self.cfg, self.state, self.me, game_id, outcome(status, e.get("winner"), color), status, moves)

    # --- the daily plan ----------------------------------------------------
    def _capped(self) -> bool:
        return (
            self.state.bot_games(utc_day()) >= self.cfg.max_bot_games_per_day
            or float(self.state.get("capped_until", "0")) > time.time()
        )

    def _step(self) -> str:
        day = utc_day()
        return plan.next_step(
            done=self.state.goal_games(day),
            cycles=self.state.cycles(day),
            per_cycle=self.cfg.games_per_cycle,
            cycles_per_day=self.cfg.cycles_per_day,
            capped=self._capped(),
            untrained=len(self.state.untrained()),
        )

    def _resting(self) -> bool:
        return self._step() == plan.REST

    def _tick(self, stopping: bool) -> None:
        for game_id, g in list(self.games.items()):
            if g.is_alive():
                g.abort_if_idle(60)
            else:
                del self.games[game_id]
                self.next_sync = 0.0
        for cid, t in list(self.accepted.items()):
            if time.monotonic() - t > 30:
                del self.accepted[cid]
                self.next_sync = 0.0
        if time.monotonic() >= self.next_sync:
            # Set first, so a failing request is not repeated every second.
            self.next_sync = time.monotonic() + (15 if self.state.open_games() and not self.games else 60)
            self._sync()
        if stopping:
            self.note = "finishing current games, then stopping"
            return
        self._finish_training()
        if self.training is not None:
            self.note = "self-training"
            return
        if not self.cfg.matchmaking:
            self.note = "waiting for challenges"
            return
        if self.pending or any(g.origin == OUTGOING for g in self.games.values()):
            self.note = "waiting for an answer" if self.pending else "playing"
            self._expire_pending()
            return
        step = self._step()
        if step in (plan.TRAIN, plan.FINAL_TRAIN):
            self._start_training(step == plan.TRAIN)
        elif step == plan.REST:
            self.note = f"done for today; next day starts in {seconds_to_next_day() / HOUR:.1f} h"
            self._report_day()
        else:
            self._find_opponent()

    # --- training ----------------------------------------------------------
    def _start_training(self, whole_cycle: bool) -> None:
        self.note = "self-training"
        self.train_day, self.whole_cycle = utc_day(), whole_cycle
        self.trained = None

        def job() -> None:
            try:
                self.trained = train(self.cfg, self.state, self.stopping)
            except Exception:
                log.exception("training crashed")
                self.trained = Summary(failed=1)
                for row in self.state.untrained():
                    self.state.training_failed(row["id"])

        self.training = threading.Thread(target=job, name="training", daemon=True)
        self.training.start()

    def _finish_training(self) -> None:
        if self.training is None or self.training.is_alive():
            return
        self.training = None
        s = self.trained or Summary(interrupted=True)
        if s.interrupted:
            return
        n = self.state.cycles(self.train_day)
        if self.whole_cycle:
            # Books the round on the day it belongs to, even if midnight just passed.
            n = self.state.finish_cycle(self.train_day)
        r = self.state.results(self.train_day)
        notify(
            self.cfg,
            f"Self-training {n}/{self.cfg.cycles_per_day} done: {s.games} games, {s.moves} better moves"
            + (f", {s.failed} failed" if s.failed else "")
            + f"\nToday: {r.get('win', 0)} won, {r.get('draw', 0)} drawn, {r.get('loss', 0)} lost",
        )

    def _report_day(self) -> None:
        day = utc_day()
        if self.state.get("reported") != day:
            self.state.put("reported", day)
            done = self.state.goal_games(day)
            why = "goal reached" if done >= self.cfg.daily_goal else "Lichess daily limit reached"
            notify(self.cfg, f"Matchmaking finished for today ({why}): {done}/{self.cfg.daily_goal} games")

    # --- matchmaking -------------------------------------------------------
    def _cancel_pending(self) -> None:
        if self.pending is None:
            return
        cid = self.pending[0]
        self.pending = None
        try:
            self.api.cancel(cid)
        except ApiError as e:
            # Usually "already accepted": the game then arrives as an event.
            log.debug("cancel %s: %s", cid, e)
            self.next_sync = 0.0

    def _expire_pending(self) -> None:
        if self.pending and time.monotonic() - self.pending[2] > self.cfg.match_wait:
            log.info("%s did not answer", self.pending[1])
            self.state.avoid(self.pending[1], HOUR, "no answer")
            self._cancel_pending()

    def pick_opponent(self, bots: list[dict[str, Any]], speed: str) -> dict[str, Any] | None:
        avoid = self.state.avoided()
        fits = []
        for b in bots:
            perf = (b.get("perfs") or {}).get(speed) or {}
            name = str(b.get("id") or b.get("username", "")).lower()
            if name == self.me.lower() or name in avoid or b.get("disabled") or b.get("tosViolation"):
                continue
            if self.cfg.match_min_rating <= int(perf.get("rating") or 0) <= self.cfg.match_max_rating:
                fits.append(b)
        if not fits:
            return None
        played = self.state.games_against(utc_day())
        fewest = min(played.get(str(b["username"]).lower(), 0) for b in fits)
        return random.choice([b for b in fits if played.get(str(b["username"]).lower(), 0) == fewest])

    def _find_opponent(self) -> None:
        now = time.monotonic()
        if now < self.next_challenge:
            return
        self.note = "looking for an opponent"
        self.next_challenge = now + self.cfg.match_delay
        base, inc = random.choice(self.cfg.match_clocks)
        total = base + 40 * inc
        speed = "bullet" if total < 180 else "blitz" if total < 480 else "rapid" if total < 1500 else "classical"
        bot = self.pick_opponent(self.api.online_bots(), speed)
        if bot is None:
            log.info("no free bot rated %d-%d online", self.cfg.match_min_rating, self.cfg.match_max_rating)
            self.next_challenge = now + max(60, self.cfg.match_delay)
            return
        name = str(bot["username"])
        try:
            cid = self.api.challenge(name, base, inc, self.cfg.match_rated)
        except RateLimited as e:
            if e.daily:
                log.info("Lichess daily bot-game limit reached for %.1f h", e.seconds / HOUR)
                self.state.put("capped_until", time.time() + e.seconds)
            else:
                self.challenge_trouble += 1
                pause = max(e.seconds, min(60 * 2**self.challenge_trouble, 1800))
                log.warning("Lichess asks us to slow down; next challenge in %.0f s", pause)
                self.next_challenge = now + pause
            return
        except ApiError as e:
            if e.status:
                pause = getattr(e, "seconds", 0) if getattr(e, "opponent_daily", False) else 0
                self.state.avoid(name, pause or 24 * HOUR, str(e))
            else:
                # The reply was lost, so the challenge may exist: let it expire first.
                self.next_challenge = now + self.cfg.match_wait + 5
            log.info("could not challenge %s: %s", name, e)
            return
        if cid:
            log.info("challenged %s (%s) %d+%d", name, bot["perfs"][speed]["rating"], base, inc)
            self.state.add_challenge(cid, OUTGOING, name, True)
            self.pending = (cid, name, time.monotonic())
            # The event stream can be faster than the reply to our request.
            if cid in self.games or self.state.game(cid)["status"] != "challenge":
                self.pending = None
