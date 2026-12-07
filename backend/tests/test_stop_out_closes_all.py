"""Operator, 7 Dec: "stop-out 75% set hai, 76% gaya toh saare trade close ho
jaye". A stop-out closes every open position at once. Until then positions
whose market was closed, or that had no live price, were skipped and sat
open (U4Z84N's NFO futures after a 17:17 IST stop-out, still open days on).

- A position the sweep marked closes at that mark.
- One it couldn't mark closes at its last price.
- One with no price at all is not sent (the engine refuses an exit with
  none, and the stop-out would re-send it every tick).
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from bson import Decimal128

from app.services import market_data_service, risk_enforcer


def _pos(pid: str, symbol: str, ltp: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=pid,
        instrument=SimpleNamespace(token=f"T{pid}", symbol=symbol, segment="NFO_FUTURE"),
        segment_type="NFO_FUTURE",
        quantity=10,
        avg_price=Decimal128("100"),
        ltp=Decimal128(ltp) if ltp else None,
        unrealized_pnl=Decimal128("0"),
    )


async def test_a_stop_out_closes_every_position():
    sent: list = []

    async def squareoff(_user, p, reason, fill_at=None):
        sent.append((p.instrument.symbol, fill_at))

    async def last_price(token):
        return Decimal("91.5") if token == "T2" else Decimal(0)

    marked = _pos("1", "MCX_LIVE", "88")  # priced by this sweep at 88
    closed_market = _pos("2", "NFO_AFTER_CLOSE", "100")  # last fill 100, last seen 91.5
    unpriced = _pos("3", "NO_PRICE", None)
    with patch.object(risk_enforcer, "_squareoff_position", squareoff), patch.object(
        market_data_service, "get_display_ltp", last_price
    ):
        await risk_enforcer._close_all(
            SimpleNamespace(id="U1"), [marked, closed_market, unpriced], "stop_out_loss_76>=75", {"1"}, {}
        )
    assert sorted(sent) == [("MCX_LIVE", Decimal("88")), ("NFO_AFTER_CLOSE", Decimal("91.5"))]
