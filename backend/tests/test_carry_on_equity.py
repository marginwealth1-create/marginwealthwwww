"""Carry forward is judged on EQUITY, not the cash balance (operator, 7 Dec:
"Carry forward equity se check karna ... carry need me paisa nahi rahega toh
trade close"). Equity = available + used margin + floating P&L, the Equity
tile; the EOD rollover and the admin's CF Extra Needed read the same one.

Every position here is 10 units of one MCX future averaged at 100, ₹100
margin locked, overnight 1x (need = 10 x the exit-side mark).
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest_asyncio
from beanie import init_beanie
from bson import Decimal128
from motor.motor_asyncio import AsyncIOMotorClient

from app.api.v1.admin import users as users_api
from app.core.config import settings
from app.core.database import _document_models
from app.models._base import Exchange, ProductType
from app.models.notification import Notification, NotificationType
from app.models.order import InstrumentRef
from app.models.position import Position
from app.models.user import User, UserRole, UserStatus
from app.models.wallet import Wallet
from app.services import market_data_service, netting_service, order_service, position_service, wallet_service
from app.utils.time_utils import now_utc

_DB = f"{settings.MONGODB_DB_NAME}_test_carry_on_equity"
FUT = InstrumentRef(
    token="TCE1", symbol="TCEFUT", trading_symbol="TCEFUT", exchange=Exchange.MCX, segment="MCX_FUTURE"
)
FUT2 = FUT.model_copy(update={"token": "TCE3", "symbol": "TCEFUT2", "trading_symbol": "TCEFUT2"})
BTC = InstrumentRef(
    token="TCE2", symbol="TCEBTC", trading_symbol="TCEBTC", exchange=Exchange.CRYPTO, segment="CRYPTO_SPOT"
)
OVERNIGHT_1X = {
    "margin_calc_mode": "times",
    "overnight_leverage": 1,
    "overnight_margin_percentage": 100,
    "selling_overnight": True,
}


@pytest_asyncio.fixture
async def w(monkeypatch):
    client = AsyncIOMotorClient(settings.MONGODB_URL, tz_aware=True)
    await client.drop_database(_DB)
    await init_beanie(database=client[_DB], document_models=_document_models(), skip_indexes=True)
    px: dict[str, Decimal] = {}
    squares: list[tuple] = []

    async def _no_publish(*a, **k):
        return None

    async def _quote(tok):
        return {"bid": px[tok], "ask": px[tok], "ltp": px[tok]}

    async def _ltp(tok):
        return px[tok]

    async def _settings(*a, **k):
        return {"settings": OVERNIGHT_1X}

    async def _place(*, user, payload):  # the square, recorded, not filled
        squares.append((user.user_code, payload["force_quantity"]))

    monkeypatch.setattr("app.core.redis_client.publish", _no_publish)
    monkeypatch.setattr(market_data_service, "get_quote", _quote)
    monkeypatch.setattr(market_data_service, "get_ltp", _ltp)
    monkeypatch.setattr(market_data_service, "get_display_ltp", _ltp)
    monkeypatch.setattr(netting_service, "get_effective_settings", _settings)
    monkeypatch.setattr(order_service, "place_order", _place)
    admin = User(
        user_code="TCE900",
        email="tce900@example.com",
        mobile="9351700900",
        full_name="Ops",
        password_hash="x",
        role=UserRole.SUPER_ADMIN,
        status=UserStatus.ACTIVE,
    )
    await admin.insert()
    try:
        yield SimpleNamespace(px=px, squares=squares, admin=admin)
    finally:
        await client.drop_database(_DB)
        client.close()


async def _client(code: str, available: str, *legs: tuple[InstrumentRef, float, str]) -> User:
    """A client holding `legs` (instrument, signed qty, margin locked), each
    averaged at 100; used margin = their sum, as the fills would leave it."""
    u = User(
        user_code=code,
        email=f"{code.lower()}@example.com",
        mobile="9351700001",
        full_name=code,
        password_hash="x",
        role=UserRole.CLIENT,
        status=UserStatus.ACTIVE,
    )
    await u.insert()
    used = Decimal(0)
    for i, (inst, qty, margin) in enumerate(legs):
        await Position(
            user_id=u.id,
            instrument=inst,
            segment_type=inst.segment,
            product_type=ProductType.MIS,
            quantity=qty,
            avg_price=Decimal128("100"),
            margin_used=Decimal128(margin),
            opened_at=now_utc() - timedelta(minutes=10 - i),
        ).insert()
        used += Decimal(margin)
    await Wallet(
        user_id=u.id, available_balance=Decimal128(available), used_margin=Decimal128(str(used))
    ).insert()
    return u


def test_equity_is_balance_plus_floating_pnl():
    wallet = SimpleNamespace(available_balance=Decimal128("800"), used_margin=Decimal128("3100"))
    assert wallet_service.equity_of(wallet, Decimal("-200")) == Decimal("3700.00")
    assert wallet_service.equity_of(wallet, 0.5) == Decimal("3900.50")  # the admin's float P&L


async def test_the_rollover_carries_what_equity_covers(w):
    # Each also holds a crypto leg (another group, flat) locking ₹3,000:
    # equity counts it, but it stays locked tonight and can't fund the carry.
    profit = await _client("TCEP", "1100", (FUT, 10, "100"), (BTC, 1, "3000"))
    await _client("TCEL", "800", (FUT2, 10, "100"), (BTC, 1, "3000"))
    w.px.update({FUT.token: Decimal(150), FUT2.token: Decimal(80), BTC.token: Decimal(100)})

    # PROFIT at 150: need ₹1,500 > cash ₹1,200 (1,100 + the leg's 100), but
    # floating +₹500 → equity 1,100 + 3,100 + 500 = ₹4,700, funds 4,700 −
    # 3,000 = ₹1,700 ≥ ₹1,500: carries whole, nothing squared.
    wallet = await wallet_service.get_or_create(profit.id)
    fut = await Position.find_one(Position.user_id == profit.id, Position.instrument.token == FUT.token)
    assert await position_service._carry_funds(wallet, {fut.id}) == Decimal("1700.00")
    # LOSS at 80: need ₹800 ≤ cash ₹900, floating −₹200 → equity ₹3,700
    # (would cover a naive 800), funds ₹700: ₹100 short → the leg keeps
    # floor(10 × 700 / 800) = 8, squares 2.
    await position_service.convert_intraday_to_carry({FUT.segment})
    assert w.squares == [("TCEL", 2.0)]
    carried = await Position.get(fut.id)
    assert carried.product_type == ProductType.NRML and carried.quantity == 10


async def test_admin_cf_extra_needed_is_against_equity(w):
    """cf_total_eod is every open leg's overnight margin at its average (10 ×
    100 = ₹1,000 a future, 1 × 100 = ₹100 a crypto leg)."""
    profit = await _client("TCEA", "100", (FUT, 10, "100"), (BTC, 1, "100"))
    short = await _client("TCES", "2000", (FUT, -10, "100"))
    w.px.update({FUT.token: Decimal(150), BTC.token: Decimal(100)})

    # Cash ₹100 vs ₹1,100 need, floating +₹500 → equity 100 + 200 + 500 =
    # ₹800: ₹300 short (was ₹1,000 against the cash).
    stats = (await users_api.live_trade_stats(str(profit.id), w.admin)).data
    assert stats["cf_total_eod"] == 1100 and stats["equity"] == 800
    assert stats["cf_extra_needed"] == 300

    # Short at 220: cash ₹2,000 covers the ₹1,000, but floating −₹1,200 →
    # equity 2,000 + 100 − 1,200 = ₹900: ₹100 short (was ₹0 against the cash).
    w.px[FUT.token] = Decimal(220)
    stats = (await users_api.live_trade_stats(str(short.id), w.admin)).data
    assert stats["equity"] == 900 and stats["cf_extra_needed"] == 100


async def test_low_carry_funds_are_warned_before_and_told_after(w):
    """Same book as above. The pre-close dry run squares and flips nothing and
    warns only the short user (₹800 need vs ₹700 funds); the sweep then tells
    them what it squared."""
    await _client("TCEP", "1100", (FUT, 10, "100"), (BTC, 1, "3000"))
    loss = await _client("TCEL", "800", (FUT2, 10, "100"), (BTC, 1, "3000"))
    w.px.update({FUT.token: Decimal(150), FUT2.token: Decimal(80), BTC.token: Decimal(100)})

    await position_service.convert_intraday_to_carry({FUT.segment}, dry_run=True)
    assert w.squares == []
    legs = await Position.find(Position.instrument.segment == FUT.segment).to_list()
    assert {p.product_type for p in legs} == {ProductType.MIS}
    notes = await Notification.find_all().to_list()
    assert [(n.user_id, n.type) for n in notes] == [(loss.id, NotificationType.MARGIN)]
    assert "₹100.00 short of the ₹800.00" in notes[0].message and "TCEFUT2 × 2." in notes[0].message

    await position_service.convert_intraday_to_carry({FUT.segment})
    told = await Notification.find(Notification.type == NotificationType.SQUAREOFF).to_list()
    assert [(n.user_id, n.message.split(".")[0]) for n in told] == [
        (loss.id, "Squared off: TCEFUT2 × 2 (low margin)")
    ]
