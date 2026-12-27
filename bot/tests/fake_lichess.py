"""A tiny stand-in for lichess.org that can misbehave on purpose. No network access."""

from __future__ import annotations

import json
import queue
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import chess

ME = "testbot"


class Game:
    def __init__(self, gid: str, opponent: str, bot: bool, color: str) -> None:
        self.id, self.opponent, self.bot, self.color = gid, opponent, bot, color
        self.board = chess.Board()
        self.status, self.winner = "started", None
        self.streams: list[queue.Queue] = []

    def state(self) -> dict:
        s = {
            "type": "gameState", "moves": " ".join(m.uci() for m in self.board.move_stack),
            "wtime": 3000, "btime": 3000, "winc": 0, "binc": 0, "status": self.status,
        }  # fmt: skip
        return {**s, "winner": self.winner} if self.winner else s

    def full(self) -> dict:
        me = {"id": ME, "name": "TestBot", "title": "BOT", "rating": 2000}
        other = {"id": self.opponent.lower(), "name": self.opponent, "title": "BOT" if self.bot else None, "rating": 1900}
        w, b = (me, other) if self.color == "white" else (other, me)
        return {"type": "gameFull", "id": self.id, "initialFen": "startpos", "white": w, "black": b, "state": self.state()}


class FakeLichess:
    def __init__(self, *, plies: int = 14, faults: float = 0.0, daily_cap: int = 1000, answer: str = "accept") -> None:
        self.plies, self.faults, self.daily_cap, self.answer = plies, faults, daily_cap, answer
        self.lock = threading.RLock()
        self.games: dict[str, Game] = {}
        self.challenges: dict[str, dict] = {}
        self.listeners: list[queue.Queue] = []
        self.log: list[tuple[str, str]] = []
        self.illegal: list[str] = []
        self.max_live = {"outgoing": 0, "incoming": 0}
        self.origin: dict[str, str] = {}
        self.token_ok = True
        self.down = False
        self.rng = random.Random(5)
        self.n = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a) -> None:
                pass

            def do_GET(self) -> None:
                outer.handle(self, "GET")

            def do_POST(self) -> None:
                outer.handle(self, "POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *a: None  # type: ignore[method-assign]
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    # --- helpers -----------------------------------------------------------
    def new_id(self) -> str:
        self.n += 1
        return f"g{self.n:07d}"

    def emit(self, e: dict) -> None:
        for q in list(self.listeners):
            q.put(e)

    def live(self) -> list[Game]:
        return [g for g in self.games.values() if g.status == "started"]

    def ended(self, origin: str) -> int:
        return sum(1 for g in self.games.values() if g.status != "started" and self.origin[g.id] == origin)

    def begin(self, gid: str, opponent: str, bot: bool, origin: str) -> None:
        g = Game(gid, opponent, bot, "white" if self.n % 2 else "black")
        self.games[gid], self.origin[gid] = g, origin
        live = sum(self.origin[x.id] == origin for x in self.live())
        self.max_live[origin] = max(self.max_live[origin], live)
        self.emit({"type": "gameStart", "game": {"gameId": gid, "id": gid}})
        self.opponent_moves(g)

    def visitor(self, name: str = "Human", rating: int = 1500, bot: bool = False, base: int = 180) -> str:
        """Someone challenges our bot."""
        with self.lock:
            cid = self.new_id()
            c = {
                "id": cid, "rated": True, "variant": {"key": "standard"},
                "challenger": {"id": name.lower(), "name": name, "rating": rating, "title": "BOT" if bot else None},
                "destUser": {"id": ME, "name": "TestBot"},
                "timeControl": {"type": "clock", "limit": base, "increment": 2},
            }  # fmt: skip
            self.challenges[cid] = c
            self.emit({"type": "challenge", "challenge": c})
            return cid

    def opponent_moves(self, g: Game) -> None:
        mine = (g.board.turn == chess.WHITE) == (g.color == "white")
        if g.status == "started" and not mine and not g.board.is_game_over():
            g.board.push(self.rng.choice(list(g.board.legal_moves)))
        if g.status == "started" and (g.board.is_game_over() or g.board.ply() >= self.plies):
            # Every third game is a loss, so that there is something to train on.
            k = int(g.id[1:]) % 3
            g.status = "draw" if k == 1 else "outoftime"
            other = "black" if g.color == "white" else "white"
            g.winner = None if k == 1 else (other if k == 0 else g.color)
        for q in list(g.streams):
            q.put(g.state())

    # --- HTTP --------------------------------------------------------------
    def handle(self, h: BaseHTTPRequestHandler, method: str) -> None:
        url = urlparse(h.path)
        path = url.path
        body = h.rfile.read(int(h.headers.get("Content-Length") or 0)).decode()
        with self.lock:
            self.log.append((method, path))
            roll = self.rng.random()
        if self.down:
            h.close_connection = True
            h.connection.close()
            return
        if not self.token_ok:
            return self.reply(h, {"error": "No such token"}, 401)
        if path == "/api/stream/event":
            return self.stream(h, self.listeners, self.first_events())
        if path.startswith("/api/bot/game/stream/"):
            g = self.games.get(path.rsplit("/", 1)[1])
            return self.stream(h, g.streams, [g.full()], g) if g else self.reply(h, {"error": "Not found"}, 404)
        if roll < self.faults / 2:
            return self.reply(h, {"error": "try again"}, 502)
        code, data = self.api(method, path, {k: v[0] for k, v in parse_qs(body).items()})
        if roll < self.faults:  # done, but the answer never arrives
            h.close_connection = True
            h.connection.close()
            return
        self.reply(h, data, code)

    def first_events(self) -> list[dict]:
        with self.lock:
            return [{"type": "gameStart", "game": {"gameId": g.id, "id": g.id}} for g in self.live()]

    def reply(self, h: BaseHTTPRequestHandler, data, code: int = 200) -> None:
        raw = (data if isinstance(data, str) else json.dumps(data)).encode()
        h.send_response(code)
        h.send_header("Content-Length", str(len(raw)))
        h.end_headers()
        h.wfile.write(raw)

    def stream(self, h: BaseHTTPRequestHandler, group: list, first: list[dict], g: Game | None = None) -> None:
        q: queue.Queue = queue.Queue()
        with self.lock:
            group.append(q)
            cut = time.monotonic() + (self.rng.uniform(0.5, 4) if self.faults else 1e9)
        h.send_response(200)
        h.send_header("Connection", "close")
        h.end_headers()
        h.close_connection = True
        try:
            for e in first:
                h.wfile.write((json.dumps(e) + "\n").encode())
            while time.monotonic() < cut and not self.down:
                try:
                    e = q.get(timeout=0.25)
                    h.wfile.write((json.dumps(e) + "\n").encode())
                    if g and e.get("status") not in ("started", None):
                        return
                except queue.Empty:
                    h.wfile.write(b"\n")
        except OSError:
            pass
        finally:
            group.remove(q)

    def api(self, method: str, path: str, form: dict) -> tuple[int, object]:
        with self.lock:
            parts = path.strip("/").split("/")
            if path == "/api/account":
                return 200, {"id": ME, "username": "TestBot", "title": "BOT"}
            if path == "/api/account/playing":
                return 200, {"nowPlaying": [{"gameId": g.id} for g in self.live()]}
            if path == "/api/bot/online":
                bots = [{"id": f"bot{i}", "username": f"Bot{i}", "title": "BOT", "perfs": {"blitz": {"rating": 1500 + i * 50}}} for i in range(20)]
                return 200, "\n".join(map(json.dumps, bots))
            if parts[:2] == ["game", "export"]:
                g = self.games.get(parts[2])
                if not g:
                    return 404, {"error": "Not found"}
                board, sans = chess.Board(), []
                for m in g.board.move_stack:
                    sans.append(board.san(m))
                    board.push(m)
                f = g.full()
                pl = {c: {"user": {"id": f[c]["id"], "name": f[c]["name"], "title": f[c]["title"]}} for c in ("white", "black")}
                return 200, {"id": g.id, "status": g.status, "winner": g.winner, "moves": " ".join(sans), "players": pl}
            if parts[:2] == ["api", "challenge"] and len(parts) == 3:
                if sum(g.bot for g in self.games.values()) >= self.daily_cap:
                    return 429, {"error": "limit", "ratelimit": {"key": "bot.vsBot.day", "seconds": 5000}}
                cid = self.new_id()
                c = {"id": cid, "challenger": {"id": ME}, "destUser": {"id": parts[2].lower(), "name": parts[2], "title": "BOT"}}
                self.challenges[cid] = c
                self.emit({"type": "challenge", "challenge": c})
                if self.answer == "accept":
                    self.begin(cid, parts[2], True, "outgoing")
                elif self.answer == "decline":
                    self.emit({"type": "challengeDeclined", "challenge": {**c, "declineReasonKey": "later"}})
                return 200, c
            if parts[:2] == ["api", "challenge"]:
                c = self.challenges.get(parts[2])
                if parts[3] == "accept" and c and parts[2] not in self.games:
                    who = c["challenger"]
                    self.begin(parts[2], who["name"], who["title"] == "BOT", "incoming")
                    return 200, {"ok": True}
                if parts[3] in ("decline", "cancel") and c:
                    c["declined"] = form.get("reason", "")
                    return 200, {"ok": True}
                return 404, {"error": "Not found"}
            if parts[:3] == ["api", "bot", "game"]:
                g = self.games[parts[3]]
                if parts[4] == "move":
                    mine = (g.board.turn == chess.WHITE) == (g.color == "white")
                    if g.status != "started" or not mine:
                        return 400, {"error": "Not your turn, or game already over"}
                    m = chess.Move.from_uci(parts[5])
                    if m not in g.board.legal_moves:
                        # A repeat of our last move means its reply was lost; that is fine.
                        if len(g.board.move_stack) < 2 or g.board.move_stack[-2] != m:
                            self.illegal.append(f"{g.board.fen()} {m}")
                        return 400, {"error": "illegal"}
                    g.board.push(m)
                    self.opponent_moves(g)
                return 200, {"ok": True}
            return 404, {"error": "Not found"}
