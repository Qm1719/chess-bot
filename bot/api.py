"""Small Lichess client: timeouts on everything, retries, and rate-limit handling."""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Iterator

import requests

log = logging.getLogger("bot.api")

STREAM_TIMEOUT = 25  # Lichess sends a keep-alive line every few seconds


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class AuthError(ApiError):
    """The token was rejected."""


class RateLimited(ApiError):
    def __init__(self, message: str, seconds: float, daily: bool = False) -> None:
        super().__init__(429, message)
        self.seconds = seconds
        self.daily = daily


def _error_body(r: requests.Response) -> tuple[str, dict[str, Any]]:
    try:
        body = r.json()
        if isinstance(body, dict):
            return str(body.get("error") or body), body
    except ValueError:
        pass
    return r.text[:200], {}


class Lichess:
    def __init__(self, token: str, url: str) -> None:
        self.url = url
        self.headers = {"Authorization": f"Bearer {token}", "User-Agent": "chess-bot-v5"}
        self._local = threading.local()
        self._quiet_until: dict[str, float] = {}

    def _session(self) -> requests.Session:
        # requests sessions are not thread-safe, so each thread has its own.
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            s.headers.update(self.headers)
            self._local.session = s
        return s

    def _request(
        self, method: str, path: str, kind: str, *, tries: int = 3, timeout: float = 10, stream: bool = False, **kw: Any
    ) -> requests.Response:
        """`kind` groups calls that share a rate limit."""
        for attempt in range(1, tries + 1):
            wait = self._quiet_until.get(kind, 0) - time.monotonic()
            if wait > 0:
                raise RateLimited(f"waiting before the next {kind} request", wait)
            try:
                r = self._session().request(
                    method, self.url + path, timeout=(10, STREAM_TIMEOUT) if stream else timeout, stream=stream, **kw
                )
            except requests.RequestException as e:
                self._local.session = None
                if attempt == tries:
                    raise ApiError(0, f"{type(e).__name__} on {path}") from e
                time.sleep(min(0.5 * 2**attempt, 5))
                continue
            if r.status_code < 400:
                return r
            message, body = _error_body(r)
            r.close()
            if r.status_code == 401:
                raise AuthError(401, message)
            limit = body.get("ratelimit") or {}
            if r.status_code == 429:
                # Lichess asks for a full minute of silence after a 429.
                daily = limit.get("key") == "bot.vsBot.day"
                seconds = float(limit.get("seconds") or (1 if kind == "move" else 60))
                if not daily:
                    self._quiet_until[kind] = time.monotonic() + seconds
                raise RateLimited(message, seconds, daily)
            if r.status_code >= 500 and attempt < tries:
                time.sleep(min(0.5 * 2**attempt, 5))
                continue
            err = ApiError(r.status_code, message)
            err.opponent_daily = limit.get("key") == "bot.vsBot.day"  # type: ignore[attr-defined]
            err.seconds = float(limit.get("seconds") or 0)  # type: ignore[attr-defined]
            raise err
        raise ApiError(0, "no attempts")

    def _stream(self, path: str, kind: str) -> Iterator[dict[str, Any] | None]:
        """Yield decoded lines, and None for each keep-alive. Raises when the connection is lost."""
        r = self._request("GET", path, kind, tries=1, stream=True)
        try:
            for line in r.iter_lines(chunk_size=1):
                yield json.loads(line) if line.strip() else None
        except (requests.RequestException, ValueError, AttributeError) as e:
            raise ApiError(0, f"stream lost: {type(e).__name__}") from e
        finally:
            r.close()

    # --- account -----------------------------------------------------------
    def account(self) -> dict[str, Any]:
        return self._request("GET", "/api/account", "account").json()

    def playing(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/account/playing", "playing", params={"nb": 50}).json()["nowPlaying"]

    def events(self) -> Iterator[dict[str, Any] | None]:
        return self._stream("/api/stream/event", "events")

    # --- challenges --------------------------------------------------------
    def online_bots(self) -> list[dict[str, Any]]:
        r = self._request("GET", "/api/bot/online", "bots", timeout=20, params={"nb": 300})
        return [json.loads(x) for x in r.text.splitlines() if x.strip()]

    def challenge(self, name: str, base: int, inc: int, rated: bool) -> str:
        data = {
            "rated": str(rated).lower(),
            "clock.limit": base,
            "clock.increment": inc,
            "color": "random",
            "variant": "standard",
        }
        # One try only: a retry could create a second challenge.
        body = self._request("POST", f"/api/challenge/{name}", "challenge", tries=1, data=data).json()
        return str((body.get("challenge") or body).get("id") or "")

    def cancel(self, challenge_id: str) -> None:
        self._request("POST", f"/api/challenge/{challenge_id}/cancel", "cancel")

    def accept(self, challenge_id: str) -> None:
        self._request("POST", f"/api/challenge/{challenge_id}/accept", "accept")

    def decline(self, challenge_id: str, reason: str) -> None:
        self._request("POST", f"/api/challenge/{challenge_id}/decline", "decline", data={"reason": reason})

    # --- games -------------------------------------------------------------
    def game(self, game_id: str) -> Iterator[dict[str, Any] | None]:
        return self._stream(f"/api/bot/game/stream/{game_id}", "game")

    def move(self, game_id: str, uci: str, offer_draw: bool = False) -> None:
        self._request(
            "POST",
            f"/api/bot/game/{game_id}/move/{uci}",
            "move",
            tries=4,
            timeout=5,
            params={"offeringDraw": "true"} if offer_draw else None,
        )

    def game_action(self, game_id: str, action: str) -> None:
        """abort, resign, claim-victory, draw/yes, draw/no, takeback/no"""
        self._request("POST", f"/api/bot/game/{game_id}/{action}", "action")

    def chat(self, game_id: str, text: str) -> None:
        self._request(
            "POST", f"/api/bot/game/{game_id}/chat", "chat", tries=1, data={"room": "player", "text": text[:140]}
        )

    def export(self, game_id: str) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/game/export/{game_id}",
            "export",
            headers={"Accept": "application/json"},
            params={"clocks": "false", "evals": "false", "opening": "false"},
        ).json()
