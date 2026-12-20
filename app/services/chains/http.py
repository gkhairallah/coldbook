"""Small JSON HTTP client shared by the account-based chain adapters: polite pacing, adaptive
slow-down on HTTP 429, and failover between providers (sticks with whichever answers)."""
from __future__ import annotations

import logging
import random
import threading
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)


class RetryableError(Exception):
    pass


class JsonHttp:
    def __init__(self, bases: list[str], min_interval: float = 0.3, timeout: float = 15.0,
                 transport: httpx.BaseTransport | None = None, headers: dict | None = None) -> None:
        self.bases = [b.rstrip("/") for b in bases]
        self.min_interval = min_interval
        self._active = 0
        self._last = 0.0
        self._lock = threading.Lock()
        self.client = httpx.Client(timeout=httpx.Timeout(timeout, connect=5.0), transport=transport,
                                   headers={"User-Agent": "local-portfolio-dashboard/0.2", **(headers or {})})

    def _throttle(self) -> None:
        with self._lock:
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()

    def _once(self, base: str, method: str, path: str, **kw) -> Any:
        self._throttle()
        r = self.client.request(method, f"{base}{path}", **kw)
        if r.status_code == 429:
            self.min_interval = min(max(self.min_interval, 0.5) * 1.6, 5.0)
        if r.status_code == 429 or r.status_code >= 500:
            raise RetryableError(f"HTTP {r.status_code} from {base.split('/')[2]}")
        r.raise_for_status()
        return r.json()

    def request(self, method: str, path: str = "", attempts: int = 6, **kw) -> Any:
        last: Exception | None = None
        for attempt in range(attempts):
            base = self.bases[self._active % len(self.bases)]
            try:
                return self._once(base, method, path, **kw)
            except (RetryableError, httpx.TransportError) as exc:
                last = exc
                if len(self.bases) > 1:
                    self._active += 1
                log.warning("%s failed (%s); attempt %d", base.split("/")[2], exc or type(exc).__name__, attempt + 1)
                time.sleep(0.3 if attempt == 0 else min(0.5 * 2 ** attempt, 15) + random.random())
        assert last is not None
        raise last

    def get(self, path: str, params: dict | None = None, **kw) -> Any:
        return self.request("GET", path, params=params, **kw)

    def rpc(self, method: str, params: list, **kw) -> Any:
        """JSON-RPC 2.0 POST to the base URL. Returns `result`, raises on `error`."""
        data = self.request("POST", "", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, **kw)
        if isinstance(data, dict) and data.get("error"):
            raise RpcError(data["error"])
        return data.get("result") if isinstance(data, dict) else data


class RpcError(Exception):
    def __init__(self, err) -> None:
        self.err = err
        msg = err.get("message") if isinstance(err, dict) else str(err)
        super().__init__(msg)
