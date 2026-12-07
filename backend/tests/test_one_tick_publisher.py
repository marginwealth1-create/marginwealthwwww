"""26 Nov: 4,915 "redis_publish_pool_exhausted channel=market:tick" warnings,
all from the Zerodha tick handler's raw per-tick publish — and its frames
(no spread; the LTP as both bid and ask when one side of the book was empty)
alternated with the tick loop's on the client, so BUY / SELL flickered to the
LTP on illiquid options. The handler only caches now; market_data_service's
tick_loop is the one publisher."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from app.services import market_data_service as mds
from app.services import zerodha_service
from app.services.zerodha_service import zerodha


async def test_a_raw_tick_is_cached_not_published():
    sent: list = []

    async def publish(channel, payload):
        sent.append(channel)

    tick = {
        "instrument_token": 991215879,
        "last_price": 260.0,
        "depth": {"buy": [{"price": 255.0}], "sell": []},  # one side empty
        "exchange_timestamp": 1,
    }
    try:
        with patch.object(zerodha_service, "publish", publish), patch.object(mds, "_is_feed_leader", True):
            zerodha._handle_parsed_ticks([tick])
            await asyncio.sleep(0)  # let any fire-and-forget publish run
        assert sent == []
        assert zerodha.ticks_by_token[991215879]["ltp"] == 260.0
    finally:
        zerodha.ticks_by_token.pop(991215879, None)
