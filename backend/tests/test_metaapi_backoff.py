"""MetaAPI reconnect pacing.

The bug this pins down: the loop LOGGED a 900s backoff and then slept 60,
because the sleep re-capped the value. Retrying a rate-limited
subscribe/synchronize every minute is what kept the account wedged, so the
ladder is now a pure function with a test around it.

    pytest -q backend/tests/test_metaapi_backoff.py
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.services import metaapi_service as ms


@pytest.mark.parametrize(
    ("failures", "expected"),
    [(1, 60), (2, 120), (3, 240), (4, 480), (5, 900), (9, 900)],
)
def test_ladder(failures, expected):
    assert ms.sync_backoff_sec(failures) == expected


def test_ladder_is_capped_at_a_quarter_hour():
    assert ms.sync_backoff_sec(50) == ms._SYNC_BACKOFF_MAX_SEC


def test_the_loop_sleeps_what_it_logged():
    """Guards the exact regression: a `min(..., 60)` on the sleep threw the
    sync ladder away, so the panel said 900 and it retried in 60."""
    src = inspect.getsource(ms.MetaApiFeed._run_loop)
    assert "await asyncio.sleep(delay)" in src
    assert "min(backoff, 60)" not in src


def test_sync_gets_more_time_than_a_connect_stage():
    """This account measured ~190s to synchronize; 60s could never pass."""
    assert ms._SYNC_TIMEOUT_SEC >= 300
    assert ms._SYNC_TIMEOUT_SEC > ms._CONNECT_TIMEOUT_SEC


class _Terminal:
    def __init__(self, at: float | None):
        self.at = at

    def price(self, symbol):
        if not self.at:
            return None
        return {"bid": 1.0, "ask": 1.0, "time": datetime.fromtimestamp(self.at, UTC)}


def test_a_stream_that_stops_ticking_goes_stale():
    """2 Dec: "synchronised", every price frozen at 14:49 for 40+ minutes."""
    now = 1_800_000_000.0
    f = ms.MetaApiFeed()
    f._symbols = ["EURUSD", "XAUUSD"]
    f._connected_at = now - 3600
    f._conn = SimpleNamespace(terminal_state=_Terminal(now - 30))
    assert f._stream_stale_sec(now) is None
    f._conn = SimpleNamespace(terminal_state=_Terminal(now - 2500))
    assert f._stream_stale_sec(now) == 2500
    f._conn = SimpleNamespace(terminal_state=_Terminal(None))  # nothing since connecting
    f._connected_at = now - 60
    assert f._stream_stale_sec(now) is None
    f._connected_at = now - 300
    assert f._stream_stale_sec(now) == 300


def test_a_stale_stream_reconnects_on_the_sync_ladder():
    # The keep-alive raises with "timed out", which _run_loop backs off on.
    assert "timed out" in inspect.getsource(ms.MetaApiFeed._connect_once).split("_stream_stale_sec()")[1]


async def test_symbols_past_24_subscribe_without_waiting_for_a_quote():
    """8 Dec: a 24-symbol ceiling (believed to be MetaAPI's plan cap; it has
    none) left 15 of 39 instruments with no price. A subscribe also waited for
    its first quote, which a shut market never sends."""
    calls: list = []

    class _Conn:
        async def subscribe_to_market_data(self, symbol, **kw):
            calls.append((symbol, kw.get("wait_for_quote", True)))

    f = ms.MetaApiFeed()
    f._index_broker_symbols([f"SYM{i}m" for i in range(30)])
    f._symbols = [f"SYM{i}" for i in range(24)]
    f._conn, f._connected = _Conn(), True
    await f.subscribe(["SYM24", "SYM25"])
    assert calls == [("SYM24m", False), ("SYM25m", False)]
