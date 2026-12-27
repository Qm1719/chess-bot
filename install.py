#!/usr/bin/env python3
"""
Download large runtime assets for the chess bot from GitHub.

Primary source: https://github.com/Qm1719/chess-bot  (branch: master)

Usage (from repo root):
  python install.py              # NNUE nets + bridge + Stockfish for this OS
  python install.py --all        # above + full Syzygy 3–4–5 table pack (~1 GB)
  python install.py --check      # report what is present / missing
  python install.py --only syzygy

Environment:
  GITHUB_TOKEN  — optional; raises GitHub API rate limits for Syzygy listing
  CHESS_BOT_REPO / CHESS_BOT_REF — override source repo or branch
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from dataclasses import dataclass
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent
DEFAULT_REPO = os.environ.get("CHESS_BOT_REPO", "Qm1719/chess-bot")
DEFAULT_REF = os.environ.get("CHESS_BOT_REF", "master")
RAW_BASE = "https://raw.githubusercontent.com/{repo}/{ref}"
LFS_BATCH_URL = "https://github.com/{repo}.git/info/lfs/objects/batch"
GITHUB_API = "https://api.github.com/repos/{repo}"
SYZYGY_PREFIX = "data/3-4-5_pieces_Syzygy/3-4-5/"

# Git LFS objects on chess-bot (oid without sha256: prefix, expected byte size).
LFS_MANIFEST: dict[str, tuple[str, int]] = {
    "data/nnue/nn-c288c895ea92.nnue": (
        "c288c895ea924429ea9092e3f36b2b3c1f00f2a3a4c759ff7e57e79e3b43e4a7",
        108_919_594,
    ),
    "engine/stockfish/stockfish-windows-x86-64-avxvnni.exe": (
        "4dfcc2973bfee5cb62132b0607ac1b033b5ffd6b9d74049f9b630e78d9395edc",
        114_003_968,
    ),
    "engine/stockfish/stockfish-ubuntu-x86-64-avx512": (
        "efaeb51376407161dfbb468178ee2d53c465af1add0bf04b2c524a8ae07dee76",
        112_929_152,
    ),
}

# Regular Git blobs (not LFS) on chess-bot.
RAW_MANIFEST: tuple[str, ...] = (
    "engine/sf_nnue_bridge/sf_nnue_bridge.dll",
    "engine/sf_nnue_bridge/libwinpthread-1.dll",
    "data/nnue/nnue_weights.npz",
)

# Required by sf_nnue_bridge but not stored on chess-bot; official Stockfish mirrors.
SMALL_NNUE_NAME = "nn-37f18f62d772.nnue"
SMALL_NNUE_URLS = (
    f"https://tests.stockfishchess.org/api/nn/{SMALL_NNUE_NAME}",
    f"https://github.com/official-stockfish/networks/raw/master/{SMALL_NNUE_NAME}",
)

_LFS_POINTER = re.compile(
    r"^version https://git-lfs\.github\.com/spec/v1\s+"
    r"oid sha256:([0-9a-f]{64})\s+size (\d+)\s*$",
    re.MULTILINE,
)


class Asset(NamedTuple):
    rel: str
    dest: Path
    kind: str  # lfs | raw | external


@dataclass(frozen=True)
class AssetStatus:
    """Runtime asset presence (used by main.py for warnings and fallbacks)."""

    nnue_ok: bool
    syzygy_ok: bool
    stockfish_ok: bool
    npz_ok: bool

    @property
    def play_strong(self) -> bool:
        """Full-strength local/Lichess play (Stockfish NNUE bridge)."""
        return self.nnue_ok

    @property
    def play_ok(self) -> bool:
        """Always true if Python deps exist — PST + books work without optional assets."""
        return True


def _bridge_path() -> Path:
    if os.name == "nt":
        return ROOT / "engine/sf_nnue_bridge/sf_nnue_bridge.dll"
    return ROOT / "engine/sf_nnue_bridge/sf_nnue_bridge.so"


def _rust_oppochess_path() -> Path | None:
    """Rust UCI binary in the portable chess bundle (NNUE built in)."""
    for name in ("oppochess", "oppochess.exe"):
        p = ROOT / "lichess-bot/engines" / name
        if p.is_file() and not _is_lfs_pointer(p) and p.stat().st_size > 500_000:
            return p
    return None


def _nnue_nets_ready() -> bool:
    big = ROOT / "data/nnue/nn-c288c895ea92.nnue"
    small = ROOT / "data/nnue" / SMALL_NNUE_NAME
    exp_big = LFS_MANIFEST["data/nnue/nn-c288c895ea92.nnue"][1]
    return bool(
        _file_ok(big, exp_big)
        and _file_ok(small, None)
        and small.is_file()
        and small.stat().st_size > 1_000_000
    )


def _nnue_ready() -> bool:
    if not _nnue_nets_ready():
        return False
    if _rust_oppochess_path() is not None:
        return True
    bridge = _bridge_path()
    if not bridge.is_file() or _is_lfs_pointer(bridge) or bridge.stat().st_size < 10_000:
        return False
    if os.name == "nt":
        pthread = ROOT / "engine/sf_nnue_bridge/libwinpthread-1.dll"
        if not pthread.is_file():
            return False
    return True


def _syzygy_ready() -> bool:
    leaf = ROOT / "data/3-4-5_pieces_Syzygy/3-4-5"
    if not leaf.is_dir():
        return False
    return any(leaf.glob("*.rtbw")) or any(leaf.glob("*.rtbz"))


def _stockfish_ready() -> bool:
    rel = _stockfish_rel()
    if rel:
        p = ROOT / rel
        exp = LFS_MANIFEST.get(rel, (None, None))[1]
        if _file_ok(p, exp):
            return True
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from engine.stockfish_path import detect_stockfish_path  # type: ignore

        path = detect_stockfish_path()
        if os.path.isfile(path):
            return not _is_lfs_pointer(Path(path))
        import shutil

        return shutil.which(path) is not None
    except Exception:
        return False


def asset_status() -> AssetStatus:
    npz = ROOT / "data/nnue/nnue_weights.npz"
    return AssetStatus(
        nnue_ok=_nnue_ready(),
        syzygy_ok=_syzygy_ready(),
        stockfish_ok=_stockfish_ready(),
        npz_ok=_file_ok(npz, None),
    )


def apply_playable_env(status: AssetStatus | None = None) -> None:
    """Disable features that would error when assets are missing; keep play working."""
    st = status or asset_status()
    if not st.nnue_ok:
        os.environ["SF_NNUE"] = "0"
    else:
        os.environ.pop("SF_NNUE", None)
        big = ROOT / "data/nnue/nn-c288c895ea92.nnue"
        if big.is_file():
            os.environ.setdefault("OPPOCHESS_NNUE_PATH", str(big.resolve()))
        os.environ.setdefault("OPPOCHESS_CHESS_ROOT", str(ROOT.resolve()))
        exp = ROOT / "data/experience_book.sqlite3"
        if exp.is_file():
            os.environ.setdefault("V4_EXPERIENCE_BOOK_PATH", str(exp.resolve()))
    if not st.npz_ok:
        os.environ["NNUE_OFF"] = "1"
    else:
        os.environ.pop("NNUE_OFF", None)


def run_install(components: set[str], *, force: bool = False, jobs: int = 8) -> int:
    return cmd_install(components, force, jobs, DEFAULT_REPO, DEFAULT_REF)


def _github_headers() -> dict[str, str]:
    h = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "chess-bot-install",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _lfs_headers() -> dict[str, str]:
    return {
        "Accept": "application/vnd.git-lfs+json",
        "Content-Type": "application/vnd.git-lfs+json; charset=utf-8",
        "User-Agent": "chess-bot-install",
    }


def _raw_url(repo: str, ref: str, rel_path: str) -> str:
    return RAW_BASE.format(repo=repo, ref=ref) + "/" + rel_path.replace("\\", "/")


def _is_lfs_pointer(path: Path) -> bool:
    try:
        if path.stat().st_size > 512:
            return False
        text = path.read_text(encoding="utf-8", errors="replace")
        return text.startswith("version https://git-lfs.github.com/spec/v1")
    except OSError:
        return False


def _file_ok(path: Path, expected_size: int | None) -> bool:
    if not path.is_file() or _is_lfs_pointer(path):
        return False
    if expected_size is None:
        return path.stat().st_size > 0
    return path.stat().st_size == expected_size


def _download_stream(url: str, dest: Path, expected_size: int | None = None) -> None:
    """Download URL to dest (atomic via sibling .part file on disk)."""
    dest = dest.resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f"{dest.name}.part"
    if tmp.exists():
        tmp.unlink()

    req = urllib.request.Request(url, headers={"User-Agent": "chess-bot-install"})
    # Large LFS objects need a long read timeout (108 MB+).
    timeout_s = 1800 if (expected_size or 0) > 50_000_000 else 300
    chunk = 1024 * 1024

    last_err: Exception | None = None
    for attempt in range(2):
        if tmp.exists():
            tmp.unlink()
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                total = int(resp.headers.get("Content-Length") or 0) or (expected_size or 0)
                downloaded = 0
                with open(tmp, "wb") as out:
                    while True:
                        block = resp.read(chunk)
                        if not block:
                            break
                        out.write(block)
                        downloaded += len(block)
                        if total and downloaded > 0 and downloaded % (20 * chunk) < chunk:
                            print(
                                f"    … {downloaded / 1e6:.1f} / {total / 1e6:.1f} MB",
                                flush=True,
                            )

            if not tmp.is_file():
                raise OSError(f"download failed: temp file missing ({tmp})")
            got = tmp.stat().st_size
            if expected_size is not None and got != expected_size:
                raise RuntimeError(
                    f"size mismatch for {dest.name}: got {got}, expected {expected_size}"
                )
            if dest.exists():
                dest.unlink()
            os.replace(os.fspath(tmp), os.fspath(dest))
            return
        except Exception as e:
            last_err = e
            if tmp.is_file():
                tmp.unlink()
            if attempt == 0:
                print(f"    download interrupted, retrying… ({e})", flush=True)
    assert last_err is not None
    raise last_err


def _lfs_download_urls(repo: str, oid_to_path: dict[str, str]) -> dict[str, str]:
    """Map repo-relative path -> signed download URL."""
    obj_list = [{"oid": oid, "size": LFS_MANIFEST[rel][1]} for oid, rel in oid_to_path.items()]
    payload = {
        "operation": "download",
        "transfers": ["basic"],
        "objects": obj_list,
    }
    url = LFS_BATCH_URL.format(repo=repo)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=_lfs_headers(),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    path_by_oid = {oid: rel for oid, rel in oid_to_path.items()}
    out: dict[str, str] = {}
    for obj in data.get("objects", []):
        oid = obj.get("oid")
        actions = obj.get("actions") or {}
        href = (actions.get("download") or {}).get("href")
        rel = path_by_oid.get(oid or "")
        if rel and href:
            out[rel] = href
    return out


def _copy_local_fallback(rel: str, dest: Path, expected_size: int | None) -> bool:
    """If a sibling checkout has the file (e.g. submission v5), copy instead of re-downloading."""
    for alt_name in ("submission v5", "submission v4"):
        src = (ROOT.parent / alt_name / rel).resolve()
        if not src.is_file() or _is_lfs_pointer(src):
            continue
        if expected_size is not None and src.stat().st_size != expected_size:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        print(f"  COPY {rel} (from {alt_name})")
        return True
    return False


def _fetch_lfs(repo: str, rel: str, oid: str, size: int, dest: Path, force: bool) -> str:
    if _file_ok(dest, size) and not force:
        return "skip"
    if not force and _copy_local_fallback(rel, dest, size):
        return "ok"
    urls = _lfs_download_urls(repo, {oid: rel})
    href = urls.get(rel)
    if not href:
        raise RuntimeError(f"LFS batch API did not return a URL for {rel}")
    print(f"  LFS {rel} ({size / 1e6:.1f} MB)")
    try:
        _download_stream(href, dest, expected_size=size)
    except Exception:
        if _copy_local_fallback(rel, dest, size):
            return "ok"
        raise
    return "ok"


def _fetch_raw(repo: str, ref: str, rel: str, dest: Path, force: bool) -> str:
    if dest.is_file() and not _is_lfs_pointer(dest) and dest.stat().st_size > 0 and not force:
        return "skip"
    url = _raw_url(repo, ref, rel)
    print(f"  GET {rel}")
    _download_stream(url, dest)
    return "ok"


def _fetch_small_nnue(dest: Path, force: bool) -> str:
    if _file_ok(dest, None) and dest.stat().st_size > 1_000_000 and not force:
        return "skip"
    last_err: Exception | None = None
    for url in SMALL_NNUE_URLS:
        try:
            print(f"  GET {SMALL_NNUE_NAME} (Stockfish mirror)")
            _download_stream(url, dest)
            if dest.stat().st_size < 1_000_000:
                raise RuntimeError("downloaded file too small")
            return "ok"
        except Exception as e:
            last_err = e
            dest.unlink(missing_ok=True)
    raise RuntimeError(f"failed to download {SMALL_NNUE_NAME}: {last_err}")


def _list_syzygy_blobs(repo: str, ref: str) -> list[tuple[str, int | None]]:
    url = GITHUB_API.format(repo=repo) + f"/git/trees/{ref}?recursive=1"
    req = urllib.request.Request(url, headers=_github_headers())
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("truncated"):
        raise RuntimeError("Git tree response truncated; set GITHUB_TOKEN or use git clone.")
    out: list[tuple[str, int | None]] = []
    for item in data.get("tree", []):
        if item.get("type") != "blob":
            continue
        path = item.get("path") or ""
        if not path.startswith(SYZYGY_PREFIX):
            continue
        if path.endswith((".rtbw", ".rtbz")):
            out.append((path, item.get("size")))
    return sorted(out)


def _install_syzygy(
    repo: str, ref: str, force: bool, jobs: int
) -> tuple[int, int, int]:
    print("Listing Syzygy files via GitHub API…")
    blobs = _list_syzygy_blobs(repo, ref)
    if not blobs:
        print("  No Syzygy blobs found on remote.")
        return 0, 0, 0
    total_bytes = sum(s or 0 for _, s in blobs)
    print(f"  {len(blobs)} files, ~{total_bytes / 1e9:.2f} GB")

    todo: list[tuple[str, Path, str]] = []
    for rel, _size in blobs:
        dest = ROOT / rel
        if _file_ok(dest, _size) and not force:
            continue
        todo.append((rel, dest, _raw_url(repo, ref, rel)))

    if not todo:
        return len(blobs), 0, 0

    ok = skip = 0

    def one(item: tuple[str, Path, str]) -> str:
        rel, dest, url = item
        _download_stream(url, dest)
        return rel

    print(f"Downloading {len(todo)} Syzygy files ({jobs} workers)…")
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = {pool.submit(one, t): t[0] for t in todo}
        done = 0
        for fut in as_completed(futures):
            done += 1
            rel = futures[fut]
            try:
                fut.result()
                ok += 1
            except Exception as e:
                print(f"  FAIL {rel}: {e}", file=sys.stderr)
            if done % 25 == 0 or done == len(todo):
                print(f"  … {done}/{len(todo)}")

    skip = len(blobs) - len(todo)
    return skip, ok, len(todo) - ok


def _stockfish_rel() -> str | None:
    sysname = platform.system().lower()
    if sysname.startswith("win"):
        return "engine/stockfish/stockfish-windows-x86-64-avxvnni.exe"
    if sysname.startswith("linux"):
        return "engine/stockfish/stockfish-ubuntu-x86-64-avx512"
    return None


def _planned_assets(components: set[str]) -> list[Asset]:
    assets: list[Asset] = []
    if components & {"nnue", "engine", "all"}:
        assets.append(Asset("data/nnue/nn-c288c895ea92.nnue", ROOT / "data/nnue/nn-c288c895ea92.nnue", "lfs"))
        assets.append(
            Asset(
                f"data/nnue/{SMALL_NNUE_NAME}",
                ROOT / "data/nnue" / SMALL_NNUE_NAME,
                "external",
            )
        )
    if components & {"bridge", "engine", "all"}:
        for rel in RAW_MANIFEST:
            if rel.endswith(".dll") and os.name != "nt":
                continue
            assets.append(Asset(rel, ROOT / rel, "raw"))
    if components & {"stockfish", "engine", "all"}:
        sf = _stockfish_rel()
        if sf:
            assets.append(Asset(sf, ROOT / sf, "lfs"))
    return assets


def cmd_check() -> int:
    print(f"Root: {ROOT}\n")
    st = asset_status()
    missing: list[str] = []

    def line(label: str, ok: bool, detail: str = "") -> None:
        if ok:
            print(f"  OK   {label}{detail}")
        else:
            print(f"  MISS {label}")
            missing.append(label)

    line(
        "big NNUE",
        _file_ok(ROOT / "data/nnue/nn-c288c895ea92.nnue", LFS_MANIFEST["data/nnue/nn-c288c895ea92.nnue"][1]),
    )
    line("small NNUE", _file_ok(ROOT / "data/nnue" / SMALL_NNUE_NAME, None))
    line("NNUE bridge", _bridge_path().is_file() and not _is_lfs_pointer(_bridge_path()))
    line("Stockfish NNUE (combined)", st.nnue_ok)
    line("npz delta NNUE", st.npz_ok)
    line("Stockfish binary", st.stockfish_ok)
    syz = ROOT / "data/3-4-5_pieces_Syzygy/3-4-5"
    if st.syzygy_ok:
        n = sum(1 for _ in syz.glob("*.rtb*"))
        print(f"  OK   Syzygy dir  ({n} .rtbw/.rtbz files)")
    else:
        print("  MISS Syzygy tables")
        missing.append("syzygy")
    if not st.nnue_ok and os.name != "nt":
        print("  NOTE NNUE bridge .so: cd engine/sf_nnue_bridge && ./build_linux.sh")

    if missing:
        print(f"\nMissing: {', '.join(missing)}")
        print("Install: python install.py  (or: python main.py install)")
        return 1
    print("\nAll core assets present.")
    return 0


def cmd_install(components: set[str], force: bool, jobs: int, repo: str, ref: str) -> int:
    print(f"Source: https://github.com/{repo} @ {ref}\n")
    (ROOT / "data" / "nnue").mkdir(parents=True, exist_ok=True)
    (ROOT / "engine" / "stockfish").mkdir(parents=True, exist_ok=True)
    stats = {"ok": 0, "skip": 0, "fail": 0}

    if components & {"syzygy", "all"}:
        try:
            sk, ok, fail = _install_syzygy(repo, ref, force, jobs)
            stats["skip"] += sk
            stats["ok"] += ok
            stats["fail"] += fail
        except Exception as e:
            print(f"Syzygy install failed: {e}", file=sys.stderr)
            stats["fail"] += 1
        print()

    for asset in _planned_assets(components):
        try:
            if asset.kind == "lfs":
                oid, size = LFS_MANIFEST[asset.rel]
                st = _fetch_lfs(repo, asset.rel, oid, size, asset.dest, force)
            elif asset.kind == "external":
                st = _fetch_small_nnue(asset.dest, force)
            else:
                st = _fetch_raw(repo, ref, asset.rel, asset.dest, force)
            stats[st] += 1
        except Exception as e:
            print(f"  FAIL {asset.rel}: {e}", file=sys.stderr)
            stats["fail"] += 1

    print(f"\nDone: {stats['ok']} downloaded, {stats['skip']} skipped, {stats['fail']} failed.")
    if os.name != "nt" and components & {"bridge", "engine", "all"}:
        so = ROOT / "engine/sf_nnue_bridge/sf_nnue_bridge.so"
        if not so.is_file():
            print(
                "Note: Linux/macOS need sf_nnue_bridge.so — not on GitHub; run:\n"
                "  cd engine/sf_nnue_bridge && ./build_linux.sh"
            )
    return 1 if stats["fail"] else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument(
        "--only",
        choices=("engine", "nnue", "bridge", "stockfish", "syzygy", "all"),
        default="engine",
        help="engine = nnue + bridge + stockfish; all adds syzygy (default: engine)",
    )
    p.add_argument("--all", action="store_true", help="Same as --only all")
    p.add_argument("--check", action="store_true", help="Only verify local files")
    p.add_argument("--force", action="store_true", help="Re-download even if present")
    p.add_argument("-j", "--jobs", type=int, default=8, help="Parallel downloads for Syzygy")
    p.add_argument("--repo", default=DEFAULT_REPO, help=f"GitHub repo (default: {DEFAULT_REPO})")
    p.add_argument("--ref", default=DEFAULT_REF, help=f"Branch or tag (default: {DEFAULT_REF})")
    args = p.parse_args(argv)

    if args.check:
        return cmd_check()

    if args.all:
        components = {"all"}
    elif args.only == "all":
        components = {"all"}
    elif args.only == "engine":
        components = {"nnue", "bridge", "stockfish"}
    else:
        components = {args.only}

    return cmd_install(components, args.force, args.jobs, args.repo, args.ref)


if __name__ == "__main__":
    raise SystemExit(main())
