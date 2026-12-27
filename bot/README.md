# Lichess bot

Plays with the Rust engine (`engine/rust`), trains itself with Stockfish, and runs in the background.

## Use

```bash
python3 main.py bot start      # start in the background; the window can be closed
python3 main.py bot status     # progress today, current games
python3 main.py bot stop       # finish current games, then stop
python3 main.py bot stop --now # stop at once (unfinished games may be lost on time)
python3 main.py bot logs -f    # follow the log (Ctrl+C leaves the bot running)
python3 main.py bot check      # test token, engine and Stockfish without playing
python3 main.py bot train      # train on waiting games now (while the bot is stopped)
```

From a Windows cmd window, put `wsl -d <distro> --cd "<this project's folder>"` in front.

## First-time setup

1. `python3 -m pip install -r bot/requirements.txt`
2. `bash engine/rust/build.sh` (needs Rust, `build-essential`, and the networks in `data/nnue/`)
3. Copy `.env.example` to `.env` and fill in `LICHESS_TOKEN`. All settings are explained there.
4. `python3 main.py bot check`

The account must be a BOT account. The upgrade is permanent and only works before the account's first game:
`curl -d '' https://lichess.org/api/bot/account/upgrade -H "Authorization: Bearer <token>"`

## What it does

Two games can run at the same time:

| Slot | Opponents | Counts toward the daily goal |
|---|---|---|
| Incoming | anyone within `ACCEPT_*` | no |
| Matchmaking | online bots within `MATCH_*` | yes |

Every UTC day: (25 matchmaking games, then self-training) x 3, then matchmaking rests until 00:00 UTC.
If the day ends early, the count starts again at zero; drawn or lost games not yet used are trained on next time.
Aborted games do not count. Lichess allows 100 bot-versus-bot games per day, so incoming bots use up that
allowance too, while humans do not. When it runs out, the bot trains on what it has and waits.

Self-training checks each drawn or lost game with Stockfish and stores a better move for every
mistake in `data/experience_book.sqlite3`. The engine looks there before searching.

## When things go wrong

| Problem | What happens |
|---|---|
| Internet lost, laptop asleep | reconnects and resumes the game if it is still running |
| Bot crashes or hangs | a supervisor restarts it; unfinished games are reopened |
| Restart or power cut | run `start` again; counts and training state are in `data/bot/bot.db` |
| Engine crashes or hangs | restarted within the same move; at worst a random legal move is played |
| A game ended while offline | the result is fetched from Lichess |
| Rate limit | waits as long as Lichess asks |
| Token rejected | stops with a message in `data/bot/bot.log` |

## Files

`config.py` settings, `api.py` Lichess client, `worker.py` main loop, `plan.py` daily plan, `game.py` one game,
`engine.py` engine process, `train.py` self-training, `state.py` database, `service.py` commands and supervisor.
Runtime data (database, logs, PGNs) is in `data/bot/`.

Tests: `bash bot/tests/run.sh` (they use a fake server, never lichess.org).
