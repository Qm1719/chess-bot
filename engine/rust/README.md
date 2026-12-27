# Chess Bot v4 — Rust engine

Native standard-chess UCI engine for Qm1719/chess-bot. Extract the archive at the repository root; the original Python files and data are left intact.

## Use
```sh
bash engine/rust/build.sh          # engine, NNUE bridge and Stockfish, tuned for this CPU
bash engine/rust/build.sh engine   # only the engine
```
The executable is `engine/rust/bin/chess-bot-rust`; intermediate files go to `rustchess/`.
The bot in `bot/` starts it by itself.

In the existing Lichess-bot configuration, select the executable directly as the UCI engine (rather than running the Python UCI bridge). The UCI option `Level` accepts 1–10, default 10. The Lichess client, account, token, challenge settings and self-training scripts are not part of this engine archive and do not need to be ported. The Python GUI still uses the original Python engine; this is a UCI/search backend, not a GUI rewrite.

The executable locates the original repository's `data/` and `engine/` automatically. If necessary, set `CHESS_BOT_ROOT` to the repository root.

## Engine features
- Legal move generation (including castling, en passant and all promotions), position/FEN and move history, iterative deepening/PVS alpha-beta, aspiration, transposition table, SEE, quiescence, killer/history ordering, late-move reductions, check and pawn-threat extensions.
- Original piece-square tables and evaluation terms, level presets, opening lines, legacy Zobrist keys and SQLite experience-book format. Repetition, fifty-move rule and insufficient-material handling.
- Existing SQLite opening lines automatically read from `data/opening_lines.sqlite3`. Experience lookup when `V4_EXPERIENCE_BOOK=1`; honors `V4_EXPERIENCE_BOOK_PATH` and `V4_EXPERIENCE_USAGE_LOG`.
- Native Syzygy probing from the existing tablebase directory (or `SYZYGY_PATH` / `SYZYGY`); honors `SYZYGY_MAX_PIECES` and `V4_SYZYGY_FORCE`.
- Optional bounded mate proof (`V4_MATE_MODE=1`, `V4_MATE_MODE_MAX_PLY`), clock/stop/ponder handling and searchmoves.

NNUE uses the repository's existing Stockfish C ABI bridge. Set `SF_NNUE_LIBRARY` and `SF_NNUE_FILE` if needed; `SF_NNUE`, `SF_NNUE_BLEND`, and `NNUE_OFF` control use. The compatible big and small networks and platform-specific DLL/.so must already be present. This archive includes the tested Debian x86-64 Linux bridge at `engine/sf_nnue_bridge/sf_nnue_bridge.so`, built from your existing bridge and Stockfish sources. Rebuild with the repository's existing build script on other Linux distributions. On Windows, use the existing DLL.

The big network `data/nnue/nn-c288c895ea92.nnue` is available through Git LFS (108,919,594 bytes; SHA-256 `c288c895ea924429ea9092e3f36b2b3c1f00f2a3a4c759ff7e57e79e3b43e4a7`). Run `git lfs pull` in your checkout if only the 134-byte pointer is present. The small network `nn-37f18f62d772.nnue` is not in your checkout; download the matching official network to the same directory:
```sh
curl -fL https://tests.stockfishchess.org/api/nn/nn-37f18f62d772.nnue -o data/nnue/nn-37f18f62d772.nnue
```
Its verified SHA-256 is `37f18f62d772f3107e1d6aaca3898c130c3c86f2ab63e6555fbbca20635a899d`. No large networks or tablebase files are bundled. The original optional NumPy model imports a missing `nnue_features` module, so that NPZ-specific fallback is not replicated. Without a working Stockfish bridge, the engine uses the original static evaluator.

This is a native port, not an exact move-for-move emulation: SEE, search termination, move ordering, mate proof and draw handling have been adapted. The original difficulty presets are retained, but ratings still require fresh match benchmarks.

## Verification
Built and tested on Debian x86-64. Cargo tests, starting-position perft (197281 at depth 4), 300 positions matching the Python static evaluation and original experience hash exactly, legal timed moves, UCI Levels 1–10, repetition/history, castling, en passant, promotion, stop, ponderhit, python-chess client integration, actual KQvK tablebase, SQLite experience lookup, an NNUE C ABI fixture, and real Stockfish NNUE inference (both networks downloaded and hash-verified; Linux bridge built from the repository sources) passed. The compiled Rust UCI engine reported `sf_nnue=on`, completed search iterations, and returned legal moves on three distinct positions using actual NNUE scoring.

```sh
cargo test --release --locked --manifest-path engine/rust/Cargo.toml
```

Dependencies are pinned in Cargo.lock. Shakmaty and shakmaty-syzygy are GPL-3.0-or-later; review dependency licensing before redistributing a combined binary.
