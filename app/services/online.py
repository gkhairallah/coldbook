"""Is there an internet connection? Asked before a sync, and again when something in it fails.

Only places a sync talks to anyway are asked, so the check tells nobody anything new. Any answer at all, even an error
page, counts as online; offline means that none of them answered within a few seconds.
"""
from __future__ import annotations

import queue
import threading
import time
from urllib.parse import urlsplit

import httpx

PUBLIC = ("https://mempool.space", "https://api.coinbase.com")  # every sync reads prices from these two
WAIT = 6.0  # seconds for all of them together
MESSAGE = "No internet connection"


def _answers(url: str) -> bool:
    try:
        httpx.head(url, timeout=httpx.Timeout(WAIT - 1, connect=WAIT - 2))
        return True
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        return False


def check(urls: tuple[str, ...] | list[str] = PUBLIC) -> bool:
    """True as soon as one of them answers. Plain threads, because looking up a name without a connection can hang
    for much longer than any timeout given to httpx: one that hangs is left behind."""
    answers: queue.Queue[bool] = queue.Queue()
    urls = list(dict.fromkeys(urls))
    for u in urls:
        threading.Thread(target=lambda u=u: answers.put(_answers(u)), name="online-check", daemon=True).start()
    end = time.monotonic() + WAIT
    for _ in urls:
        try:
            if answers.get(timeout=max(end - time.monotonic(), 0.01)):
                return True
        except queue.Empty:
            break
    return False


def reason(exc: Exception) -> str:
    """Why a source failed, in words: connection errors otherwise read like "[Errno 8] nodename nor servname"."""
    if isinstance(exc, httpx.TransportError):
        try:
            host = urlsplit(str(exc.request.url)).hostname or "the server"
        except RuntimeError:  # raised outside a request
            host = "the server"
        if isinstance(exc, httpx.ConnectError):
            return f"Couldn't connect to {host}"
        if isinstance(exc, httpx.TimeoutException):
            return f"{host} took too long to answer"
        return f"The connection to {host} was lost"
    return (str(exc) or type(exc).__name__)[:200]
