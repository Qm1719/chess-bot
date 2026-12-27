"""Background service: start / stop / status, and the supervisor that keeps the worker alive."""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from .config import ROOT, Config, ConfigError, load_config

if os.name == "nt":
    import msvcrt

    def _lock(f) -> bool:
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

else:
    import fcntl

    def _lock(f) -> bool:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False


EXIT_CONFIG = 3  # restarting cannot fix it
CHECK_EVERY = 5.0
STUCK_CHECKS = 48  # about four minutes without a sign of life


class Service:
    def __init__(self, data_dir: Path) -> None:
        self.dir = data_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.stop_file = self.dir / "stop"
        self.status_file = self.dir / "status.json"
        self.pid_file = self.dir / "supervisor.pid"
        self.log_file = self.dir / "bot.log"
        self.out_file = self.dir / "supervisor.log"

    def hold(self, name: str):
        """An OS lock: it disappears with the process, so it can never be stale."""
        f = open(self.dir / name, "a+")  # noqa: SIM115 - kept open on purpose
        if _lock(f):
            return f
        f.close()
        return None

    def running(self) -> bool:
        f = self.hold("supervisor.lock")
        if f is None:
            return True
        f.close()
        return False

    def status(self) -> dict:
        try:
            return json.loads(self.status_file.read_text())
        except (OSError, ValueError):
            return {}


