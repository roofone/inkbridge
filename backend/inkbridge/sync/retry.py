"""Retry transient network/API failures with exponential backoff."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

log = logging.getLogger(__name__)

TRANSIENT_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}


def is_transient(exc: BaseException) -> bool:
    """Network errors, timeouts, rate limits and 5xx are worth retrying; 4xx are not."""
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    for attr in ("status", "status_code"):
        code = getattr(exc, attr, None)
        if isinstance(code, int):
            return code in TRANSIENT_STATUS
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    if isinstance(code, int):
        return code in TRANSIENT_STATUS
    name = type(exc).__name__
    # httpx.TransportError family, requests.ConnectionError/Timeout, notion RequestTimeoutError,
    # anthropic APIConnectionError/APITimeoutError.
    return any(s in name for s in ("Timeout", "Connect", "Transport", "RemoteProtocol"))


def retry[T](
    fn: Callable[[], T],
    attempts: int = 4,
    base_delay: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Callable[[], None] | None = None,
) -> T:
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:
            if i == attempts - 1 or not is_transient(exc):
                raise
            delay = base_delay * 2**i
            log.warning("transient error (%s), retry %d/%d in %.0fs", exc, i + 1, attempts, delay)
            sleep(delay)
            if on_retry:
                on_retry()
    raise AssertionError("unreachable")
