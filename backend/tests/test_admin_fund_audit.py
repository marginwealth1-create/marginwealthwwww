"""Every admin money move into a user's wallet leaves one audit row: who, whom,
how much, which ledger row, the balance before and after, and the Audit Logs
page's Deposit / Withdrawal chips (fund=in / fund=out) find it — a manual Add
Fund under Deposit, a Deduct Fund under Withdrawal, next to the request
approvals."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest_asyncio
from beanie import PydanticObjectId, init_beanie
from bson import Decimal128
from motor.motor_asyncio import AsyncIOMotorClient

from app.api.v1.admin import ledger as admin_ledger
from app.api.v1.admin import payin_out, users
from app.api.v1.admin import settings as admin_settings
from app.core.config import settings
from app.core.database import _document_models
from app.models.audit_log import AuditLog
from app.models.transaction import BankSnapshot, DepositRequest, WalletTransaction, WithdrawalRequest
from app.models.user import User, UserRole, UserStatus
from app.models.wallet import Wallet
from app.schemas.admin.common import (
    ApproveDepositRequest,
    ApproveWithdrawalRequest,
    RejectDepositRequest,
    RejectWithdrawalRequest,
    WalletAdjustRequest,
)


@pytest_asyncio.fixture
async def w(monkeypatch, request):
    client = AsyncIOMotorClient(settings.MONGODB_URL, tz_aware=True)
    db = f"{settings.MONGODB_DB_NAME}_{request.module.__name__.rsplit('.', 1)[-1]}"
    await client.drop_database(db)
    await init_beanie(database=client[db], document_models=_document_models(), skip_indexes=True)

    async def _no_publish(*a, **k):
        return None

    monkeypatch.setattr("app.core.redis_client.publish", _no_publish)
    monkeypatch.setattr("app.services.admin_events.publish_admin_event", _no_publish)
    sa = User(
        user_code="AFA900", email="afa900@example.com", mobile="9351700900", full_name="Ops",
        password_hash="x", role=UserRole.SUPER_ADMIN, status=UserStatus.ACTIVE,
    )
    u = User(
        user_code="AFA001", email="afa001@example.com", mobile="9351700001", full_name="Client",
        password_hash="x", role=UserRole.CLIENT, status=UserStatus.ACTIVE,
    )
    await sa.insert()
    await u.insert()
    await Wallet(user_id=u.id, available_balance=Decimal128("5000")).insert()
    try:
        yield SimpleNamespace(u=u, sa=sa)
    finally:
        await client.drop_database(db)
        client.close()


async def _row(entity_id) -> AuditLog:
    rows = await AuditLog.find({"entity_id": str(entity_id)}).to_list()
    assert len(rows) == 1, rows
    return rows[0]


async def _assert_money_row(row: AuditLog, w, amount: str, txn_type: str) -> None:
    assert row.user_id == w.sa.id and row.target_user_id == w.u.id
    m = row.metadata
    txn = await WalletTransaction.get(PydanticObjectId(m["transaction_id"]))
    assert txn is not None and txn.user_id == w.u.id
    assert Decimal(m["amount"]) == Decimal(amount) == Decimal(str(txn.amount))
    assert m["type"] == txn_type == txn.transaction_type.value
    assert m["narration"] == txn.narration
    assert Decimal(m["balance_before"]) == Decimal(str(txn.balance_before))
    assert Decimal(m["balance_after"]) == Decimal(str(txn.balance_after))
    assert Decimal(m["balance_after"]) - Decimal(m["balance_before"]) == Decimal(amount)


async def _feed(w, fund: str) -> list[dict]:
    out = await admin_settings.list_audit(
        w.sa, involving_user_id=str(w.u.id), actions="APPROVE,REJECT,WALLET_ADJUST",
        fund=fund, page=1, page_size=50,
    )
    return out.data["items"]


async def test_add_and_deduct_fund_each_write_a_full_audit_row(w):
    uid = str(w.u.id)
    add = await users.wallet_adjust(uid, WalletAdjustRequest(amount=1000, narration="cash recd"), w.sa)
    ded = await users.wallet_adjust(uid, WalletAdjustRequest(amount=-300, narration=""), w.sa)
    led = await admin_ledger.manual_entry({"user_id": uid, "amount": 50, "narration": "ledger"}, w.sa, None)

    for resp, amount in ((add, "1000"), (ded, "-300"), (led, "50")):
        row = await _row(resp.data["transaction_id"])
        assert (row.action, row.entity_type) == ("WALLET_ADJUST", "Wallet")
        await _assert_money_row(row, w, amount, "ADJUSTMENT")


async def test_request_approvals_and_rejections_carry_the_money(w):
    bank = BankSnapshot(name="SBI", account_number="1", ifsc="SBIN0000001", holder="Client")
    dep = DepositRequest(user_id=w.u.id, amount=Decimal128("2000"))
    dep_x = DepositRequest(user_id=w.u.id, amount=Decimal128("70"))
    wd = WithdrawalRequest(user_id=w.u.id, amount=Decimal128("400"), bank=bank)
    wd_x = WithdrawalRequest(user_id=w.u.id, amount=Decimal128("90"), bank=bank)
    for r in (dep, dep_x, wd, wd_x):
        await r.insert()

    await payin_out.approve_deposit(str(dep.id), ApproveDepositRequest(), w.sa, None)
    await payin_out.approve_withdrawal(str(wd.id), ApproveWithdrawalRequest(utr_number="UTR1"), w.sa, None)
    await payin_out.reject_deposit(str(dep_x.id), RejectDepositRequest(admin_remark="bad utr"), w.sa, None)
    no_wd = RejectWithdrawalRequest(rejection_reason="kyc")
    await payin_out.reject_withdrawal(str(wd_x.id), no_wd, w.sa, None)

    await _assert_money_row(await _row(dep.id), w, "2000", "DEPOSIT")
    await _assert_money_row(await _row(wd.id), w, "-400", "WITHDRAWAL")
    rej_d, rej_w = await _row(dep_x.id), await _row(wd_x.id)
    assert rej_d.target_user_id == rej_w.target_user_id == w.u.id
    assert (Decimal(rej_d.metadata["amount"]), rej_d.metadata["reason"]) == (Decimal("70"), "bad utr")
    assert (Decimal(rej_w.metadata["amount"]), rej_w.metadata["reason"]) == (Decimal("90"), "kyc")


async def test_the_deposit_and_withdrawal_chips_hold_the_manual_funds(w):
    add = await users.wallet_adjust(str(w.u.id), WalletAdjustRequest(amount=1000, narration=""), w.sa)
    ded = await users.wallet_adjust(str(w.u.id), WalletAdjustRequest(amount=-300, narration=""), w.sa)
    await users.update_credit_limit(str(w.u.id), {"delta": 500}, w.sa, None)  # not cash: in neither chip
    dep = DepositRequest(user_id=w.u.id, amount=Decimal128("2000"))
    wd = WithdrawalRequest(user_id=w.u.id, amount=Decimal128("400"), bank=BankSnapshot(name="SBI"))
    await dep.insert()
    await wd.insert()
    await payin_out.approve_deposit(str(dep.id), ApproveDepositRequest(), w.sa, None)
    await payin_out.approve_withdrawal(str(wd.id), ApproveWithdrawalRequest(), w.sa, None)
    # A row written before this change: signed amount, no balances.
    await AuditLog(
        action="WALLET_ADJUST", entity_type="Wallet", entity_id="old", user_id=w.sa.id,
        target_user_id=w.u.id, metadata={"amount": "-20.0", "type": "ADJUSTMENT"},
    ).insert()

    got_in = {r["entity_id"] for r in await _feed(w, "in")}
    got_out = {r["entity_id"] for r in await _feed(w, "out")}
    assert got_in == {add.data["transaction_id"], str(dep.id)}
    assert got_out == {ded.data["transaction_id"], str(wd.id), "old"}