# --- processes -------------------------------------------------------------
def run_worker(cfg: Config, sv: Service) -> int:
    lock = sv.hold("worker.lock")
    if lock is None:
        print("another worker is still shutting down", flush=True)
        return 1
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    h = logging.handlers.RotatingFileHandler(sv.log_file, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    h.setFormatter(fmt)
    root.addHandler(h)
    if sys.stdout.isatty():
        c = logging.StreamHandler(sys.stdout)
        c.setFormatter(fmt)
        root.addHandler(c)
    logging.getLogger("urllib3").setLevel(logging.ERROR)

    from .worker import Worker

    try:
        return Worker(cfg).run()
    except ConfigError as e:
        logging.getLogger("bot").error("cannot run: %s", e)
        print(f"cannot run: {e}", flush=True)
        return EXIT_CONFIG


def supervise(cfg: Config, sv: Service) -> int:
    from .notify import notify

    lock = sv.hold("supervisor.lock")
    if lock is None:
        print("The bot is already running.")
        return 1
    sv.pid_file.write_text(str(os.getpid()))

    def on_signal(_sig, _frame) -> None:
        sv.stop_file.write_text("now")

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    pause = 5.0
    while True:
        began = time.monotonic()
        worker = subprocess.Popen([sys.executable, "-m", "bot", "worker"], cwd=ROOT, stdin=subprocess.DEVNULL)
        seen, quiet, stop_checks = None, 0, 0
        while worker.poll() is None:
            try:
                worker.wait(CHECK_EVERY)
                break
            except subprocess.TimeoutExpired:
                pass
            # Count checks rather than clock time, so a sleeping laptop is not "stuck".
            beat = sv.status().get("time")
            quiet = 0 if beat != seen else quiet + 1
            seen = beat
            if sv.stop_file.exists() and sv.stop_file.read_text().strip() == "now":
                stop_checks += 1
            if quiet >= STUCK_CHECKS or stop_checks >= 9:
                print(f"{time.ctime()} worker does not respond; killing it", flush=True)
                worker.kill()
                worker.wait()
        code = worker.returncode
        if sv.stop_file.exists() or code == 0:
            break
        if code == EXIT_CONFIG:
            notify(cfg, "Bot stopped: the settings or the token need attention (see bot.log)", wait=True)
            return code
        if time.monotonic() - began > 600:
            pause = 5.0
        print(f"{time.ctime()} worker ended with code {code}; restarting in {pause:.0f} s", flush=True)
        end = time.monotonic() + pause
        while time.monotonic() < end and not sv.stop_file.exists():
            time.sleep(0.5)
        if sv.stop_file.exists():
            break
        pause = min(pause * 2, 300)
    sv.stop_file.unlink(missing_ok=True)
    return 0


def _keep_wsl_awake(pid: int) -> None:
    """Windows shuts WSL down when its last window closes. A hidden wsl.exe, tied to the
    supervisor's lifetime, keeps it running."""
    distro = os.environ.get("WSL_DISTRO_NAME", "")
    ps = shutil.which("powershell.exe") or "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
    if not distro or not Path(ps).exists():
        return
    script = f"Start-Process -WindowStyle Hidden wsl.exe -ArgumentList '-d','{distro}','--exec','tail','--pid={pid}','-f','/dev/null'"
    try:
        subprocess.run(
            [ps, "-NoProfile", "-Command", script],
            cwd="/mnt/c", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        print("Note: could not start the WSL keep-alive; leave one WSL window open while the bot runs.")


# --- commands --------------------------------------------------------------
def start(cfg: Config, sv: Service) -> int:
    if sv.running():
        print("The bot is already running. See: python3 main.py bot status")
        return 1
    if not cfg.stockfish.is_file():
        print(f"Warning: Stockfish not found ({cfg.stockfish}); self-training will not work.")
    sv.stop_file.unlink(missing_ok=True)
    sv.status_file.unlink(missing_ok=True)
    kw = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    with open(sv.out_file, "w") as out:
        p = subprocess.Popen(
            [sys.executable, "-m", "bot", "supervise"],
            cwd=ROOT, stdin=subprocess.DEVNULL, stdout=out, stderr=out, **kw,
        )  # fmt: skip
    for _ in range(60):
        time.sleep(0.25)
        if p.poll() is not None:
            print("The bot could not start:\n" + sv.out_file.read_text())
            return 1
        s = sv.status()
        if s.get("account") or s.get("note") == "waiting for Lichess":
            break
    if cfg.url == "https://lichess.org":
        _keep_wsl_awake(p.pid)
    print("The bot is running in the background. You can close this window.")
    return show_status(sv)


def stop(sv: Service, now: bool) -> int:
    if not sv.running():
        print("The bot is not running.")
        return 0
    sv.stop_file.write_text("now" if now else "graceful")
    games = sv.status().get("games", [])
    if games and not now:
        print(f"Stopping after {len(games)} current game(s) finish. No new games will start.")
        print("To leave right away (unfinished games may be lost on time): python3 main.py bot stop --now")
        return 0
    for _ in range(120):
        if not sv.running():
            print("The bot has stopped.")
            return 0
        time.sleep(0.5)
    print("The bot is still shutting down; check again with: python3 main.py bot status")
    return 1


def show_status(sv: Service) -> int:
    if not sv.running():
        print("Bot: not running")
    s = sv.status()
    if not s:
        return 0
    if sv.running():
        age = time.time() - s["time"]
        print(f"Bot: running as {s['account'] or '?'} - {s['note']}" + (f" (no update for {age:.0f} s)" if age > 60 else ""))
    r = s["results"]
    print(f"Day (UTC) {s['day']}: {s['done']}/{s['goal']} matchmaking games, self-training {s['cycles']}/{s['cycles_goal']}")
    print(f"  games against bots: {s['bot_games']}/{s['bot_games_max']}")
    print(f"  results: {r.get('win', 0)} won, {r.get('draw', 0)} drawn, {r.get('loss', 0)} lost; {s['untrained']} waiting for training")
    if sv.running():
        for g in s["games"]:
            print(f"  playing {g['opponent']} ({g['origin']}), move {g['ply'] // 2 + 1}: https://lichess.org/{g['id']}")
    return 0


def show_log(sv: Service, lines: int, follow: bool) -> int:
    if not sv.log_file.is_file():
        print("No log yet.")
        return 0
    pos = 0
    with open(sv.log_file, encoding="utf-8", errors="replace") as f:
        print("".join(f.readlines()[-lines:]), end="")
        pos = f.tell()
    try:
        while follow:
            time.sleep(1)
            if sv.log_file.stat().st_size < pos:
                pos = 0  # the log was rotated
            with open(sv.log_file, encoding="utf-8", errors="replace") as f:
                f.seek(pos)
                print(f.read(), end="", flush=True)
                pos = f.tell()
    except KeyboardInterrupt:
        pass
    return 0


def check(cfg: Config) -> int:
    """Test every part without playing."""
    import chess

    from .api import ApiError, Lichess
    from .engine import Engine
    from .train import _score

    ok = True

    def report(name: str, good: bool, text: str) -> None:
        nonlocal ok
        ok &= good
        print(f"[{'ok' if good else 'FAIL'}] {name}: {text}")

    try:
        a = Lichess(cfg.token, cfg.url).account()
        bot = a.get("title") == "BOT"
        perf = (a.get("perfs") or {}).get("blitz") or {}
        text = f"{a.get('username')}, blitz {perf.get('rating', '?')}"
        report("Lichess", bot, text if bot else text + " - not a BOT account, see bot/README.md")
    except ApiError as e:
        report("Lichess", False, str(e))
    engine = Engine(cfg, "")
    try:
        board = chess.Board("r1bq1rk1/pp2bppp/2n1pn2/2pp4/3P1B2/2PBPN2/PP1N1PPP/R2QK2R w KQ - 0 9")
        r = engine.play(board, 60_000, 60_000, 0, 0)
        report("Engine", r.note != "fallback" and r.score is not None, f"{board.san(r.move)}, {r.note}")
    finally:
        engine.close()
    try:
        import chess.engine

        with chess.engine.SimpleEngine.popen_uci(str(cfg.stockfish), timeout=20) as sf:
            _, mv = _score(sf, chess.Board(), 10, True)
            report("Stockfish", mv is not None, sf.id.get("name", "?"))
    except Exception as e:
        report("Stockfish", False, f"{cfg.stockfish}: {type(e).__name__} (run: bash engine/rust/build.sh stockfish)")
    print(
        f"Plan: {cfg.cycles_per_day} x ({cfg.games_per_cycle} games + self-train); "
        f"opponents {cfg.match_min_rating}-{cfg.match_max_rating}; "
        f"accepting {cfg.accept_min_rating}-{cfg.accept_max_rating}"
    )
    return 0 if ok else 1


def train_now(cfg: Config, sv: Service) -> int:
    import threading

    from .state import State
    from .train import train

    if sv.running():
        print("The bot is running and trains by itself. Stop it first.")
        return 1
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    s = train(cfg, State(sv.dir / "bot.db"), threading.Event())
    print(f"{s.games} games, {s.moves} better moves stored, {s.failed} failed")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 main.py bot", description="Lichess bot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("start", help="start in the background")
    p = sub.add_parser("stop", help="finish current games, then stop")
    p.add_argument("--now", action="store_true", help="stop immediately")
    sub.add_parser("status", help="show today's progress")
    p = sub.add_parser("logs", help="show the log")
    p.add_argument("-n", type=int, default=30)
    p.add_argument("-f", "--follow", action="store_true")
    sub.add_parser("check", help="test token, engine and Stockfish without playing")
    sub.add_parser("train", help="train on waiting games now")
    sub.add_parser("supervise", help="(internal) run in this window")
    sub.add_parser("worker", help="(internal)")
    a = ap.parse_args(argv)
    try:
        cfg = load_config()
    except ConfigError as e:
        if a.cmd in ("stop", "status", "logs"):  # must work even with broken settings
            from .config import load_env

            sv = Service(Path(load_env().get("BOT_DATA_DIR") or ROOT / "data" / "bot"))
        else:
            print(f"Please fix the settings:\n{e}")
            return EXIT_CONFIG
    else:
        sv = Service(cfg.data_dir)
    if a.cmd == "start":
        return start(cfg, sv)
    if a.cmd == "stop":
        return stop(sv, a.now)
    if a.cmd == "status":
        return show_status(sv)
    if a.cmd == "logs":
        return show_log(sv, a.n, a.follow)
    if a.cmd == "check":
        return check(cfg)
    if a.cmd == "train":
        return train_now(cfg, sv)
    if a.cmd == "supervise":
        return supervise(cfg, sv)
    return run_worker(cfg, sv)
