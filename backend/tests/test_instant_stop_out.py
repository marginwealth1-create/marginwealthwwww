"""7 Dec, NHMWS8: SILVER26DEC161000CE ×30 bought at the ask 8559.5 with the bid
at 8112.5. Marked at the bid that is −13,410 on a 5,390 balance — 249% the
moment it filled — and the risk loop stopped it out a second later at 262%.

- A MARKET entry already past the user's stop-out as it fills is refused,
  before anything is written.
- An entry across an ordinary spread still fills.
- An exit is never refused, however wide the book.
"""

from __future__ import annotations

import secrets
from decimal import Decimal
from unittest.mock import patch

import pytest
import pytest_asyncio
from beanie import init_beanie
from bson import Decimal128
from motor.motor_asyncio import AsyncIOMotorClient

from app.core.config import settings
from app.core.database import _document_models
from app.core.exceptions import OrderRejectedError
from app.models._base import Exchange, OrderAction, OrderType, ProductType
from app.models.order import InstrumentRef, Order
from app.models.trade import Trade
from app.models.user import User, UserRole, UserStatus
from app.models.wallet import Wallet
from app.services import market_data_service, matching_engine, netting_service

_DB = f"{settings.MONGODB_DB_NAME}_test_instant_stop_out"

SILVER_CE = InstrumentRef(
    token="TISO1",
    symbol="SILVER26DEC161000CE",
    exchange=Exchange.MCX,
    segment="MCX_OPTION",
    lot_size=30,
)
WIDE = {"ltp": 7175.5, "bid": 8112.5, "ask": 8559.5}
TIGHT = {"ltp": 8120.0, "bid": 8112.5, "ask": 8125.0}


@pytest_asyncio.fixture
async def client():
    mongo = AsyncIOMotorClient(settings.MONGODB_URL, tz_aware=True)
    await mongo.drop_database(_DB)
    await init_beanie(database=mongo[_DB], document_models=_document_models(), skip_indexes=True)
    u = User(
        user_code="ISO1",
        email="iso1@example.com",
        mobile="9500099011",
        full_name="ISO1",
        password_hash="x",
        role=UserRole.CLIENT,
        status=UserStatus.ACTIVE,
    )
    await u.insert()
    await Wallet(user_id=u.id, available_balance=Decimal128("5390.50")).insert()

    async def risk(_uid):
        return {"settings": {"stopOutPercent": 75}}

    try:
        with patch.object(netting_service, "get_effective_risk", risk):
            yield u
    finally:
        await mongo.drop_database(_DB)
        mongo.close()


async def _fill(user: User, action: OrderAction, book: dict, mark: str) -> Trade:
    order = Order(
        order_number=f"ISO{secrets.token_hex(6)}",
        user_id=user.id,
        instrument=SILVER_CE,
        action=action,
        order_type=OrderType.MARKET,
        product_type=ProductType.MIS,
        lots=1,
        quantity=30,
        pending_quantity=30,
        placed_by=user.id,
    )
    await order.insert()

    async def quote(_token):
        return book

    with patch.object(market_data_service, "get_quote", quote):
        return await matching_engine.execute_market_order(
            order, cached_ltp=Decimal(str(book["ltp"])), expected_price=Decimal(mark)
        )


async def test_an_entry_past_the_stop_out_as_it_fills_is_refused(client):
    with pytest.raises(OrderRejectedError) as e:
        await _fill(client, OrderAction.BUY, WIDE, "8559.5")
    assert e.value.code == "INSTANT_STOP_OUT"
    assert not await Trade.find_one(Trade.user_id == client.id)


async def test_an_entry_across_an_ordinary_spread_fills(client):
    trade = await _fill(client, OrderAction.BUY, TIGHT, "8125")
    assert Decimal(str(trade.price)) == Decimal("8125")


async def test_an_exit_is_never_refused(client):
    await _fill(client, OrderAction.BUY, TIGHT, "8125")
    trade = await _fill(client, OrderAction.SELL, WIDE, "8112.5")
    assert Decimal(str(trade.price)) == Decimal("8112.5")
