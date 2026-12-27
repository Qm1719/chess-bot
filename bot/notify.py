"""Optional Discord / Telegram messages. Never raises, never blocks the caller."""

from __future__ import annotations

import logging
import threading

import requests

from .config import Config

log = logging.getLogger("bot.notify")


def _send(cfg: Config, text: str) -> None:
    try:
        if cfg.discord:
            requests.post(cfg.discord, json={"content": text[:1900]}, timeout=15)
        if all(cfg.telegram):
            token, chat = cfg.telegram
            requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage", data={"chat_id": chat, "text": text[:3500]}, timeout=15
            )
    except requests.RequestException as e:
        # The exception text can contain the secret URL, so log only its type.
        log.warning("notification failed: %s", type(e).__name__)


def notify(cfg: Config, text: str, wait: bool = False) -> None:
    log.info("%s", text.replace("\n", " | "))
    if not cfg.discord and not all(cfg.telegram):
        return
    t = threading.Thread(target=_send, args=(cfg, text), daemon=True)
    t.start()
    if wait:
        t.join(20)
