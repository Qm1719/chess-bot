"""
main.py — Entry point for the Chess AI Assignment project.

Usage:
  python main.py
      Interactive menu: Play (GUI) | Lichess bot
  python main.py bot start | stop | status | logs | check | train
      Lichess bot in the background: plays, trains itself, repeats daily (see bot/README.md)
  python main.py gui | play
      Launch the GUI
  python main.py install [--all]
      Download large assets from GitHub (see install.py)
  python main.py bench [level] [games]
  python main.py match [Lw] [Lb] [games]
"""

from __future__ import annotations

import os
import sys

_V5_ROOT = os.path.abspath(os.path.dirname(__file__))
_ENGINE = os.path.join(_V5_ROOT, "engine")
_DATA = os.path.join(_V5_ROOT, "data")
for _p in (_V5_ROOT, _ENGINE, _DATA):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def load_v5_env() -> None:
    """Load `.env` then `selftrain.env` if present (later files only fill missing keys)."""
    for name in (".env", "selftrain.env"):
        p = os.path.join(_V5_ROOT, name)
        if not os.path.isfile(p):
            continue
        try:
            from dotenv import load_dotenv  # type: ignore

            load_dotenv(p, override=False)
        except Exception:
            with open(p, encoding="utf-8", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    k, v = k.strip(), v.strip().strip("'").strip('"')
                    if k and k not in os.environ:
                        os.environ[k] = v


def _asset_status():
    from install import AssetStatus, apply_playable_env, asset_status

    return asset_status, apply_playable_env, AssetStatus


def _menu_warning(st, choice: int) -> str:
    notes: list[str] = []
    if choice in (1, 2):
        if not st.nnue_ok:
            try:
                from engine.level_policy import restricted_levels_text

                notes.append(restricted_levels_text())
            except Exception:
                notes.append("levels 3,4,7–10 locked (NNUE missing)")
        if not st.syzygy_ok:
            notes.append("Syzygy missing → no 3–5 piece TBs")
        if not notes:
            return ""
        return "  [" + "; ".join(notes) + "]"
    if choice == 3:
        if not st.stockfish_ok:
            return "  [Stockfish missing — required for self-train]"
    return ""


def _prompt_yes(prompt: str) -> bool:
    try:
        ans = input(prompt).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return ans in ("y", "yes")


def _offer_install(components: set[str], label: str) -> bool:
    if not _prompt_yes(f"  Download {label} from GitHub now? [y/N]: "):
        return False
    from install import run_install

    print()
    rc = run_install(components)
    print()
    return rc == 0


def _prepare_play_mode(st) -> object:
    """Options 1–2: optional NNUE/Syzygy install; always leave engine playable."""
    asset_status, apply_playable_env, _ = _asset_status()
    refreshed = st
    if not st.nnue_ok:
        print(
            "\nStockfish NNUE (~110 MB) is not installed — "
            "levels 3, 4, 7, 8, 9, and 10 are unavailable (use levels 1, 2, 5, or 6)."
        )
        if _offer_install({"nnue", "bridge"}, "NNUE + bridge"):
            refreshed = asset_status()
    if not refreshed.nnue_ok:
        print(
            "Continuing without Stockfish NNUE — levels 1, 2, 5, 6 only "
            "(levels 3, 4, 7, 8, 9, 10 are locked)."
        )
    if not refreshed.syzygy_ok:
        print("\nSyzygy 3–4–5 tablebases (~1 GB) are not installed — endgames use search only.")
        if _prompt_yes("  Download Syzygy tablebases now? [y/N]: "):
            from install import run_install

            print()
            run_install({"syzygy"})
            print()
            refreshed = asset_status()
    apply_playable_env(refreshed)
    return refreshed


def _print_menu(st) -> None:
    print(
        "1) Play (local GUI)"
        + _menu_warning(st, 1)
        + "\n2) Start the Lichess bot in the background (plays and trains itself)"
        + "\n3) Lichess bot status"
        + "\n4) Stop the Lichess bot"
        + "\n"
    )
    if not st.nnue_ok or not st.syzygy_ok or not st.stockfish_ok:
        print(
            "Tip: run `python main.py install` to fetch assets from "
            "https://github.com/Qm1719/chess-bot\n"
        )


def run_gui() -> None:
    from engine.gui import main

    main()


def run_benchmark(level: int = 5, games: int = 10) -> None:
    from engine.agents_v4 import benchmark

    print(f"Benchmarking Level {level} vs Random over {games} games...\n")
    wins, draws, losses = benchmark(level=level, games=games, verbose=True)
    total = wins + draws + losses
    print(f"\nFinal: {wins}/{total} wins, {draws} draws, {losses} losses")
    win_pct = 100 * wins / total if total else 0
    print(f"Win rate: {win_pct:.1f}%")


def run_match(level_w: int, level_b: int, games: int = 10) -> None:
    from engine.agents_v4 import get_agent, run_match

    agent_w = get_agent(level_w)
    agent_b = get_agent(level_b)
    wins_w = wins_b = draws = 0
    print(f"Match: {agent_w.name} (White) vs {agent_b.name} (Black), {games} games\n")
    for i in range(games):
        result = run_match(agent_w, agent_b, verbose=False)
        if result == "white":
            wins_w += 1
        elif result == "black":
            wins_b += 1
        else:
            draws += 1
        print(f"  Game {i+1:2d}: {result}")
    print(f"\nWhite wins: {wins_w}  |  Black wins: {wins_b}  |  Draws: {draws}")


def _interactive_menu() -> None:
    load_v5_env()
    asset_status, apply_playable_env, _ = _asset_status()
    st = asset_status()
    apply_playable_env(st)

    _print_menu(st)
    try:
        c = input("Choice [1-4] (q=quit): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return

    if c in ("1", "p", "play", "gui"):
        _prepare_play_mode(st)
        run_gui()
    elif c in ("2", "3", "4"):
        from bot.service import main as bot_main

        raise SystemExit(bot_main([{"2": "start", "3": "status", "4": "stop"}[c]]))
    elif c in ("q", "quit", ""):
        return
    else:
        print("Unknown choice.", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    args = [a.lower() for a in sys.argv[1:]]
    if not args or args[0] in ("menu", "i", "interactive"):
        _interactive_menu()
    elif args[0] == "bot":
        from bot.service import main as bot_main

        raise SystemExit(bot_main(sys.argv[2:]))
    elif args[0] == "install":
        from install import main as install_main

        raise SystemExit(install_main(sys.argv[2:]))
    elif args[0] in ("gui", "play", "1"):
        load_v5_env()
        asset_status, apply_playable_env, _ = _asset_status()
        _prepare_play_mode(asset_status())
        run_gui()
    elif args[0] == "bench":
        load_v5_env()
        asset_status, apply_playable_env, _ = _asset_status()
        apply_playable_env(asset_status())
        level = int(args[1]) if len(args) > 1 else 5
        games = int(args[2]) if len(args) > 2 else 10
        run_benchmark(level, games)
    elif args[0] == "match":
        load_v5_env()
        asset_status, apply_playable_env, _ = _asset_status()
        apply_playable_env(asset_status())
        lw = int(args[1]) if len(args) > 1 else 3
        lb = int(args[2]) if len(args) > 2 else 7
        g = int(args[3]) if len(args) > 3 else 10
        run_match(lw, lb, g)
    else:
        print(__doc__)
        raise SystemExit(2)
