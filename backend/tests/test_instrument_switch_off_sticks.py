"""8 Dec: UK100 / DE40 / JPN225 / HK50 were switched off (the broker never
prices them) and were back on after the next deploy: the boot seed and the
Infoway mirror re-ran upsert_instrument_for_code, which set every existing
row active again. An admin's switch-off now sticks; the row is still healed."""

from __future__ import annotations

import pytest_asyncio
from beanie import init_beanie
from motor.motor_asyncio import AsyncIOMotorClient

from app.core.config import settings
from app.core.database import _document_models
from app.models._base import Exchange, InstrumentType
from app.models.instrument import Instrument
from app.services.infoway_service import _index_codes, upsert_instrument_for_code

_DB = f"{settings.MONGODB_DB_NAME}_test_instrument_switch_off"


@pytest_asyncio.fixture
async def db():
    mongo = AsyncIOMotorClient(settings.MONGODB_URL, tz_aware=True)
    await mongo.drop_database(_DB)
    await init_beanie(database=mongo[_DB], document_models=_document_models(), skip_indexes=True)
    try:
        yield
    finally:
        await mongo.drop_database(_DB)
        mongo.close()


async def test_a_switched_off_instrument_stays_off(db):
    await Instrument(
        token="SPX500", symbol="SPX500", trading_symbol="SPX500", name="old",
        exchange=Exchange.CDS, segment="INDICES", instrument_type=InstrumentType.SPOT,
        lot_size=7, is_active=False, is_tradable=False,
    ).insert()
    await upsert_instrument_for_code("SPX500")
    row = await Instrument.find_one(Instrument.token == "SPX500")
    assert (row.is_active, row.is_tradable) == (False, False)
    assert row.name != "old"  # still healed


def test_the_unpriced_indices_are_not_listed_by_default():
    assert not {"UK100", "DE40", "JPN225", "HK50"} & _index_codes()
