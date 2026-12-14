"""Position + Holding maintenance.

Called by the matching engine on each fill: updates the user's open Position
(or closes one out), maintains the per-(user,segment,instrument) tracker,
and for CNC trades writes/updates the long-term Holding record.
"""

from __future__ import annotations

from bisect import bisect_left
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from beanie import PydanticObjectId
from bson import Decimal128
from pymongo.errors import DuplicateKeyError

from app.core.exceptions import ConflictError
from app.models._base import OrderAction, ProductType
from app.models.holding import Holding
from app.models.order import InstrumentRef, Order, OrderStatus
from app.models.position import Position, PositionStatus, UserPositionTracker
from app.models.position_settlement import PositionSettlement
from app.models.trade import LIVE_FILL, Trade
from app.services import wallet_service
from app.utils.decimal_utils import (
    ZERO,
    add,
    quantize_basis,
    quantize_money,
    sub,
    to_decimal,
    to_decimal128,
)
from app.utils.time_utils import UTC, is_weekend, now_utc

import logging

logger = logging.getLogger(__name__)


def basis_override(pos: Position, closed_qty: Any, override: Decimal | None) -> Decimal | None:
    """The specific-lot basis a close of `pos` may realize against — None
    means the position average.

    Only a PARTIAL close honours it: the survivors' average is re-derived as
    (avg·Q − basis·q) / (Q − q), so the cycle still books exactly what the
    lots cost. A close that takes the whole position leaves no survivor to
    carry (avg − basis), so it books at the average — exiting the Active
    tab's last lot after an average-price close lost that difference for
    good. A basis that would drive the survivors' average below zero is
    refused too (it was floored at 0 and the money dropped)."""
    if override is None:
        return None
    held = to_decimal(abs(pos.quantity))
    q = to_decimal(closed_qty)
    if q >= held or to_decimal(pos.avg_price) * held < override * q:
        return None
    return override


async def apply_fill(
    *,
    user_id: PydanticObjectId,
    instrument: InstrumentRef,
    segment_type: str,
    action: OrderAction,
    product_type: ProductType,
    quantity: float,
    price: Decimal,
    margin_used: Decimal,
    stop_loss: Decimal | None = None,
    target: Decimal | None = None,
    is_demo: bool = False,
    cost_basis_override: Decimal | None = None,
    _retry: int = 0,
) -> Position:
    """Idempotent-ish: looks up an open position for this instrument+product
    and merges. For opposite-side fills it reduces and may close out."""
    pos = await Position.find_one(
        Position.user_id == user_id,
        Position.instrument.token == instrument.token,  # type: ignore[union-attr]
        Position.product_type == product_type,
        Position.status == PositionStatus.OPEN,
    )

    # Was there nothing open before this fill? Drives the admin trade
    # alert's wording — "opened" vs a later add / reduce on the same row.
    opened_new = pos is None

    signed_qty = quantity if action == OrderAction.BUY else -quantity

    # Capture the prevailing USD/INR rate at the moment of fill — used later
    # to convert P&L on USD-quoted instruments (BTCUSD, EURUSD, …) into INR.
    # ``None`` for instruments already priced in INR.
    from app.services.market_data_service import get_usd_inr_rate, is_usd_quoted_segment

    open_fx_rate = (
        Decimal128(str(round(get_usd_inr_rate(), 4)))
        if is_usd_quoted_segment(segment_type) or is_usd_quoted_segment(instrument.segment)
        else None
    )

    if pos is None:
        pos = Position(
            user_id=user_id,
            instrument=instrument,
            segment_type=segment_type,
            product_type=product_type,
            quantity=signed_qty,
            # Stamp the side at open so the Closed-tab card knows whether
            # the user originally went long or short, even after quantity
            # is reduced to 0 by the closing leg.
            opened_side=action,
            opening_quantity=abs(signed_qty),
            avg_price=Decimal128(str(price)),
            ltp=Decimal128(str(price)),
            margin_used=Decimal128(str(margin_used)),
            stop_loss=Decimal128(str(stop_loss)) if stop_loss is not None else None,
            target=Decimal128(str(target)) if target is not None else None,
            open_usd_inr_rate=open_fx_rate,
            opened_at=now_utc(),
            status=PositionStatus.OPEN,
            is_demo=is_demo,
        )
        try:
            await pos.insert()
        except DuplicateKeyError:
            # RACE: a concurrent fill for the same (user, token, product)
            # created the OPEN position between our find_one above and this
            # insert. The partial-unique index on OPEN positions rejects the
            # second row — this is the root cause of same-stock fragmentation
            # across order types (e.g. a MARKET fill racing a pending LIMIT /
            # SL-M fire in the 1.5 s poller). Retry the whole fill: find_one
            # now sees the winning row and MERGES this leg into it (weighted
            # avg / reduce / flip) instead of leaving two rows with a stale
            # average. Bounded so a pathological repeat can't recurse forever.
            if _retry >= 3:
                raise
            return await apply_fill(
                user_id=user_id,
                instrument=instrument,
                segment_type=segment_type,
                action=action,
                product_type=product_type,
                quantity=quantity,
                price=price,
                margin_used=margin_used,
                stop_loss=stop_loss,
                target=target,
                is_demo=is_demo,
                cost_basis_override=cost_basis_override,
                _retry=_retry + 1,
            )
    else:
        cur_qty = pos.quantity
        new_qty = cur_qty + signed_qty
        cur_avg = to_decimal(pos.avg_price)

        # The position's `margin_used` represents how much wallet margin is
        # currently locked against this position. It must scale with
        # |quantity|, NOT just accumulate on every fill — otherwise SELL
        # legs that close a long add margin on top of the BUY margin instead
        # of releasing it, and the field grows by ~2× per round-trip cycle.
        # We compute the new margin_used below based on what kind of fill
        # this is, then assign it in one place.
        new_margin_used: Decimal | None = None

        # Whether the new order's bracket SL/TP should overwrite what's on
        # the position. Only the SAME-direction paths (fresh re-open after
        # close, same-side pyramid, or the new-direction half of a flip)
        # carry SL/TP that make sense for the surviving position. A
        # closing leg's bracket is for THAT closing trade — applying it
        # to the (still-open) original-direction position puts the SL/TP
        # on the wrong side of avg_price, which the risk-enforcer's
        # self-heal then clears the next tick. That's the
        # "SL/TP set kiya par position se gayab ho gaya" symptom.
        apply_brackets = False
        if cur_qty == 0:
            # Previously closed position being reopened on this fill.
            pos.avg_price = Decimal128(str(price))
            pos.quantity = signed_qty
            # Reopen — reset the recorded opening side to the new direction.
            pos.opened_side = action
            pos.opening_quantity = abs(signed_qty)
            new_margin_used = to_decimal(margin_used)
            apply_brackets = True
        elif (cur_qty > 0 and signed_qty > 0) or (cur_qty < 0 and signed_qty < 0):
            # Same side (pyramiding): weighted avg, ADD the new leg's margin.
            total = to_decimal(abs(cur_qty) + abs(signed_qty))
            pos.avg_price = Decimal128(
                str(quantize_basis((cur_avg * to_decimal(abs(cur_qty)) + price * to_decimal(abs(signed_qty))) / total))
            )
            pos.quantity = new_qty
            pos.opening_quantity = max(float(pos.opening_quantity or 0), abs(new_qty))
            new_margin_used = to_decimal(pos.margin_used) + to_decimal(margin_used)
            apply_brackets = True
        else:
            # Opposite side: realize PnL on the closed portion + release
            # margin proportional to how much of the original was closed.
            closed_qty = min(abs(cur_qty), abs(signed_qty))
            sign = 1 if cur_qty > 0 else -1
            # Specific-lot close (Active-tab per-fill Exit): realize against the
            # tapped fill's entry price, else the position average. Kept in
            # lockstep with matching_engine's raw_realized so Trade.pnl, the
            # wallet PNL move and pos.realized_pnl all agree.
            cost_basis_override = basis_override(pos, closed_qty, cost_basis_override)
            basis = cost_basis_override if cost_basis_override is not None else cur_avg
            realized = (price - basis) * to_decimal(closed_qty) * sign
            pos.realized_pnl = Decimal128(str(quantize_money(to_decimal(pos.realized_pnl) + realized)))
            pos.quantity = new_qty
            if new_qty == 0:
                # Fully closed: all locked margin against this position is freed.
                pos.status = PositionStatus.CLOSED
                pos.closed_at = now_utc()
                if pos.open_usd_inr_rate is not None and pos.close_usd_inr_rate is None:
                    pos.close_usd_inr_rate = Decimal128(str(round(get_usd_inr_rate(), 4)))
                new_margin_used = to_decimal(0)
                # Snapshot the live SL / TP BEFORE we clear them, so the
                # Closed-tab card on the user side can still surface
                # "Trade had SL ₹X, TP ₹Y" — even though the live fields
                # are about to be wiped to keep reopens clean. Operator's
                # 22-May spec: user ko close trade me bhi visible rahe
                # ki SL/TP kitna laga tha.
                if pos.stop_loss is not None and pos.close_stop_loss is None:
                    pos.close_stop_loss = pos.stop_loss
                if pos.target is not None and pos.close_target is None:
                    pos.close_target = pos.target
                # Position is closing — clear any SL/TP that were on it so a
                # later re-open on the same instrument doesn't inherit stale
                # brackets from a long-gone direction. `apply_brackets` stays
                # False; the closing order's own bracket is meaningless here.
                pos.stop_loss = None
                pos.target = None
            elif (cur_qty > 0 and new_qty < 0) or (cur_qty < 0 and new_qty > 0):
                # Flipped sides — the closing leg fully cleared the original
                # direction; whatever of `signed_qty` remained opened a new
                # opposite position. Margin = the portion of the new order
                # margin that backs the remaining qty.
                pos.avg_price = Decimal128(str(price))
                # Flip — record the new active direction so the Closed-tab
                # card (and anyone else reading `opened_side`) reflects the
                # surviving leg, not the one that was just flattened.
                pos.opened_side = action
                pos.opening_quantity = abs(new_qty)
                if open_fx_rate is not None:
                    pos.open_usd_inr_rate = open_fx_rate
                flip_ratio = to_decimal(abs(new_qty)) / to_decimal(abs(signed_qty))
                new_margin_used = to_decimal(margin_used) * flip_ratio
                # Direction flipped — old SL/TP were positioned for the OLD
                # direction (e.g. SL above entry for a SHORT). On the new
                # opposite-side position they'd be on the wrong side of the
                # new avg and self-heal would clear them anyway. Wipe up
                # front so the bracket from THIS order (if any) cleanly
                # replaces them via apply_brackets below.
                pos.stop_loss = None
                pos.target = None
                apply_brackets = True
            else:
                # Partial close on same side: scale the existing margin down
                # to the remaining quantity ratio. (The SELL order itself
                # doesn't add new locked margin — it releases existing.)
                scale = to_decimal(abs(new_qty)) / to_decimal(abs(cur_qty))
                new_margin_used = to_decimal(pos.margin_used) * scale
                # Specific-lot close: we removed a SPECIFIC lot (at its own
                # entry `basis`), not an average-priced slice — so the surviving
                # lots' cost basis must drop by that lot's actual cost, not by
                # the average. remaining_avg = (avg·Q − basis·q) / (Q−q). This
                # keeps total realised over the full close identical to the
                # avg-price method (money conserved) while attributing each
                # close to the lot the user actually picked. avg-price closes
                # (override None) leave the average untouched, as before.
                if cost_basis_override is not None:
                    rem = to_decimal(abs(new_qty))
                    new_basis = (
                        cur_avg * to_decimal(abs(cur_qty))
                        - basis * to_decimal(closed_qty)
                    ) / rem
                    pos.avg_price = Decimal128(str(quantize_basis(new_basis)))
                # apply_brackets stays False — the surviving position is in
                # its original direction with its original avg, so existing
                # SL/TP remain valid (if any). The closing order's bracket
                # was sized for the closing direction and would land on the
                # wrong side if we wrote it onto the surviving position.

        pos.ltp = Decimal128(str(price))
        if new_margin_used is not None:
            # Floor at 0 so accumulated rounding can't drive it negative.
            if new_margin_used < 0:
                new_margin_used = to_decimal(0)
            pos.margin_used = Decimal128(str(quantize_money(new_margin_used)))
        # Carry over SL/TP from the originating Order ONLY on paths where
        # the new order opens / extends exposure in the surviving
        # position's direction (see apply_brackets logic above). Latest
        # bracket wins over the existing one — matches Zerodha's behaviour
        # so the user can update bracket SL/TP by placing a fresh order.
        if apply_brackets:
            if stop_loss is not None:
                pos.stop_loss = Decimal128(str(stop_loss))
            if target is not None:
                pos.target = Decimal128(str(target))
        await pos.save()

    # Tracker — RECOMPUTE from the live Position rows for this
    # (user, instrument) rather than incrementally adjusting by delta_lots.
    # Delta-based updates drift over time (partial fills retried by the
    # network, position flips where signed_qty crosses zero, mid-fill
    # backend restarts, etc.) — symptom: `holding_lots=47` on an
    # instrument with NO open position, which then blocks every future
    # buy/sell because the validator reads stale lots.
    # Recomputing from the authoritative Position docs after each fill
    # turns the tracker into a derived cache that can never drift past
    # one fill. Self-heal job (see periodic reconciler) catches any
    # historical drift.
    await _recompute_tracker(
        user_id=user_id, segment_type=segment_type, token=instrument.token
    )

    # CNC also updates long-term Holding
    if product_type == ProductType.CNC:
        await _apply_holding(
            user_id=user_id,
            instrument=instrument,
            action=action,
            quantity=quantity,
            price=price,
        )

    # Notify admin dashboards — every fill (matching-engine market fill,
    # SL/TP hit, user squareoff, admin force-close) routes through here
    # so one publish at the bottom of `apply_fill` covers all of them.
    # Fire-and-forget; failures are swallowed inside `publish_admin_event`.
    try:
        from app.services.admin_events import publish_admin_event, trade_alert_fields

        # Only for users the admin has explicitly put a watch on — an
        # empty dict otherwise, which is every user by default.
        alert = await trade_alert_fields(
            user_id,
            action=action.value,
            quantity=quantity,
            price=price,
            symbol=instrument.symbol,
            event=(
                "closed"
                if pos.status == PositionStatus.CLOSED
                else "opened" if opened_new else "changed"
            ),
        )
        await publish_admin_event(
            "position_update",
            {
                "event": "fill",
                "user_id": str(user_id),
                "position_id": str(pos.id),
                "status": pos.status.value,
                **alert,
            },
        )
    except Exception:  # pragma: no cover
        pass

    return pos


async def settle_expired_position(
    pos: Position,
    *,
    settlement_price: Decimal | None = None,
    reason: str = "EXPIRY_SETTLED",
) -> str:
    """Force-close ONE open position whose underlying contract has expired.

    Why this exists: ``expiry_cleanup`` unsubscribes an expired contract's
    token from the live feed and marks the instrument inactive — but it
    never closed open positions in that contract. The result was *zombie*
    positions: the risk-enforcer can never price a dead/unsubscribed token,
    so it silently SKIPS SL/TP/stop-out for them every tick
    (``risk_ltp_fetch_failed`` flood), the position sits OPEN forever and
    the user's margin stays locked. This settles the position once at the
    last-known price and releases that margin.

    Unlike ``weekly_settlement`` (which carries the exposure forward by
    re-opening a fresh row), this does NOT re-open — the contract is dead —
    and it DOES release the locked margin.

    Settlement-price selection (never books at 0):
      1. explicit ``settlement_price`` arg, else
      2. live LTP if the token still ticks (first day-after sweep), else
      3. the position's own frozen ``ltp`` (last-good tick before expiry).
    Returns ``"skipped"`` if no usable (>0) price exists so a later run can
    retry; ``"settled"`` on success; ``"failed"`` on error.

    Idempotent at the caller level: operates only on OPEN rows and flips
    status→CLOSED, so a repeat sweep won't double-book.
    """
    import logging as _logging

    from app.core.exceptions import InsufficientFundsError
    from app.models.transaction import TransactionType
    from app.services import market_data_service, wallet_service
    from app.services.market_data_service import (
        get_usd_inr_rate,
        position_is_usd,
    )

    log = _logging.getLogger(__name__)

    if pos.status != PositionStatus.OPEN:
        return "skipped"
    qty_signed = float(pos.quantity or 0)
    if abs(qty_signed) < 1e-9:
        return "skipped"

    token = pos.instrument.token

    # ── Resolve a non-zero settlement price ──────────────────────────
    # A price, not a money amount: forex / metals quote past 2 dp.
    settle = (
        quantize_basis(to_decimal(settlement_price))
        if settlement_price is not None
        else ZERO
    )
    if settle <= ZERO:
        try:
            settle = quantize_basis(to_decimal(await market_data_service.get_ltp(token)))
        except Exception:  # noqa: BLE001
            settle = ZERO
    if settle <= ZERO:
        settle = quantize_basis(to_decimal(pos.ltp))
    if settle <= ZERO:
        # No usable price anywhere — never settle at 0. Leave OPEN so a
        # later run (with an admin-supplied price) can settle it.
        log.info(
            "expiry_settlement_skip_no_price pos=%s token=%s symbol=%s",
            pos.id,
            token,
            pos.instrument.symbol,
        )
        return "skipped"

    # ── Realized P&L — identical formula to matching_engine / weekly ──
    avg = to_decimal(pos.avg_price)
    closed_qty = to_decimal(abs(qty_signed))
    sign = Decimal(1) if qty_signed > 0 else Decimal(-1)
    realized = (settle - avg) * closed_qty * sign
    # Position.realized_pnl keeps the instrument's NATIVE currency (the close
    # rate stamped below converts it); only the wallet moves in rupees.
    realized_native = quantize_money(realized)

    is_usd = position_is_usd(pos)
    fx_rate: Decimal | None = None
    if is_usd:
        fx_rate = to_decimal(round(get_usd_inr_rate(), 4))
        realized = realized * fx_rate
    realized = quantize_money(realized)

    try:
        # 1) Release the full margin locked against this (now-dead) position.
        margin = to_decimal(pos.margin_used)
        if margin > ZERO:
            await wallet_service.release_margin(pos.user_id, margin)

        # 2) Book realized P&L. Losses past available balance fall back to
        #    force_debit → settlement_outstanding (same as the stop-out path);
        #    this is a forced close so it must complete.
        if realized != ZERO:
            narration = (
                f"Expiry settlement: {'profit' if realized > 0 else 'loss'} "
                f"on {pos.instrument.symbol}"
            )
            try:
                await wallet_service.adjust(
                    pos.user_id,
                    realized,
                    transaction_type=TransactionType.PNL,
                    narration=narration,
                    reference_type="EXPIRY_SETTLEMENT",
                    reference_id=str(pos.id),
                )
            except InsufficientFundsError:
                if realized < ZERO:
                    await wallet_service.force_debit(
                        pos.user_id,
                        -realized,
                        transaction_type=TransactionType.PNL,
                        narration=f"{narration} (shortfall booked to outstanding)",
                        reference_type="EXPIRY_SETTLEMENT",
                        reference_id=str(pos.id),
                    )
                else:
                    raise

        # 3) Close the position for good (no re-open — contract is dead).
        now = now_utc()
        pos.status = PositionStatus.CLOSED
        pos.closed_at = now
        pos.close_reason = reason
        pos.ltp = Decimal128(str(settle))
        pos.realized_pnl = Decimal128(
            str(quantize_money(to_decimal(pos.realized_pnl) + realized_native))
        )
        pos.unrealized_pnl = Decimal128("0")
        # quantity stays: the units this settlement closed (as a weekly
        # settlement leaves it). Zeroed, every reader fell back to the peak
        # opening_quantity and settled units already sold.
        pos.margin_used = Decimal128("0")
        if (
            is_usd
            and fx_rate is not None
            and pos.open_usd_inr_rate is not None
            and pos.close_usd_inr_rate is None
        ):
            pos.close_usd_inr_rate = Decimal128(str(fx_rate))
        if pos.stop_loss is not None and pos.close_stop_loss is None:
            pos.close_stop_loss = pos.stop_loss
        if pos.target is not None and pos.close_target is None:
            pos.close_target = pos.target
        pos.stop_loss = None
        pos.target = None
        await pos.save()

        # 4) Tracker recompute — drift-immune (old OPEN row is now CLOSED).
        try:
            await _recompute_tracker(
                user_id=pos.user_id,
                segment_type=pos.segment_type,
                token=token,
            )
        except Exception:  # noqa: BLE001
            log.exception("expiry_settlement_tracker_recompute_failed pos=%s", pos.id)

        # 5) Best-effort UI refresh — never fail the settlement on Redis.
        try:
            from app.core.redis_client import publish

            await publish(
                f"user:{pos.user_id}:positions",
                {"type": "positions", "payload": {"reason": "expiry_settlement"}},
            )
        except Exception:  # noqa: BLE001
            pass

        log.info(
            "expiry_settlement_settled",
            extra={
                "user_id": str(pos.user_id),
                "position_id": str(pos.id),
                "symbol": pos.instrument.symbol,
                "settle_price": str(settle),
                "realized_pnl": str(realized),
                "margin_released": str(margin),
            },
        )
        return "settled"
    except Exception:  # noqa: BLE001
        log.exception(
            "expiry_settlement_failed pos=%s user=%s symbol=%s",
            pos.id,
            pos.user_id,
            pos.instrument.symbol,
        )
        return "failed"


async def _recompute_tracker(
    *,
    user_id: PydanticObjectId,
    segment_type: str,
    token: str,
) -> None:
    """Source-of-truth tracker rebuild.

    Sums the open `Position` rows for this (user, instrument) and writes
    the result into `UserPositionTracker`. Replaces the older
    `_bump_tracker` delta-increment path which drifted whenever a fill
    retry / position flip / mid-flow restart skewed the running counter
    (production symptom: BTCUSD `holding_lots=47` with zero open
    positions, blocking every subsequent order via the validator's
    holding-limit check).

    Idempotent — running it twice with the same DB state produces the
    same tracker row.
    """
    open_positions = await Position.find(
        Position.user_id == user_id,
        Position.instrument.token == token,  # type: ignore[union-attr]
        Position.status == PositionStatus.OPEN,
    ).to_list()

    intraday_lots = 0.0
    holding_lots = 0.0
    margin_blocked: Decimal = ZERO

    for p in open_positions:
        # Lot size 0 / missing on legacy rows → treat as 1 so |qty| ÷ 1
        # = qty (matches the pre-fix behaviour for those rows).
        lot_size = max(1, int(p.instrument.lot_size or 1))
        lots = abs(float(p.quantity or 0)) / lot_size
        if p.product_type == ProductType.MIS:
            intraday_lots += lots
        else:
            holding_lots += lots
        margin_blocked = add(margin_blocked, to_decimal(p.margin_used or 0))

    t = await UserPositionTracker.find_one(
        UserPositionTracker.user_id == user_id,
        UserPositionTracker.segment_type == segment_type,
        UserPositionTracker.instrument_token == token,
    )
    if t is None:
        t = UserPositionTracker(
            user_id=user_id, segment_type=segment_type, instrument_token=token
        )
    t.intraday_lots = intraday_lots
    t.holding_lots = holding_lots
    t.total_lots = intraday_lots + holding_lots
    t.margin_blocked = to_decimal128(margin_blocked)
    await t.save()


async def reconcile_all_trackers() -> dict[str, int]:
    """Platform-wide tracker reconciliation. Walks every tracker row in
    the system and rebuilds it from the live Position docs.

    Cheap because the unique index on `user_position_tracker` is
    (user_id, segment_type, instrument_token) — each recompute is one
    indexed Position query. On a system with N users and avg M tracker
    rows per user, total work is O(N·M) but each unit is sub-millisecond.

    Designed to be called by a slow background loop (15-30 min cadence)
    so any drift introduced by a bug or unexpected restart self-heals
    without operator intervention. Returns a summary the loop logs.
    """
    import logging

    log = logging.getLogger(__name__)
    trackers = await UserPositionTracker.find_all().to_list()
    scanned = 0
    repaired = 0
    deleted = 0
    for t in trackers:
        scanned += 1
        before = (t.intraday_lots, t.holding_lots)
        try:
            await _recompute_tracker(
                user_id=t.user_id,
                segment_type=t.segment_type,
                token=t.instrument_token,
            )
        except Exception:
            log.warning(
                "tracker_reconcile_failed user=%s token=%s",
                t.user_id,
                t.instrument_token,
                exc_info=True,
            )
            continue
        fresh = await UserPositionTracker.find_one(
            UserPositionTracker.user_id == t.user_id,
            UserPositionTracker.segment_type == t.segment_type,
            UserPositionTracker.instrument_token == t.instrument_token,
        )
        if fresh is None:
            continue
        if (fresh.intraday_lots, fresh.holding_lots) != before:
            repaired += 1
        if (
            fresh.intraday_lots == 0
            and fresh.holding_lots == 0
            and to_decimal(fresh.margin_blocked or 0) == ZERO
        ):
            still_open = await Position.find_one(
                Position.user_id == t.user_id,
                Position.instrument.token == fresh.instrument_token,  # type: ignore[union-attr]
                Position.status == PositionStatus.OPEN,
            )
            if still_open is None:
                await fresh.delete()
                deleted += 1
    if repaired or deleted:
        log.info(
            "tracker_reconcile scanned=%s repaired=%s deleted=%s",
            scanned,
            repaired,
            deleted,
        )
    return {"scanned": scanned, "repaired": repaired, "deleted": deleted}


_tracker_loop_stop = False


def stop_tracker_reconcile_loop() -> None:
    global _tracker_loop_stop
    _tracker_loop_stop = True


async def tracker_reconcile_loop(interval_sec: float = 900.0) -> None:
    """Background self-heal — recomputes every tracker row from positions
    every `interval_sec` (default 15 min). Catches any historical drift
    that would otherwise block users via the order validator's
    holding/intraday limit checks.

    Safe to run alongside live fills: `_recompute_tracker` is idempotent
    and races resolve to the latest Position state on its next pass.
    """
    import asyncio as _asyncio
    import logging

    log = logging.getLogger(__name__)
    log.info("tracker_reconcile_loop starting interval_sec=%s", interval_sec)
    # Initial 60-second delay so we don't fight boot-time tasks for the
    # connection pool.
    try:
        await _asyncio.sleep(60.0)
    except Exception:
        return
    while not _tracker_loop_stop:
        try:
            await reconcile_all_trackers()
            # Wallet used_margin reconcile runs alongside the tracker
            # reconcile so any drift introduced by an unexpected
            # restart / admin hard-delete / partial-close math
            # mismatch heals automatically within one cycle.
            try:
                from app.services import wallet_service as _ws

                await _ws.reconcile_all_used_margins()
            except Exception:
                log.warning(
                    "wallet_used_margin_reconcile_iteration_failed",
                    exc_info=True,
                )
        except Exception:
            log.warning("tracker_reconcile_loop_iteration_failed", exc_info=True)
        try:
            await _asyncio.sleep(interval_sec)
        except Exception:
            break


async def reconcile_trackers_for_user(user_id: PydanticObjectId) -> dict[str, int]:
    """Walk every tracker row this user owns and recompute it from the
    live Position docs. Returns a small summary so an admin endpoint /
    cron can log what was repaired.

    Two passes:
      1. Recompute existing tracker rows.
      2. Delete tracker rows that aren't referenced by any open position
         AND now show all-zeros — they're harmless but clutter the
         collection. We only delete the all-zero, no-position case to
         avoid racing with an in-flight fill that's just about to
         create the position.
    """
    trackers = await UserPositionTracker.find(
        UserPositionTracker.user_id == user_id
    ).to_list()
    repaired = 0
    deleted = 0
    for t in trackers:
        before = (t.intraday_lots, t.holding_lots)
        await _recompute_tracker(
            user_id=user_id, segment_type=t.segment_type, token=t.instrument_token
        )
        # Re-read (the helper may have flipped fields)
        fresh = await UserPositionTracker.find_one(
            UserPositionTracker.user_id == user_id,
            UserPositionTracker.segment_type == t.segment_type,
            UserPositionTracker.instrument_token == t.instrument_token,
        )
        if fresh is None:
            continue
        if (fresh.intraday_lots, fresh.holding_lots) != before:
            repaired += 1
        if (
            fresh.intraday_lots == 0
            and fresh.holding_lots == 0
            and to_decimal(fresh.margin_blocked or 0) == ZERO
        ):
            still_open = await Position.find_one(
                Position.user_id == user_id,
                Position.instrument.token == fresh.instrument_token,  # type: ignore[union-attr]
                Position.status == PositionStatus.OPEN,
            )
            if still_open is None:
                await fresh.delete()
                deleted += 1
    return {"scanned": len(trackers), "repaired": repaired, "deleted": deleted}


async def _apply_holding(
    *,
    user_id: PydanticObjectId,
    instrument: InstrumentRef,
    action: OrderAction,
    quantity: float,
    price: Decimal,
) -> None:
    h = await Holding.find_one(
        Holding.user_id == user_id, Holding.instrument.token == instrument.token  # type: ignore[union-attr]
    )
    qty_dec = to_decimal(quantity)
    if h is None:
        if action == OrderAction.BUY:
            h = Holding(
                user_id=user_id,
                instrument=instrument,
                quantity=quantity,
                avg_price=Decimal128(str(price)),
                ltp=Decimal128(str(price)),
                invested_value=Decimal128(str(quantize_money(price * qty_dec))),
                current_value=Decimal128(str(quantize_money(price * qty_dec))),
            )
            await h.insert()
        return

    if action == OrderAction.BUY:
        new_qty = h.quantity + quantity
        denom = to_decimal(max(1.0, new_qty))
        new_avg = quantize_basis(
            (to_decimal(h.avg_price) * to_decimal(h.quantity) + price * qty_dec) / denom
        )
        h.quantity = new_qty
        h.avg_price = Decimal128(str(new_avg))
    else:
        # SELL — reduce
        h.quantity = max(0.0, h.quantity - quantity)

    h.ltp = Decimal128(str(price))
    h.invested_value = Decimal128(
        str(quantize_money(to_decimal(h.avg_price) * to_decimal(h.quantity)))
    )
    h.current_value = Decimal128(
        str(quantize_money(to_decimal(h.ltp) * to_decimal(h.quantity)))
    )
    pnl = sub(h.current_value, h.invested_value)
    h.pnl = Decimal128(str(pnl))
    invested = to_decimal(h.invested_value)
    h.pnl_percentage = float((pnl / invested) * 100) if invested > ZERO else 0.0
    if h.quantity == 0:
        await h.delete()
    else:
        await h.save()


async def list_open(user_id: str | PydanticObjectId) -> list[Position]:
    # Newest-opened position FIRST so the just-entered trade lands at
    # the top of the user's Positions tab instead of the bottom.
    # User-flagged: "abhi latest position last me ja raha hai, turat
    # vale ko sabse upar rakho aur jo sabse pehle liya hoga ve last
    # me jaye". Sorting on the server (rather than re-sorting in the
    # frontend on every render) also keeps the active-trades drilldown
    # consistent with the row order shown above it.
    return await (
        Position.find(
            Position.user_id == PydanticObjectId(user_id),
            Position.status == PositionStatus.OPEN,
        )
        .sort("-opened_at")
        .to_list()
    )


async def list_closed_today(user_id: str | PydanticObjectId) -> list[Position]:
    """Closed positions blotter — returns the most recent 200 closes,
    newest first. Previously filtered by `closed_at >= IST midnight`
    which silently hid positions closed yesterday or earlier, so the
    Closed tab rendered empty for traders who hadn't closed anything
    today. We keep the legacy name to avoid touching every caller,
    but the implementation is now date-agnostic.

    A trader who actively wants only "today" already has the dashboard
    Today's P&L cards + the realized window on /reports/pnl, so
    surfacing ALL closes here is the more useful default.
    """
    return await (
        Position.find(
            Position.user_id == PydanticObjectId(user_id),
            Position.status == PositionStatus.CLOSED,
        )
        .sort("-closed_at")
        .limit(200)
        .to_list()
    )


async def list_closed_trade_events(
    user_id: str | PydanticObjectId,
    *,
    limit: int = 200,
) -> list[dict]:
    """Per-close blotter rows reconstructed from the trade tape.

    The Closed tab used to list CLOSED *positions* only, so a PARTIAL
    close (sell 2 of 5 lots) never showed — the position stayed OPEN and
    only surfaced once it hit qty 0. This walks the user's trades in
    chronological order, mirroring ``apply_fill``'s avg / pyramid / flip
    accounting, and emits ONE event per closing fill (partial OR full).

    The money numbers (realized P&L, brokerage) are taken DIRECTLY from
    the stored ``Trade.pnl_inr`` / ``total_charges`` so they stay frozen
    exactly as booked at fill time — we never recompute P&L here. The
    FIFO walk is only used to recover each close's entry ``avg_price`` and
    the lifecycle ``opened_at`` for display.

    Returns newest-first, capped at ``limit``. Each element is a
    self-contained dict the API layer formats into its row shape.
    """
    from app.models.trade import Trade

    # Fetch the most-recent 3 000 trades (newest-first) then reverse for the
    # chronological FIFO walk below. 3 000 covers ~200 closed events even for
    # heavy traders (avg 5–15 fills per lifecycle). Loading the entire tape is
    # O(T) and blocks for 1–2 s on accounts with 10 000+ trades.
    trades = await (
        Trade.find(Trade.user_id == PydanticObjectId(user_id))
        .sort("-executed_at")
        .limit(3000)
        .to_list()
    )
    trades.reverse()  # chronological order for FIFO walk
    if not trades:
        return []

    # Per (token, product_type) running lifecycle state.
    state: dict[tuple[str, str], dict[str, Any]] = {}
    events: list[dict] = []

    def _trade_charge(tr: Any) -> float:
        """Total brokerage stamped on a trade (close + other charges),
        falling back to the raw brokerage field for very old rows."""
        try:
            return float(
                str(getattr(tr, "total_charges", None) or getattr(tr, "brokerage", None) or 0)
            )
        except (TypeError, ValueError):
            return 0.0

    for t in trades:
        key = (t.instrument.token, t.product_type.value)
        qty = abs(float(t.quantity))
        if qty <= 0:
            continue
        price = float(str(t.price))
        signed = qty if t.action == OrderAction.BUY else -qty
        st = state.get(key)

        if st is None or abs(st["qty"]) < 1e-9:
            # Fresh open (or re-open on a flat lifecycle).
            state[key] = {
                "qty": signed,
                "avg": price,
                "opened_at": t.executed_at,
                # Opening-leg brokerage pool — accumulated on open / pyramid
                # fills and allocated proportionally to each closing fill so
                # the user's Closed-tab P&L nets the FULL lifecycle brokerage
                # (open + close), matching the admin Positions view exactly.
                "open_brk": _trade_charge(t),
                "open_qty": qty,
            }
            continue

        cur = st["qty"]
        same_side = (cur > 0 and signed > 0) or (cur < 0 and signed < 0)
        if same_side:
            # Pyramiding — weighted-average the entry, keep opened_at.
            denom = abs(cur) + abs(signed)
            st["avg"] = (
                (st["avg"] * abs(cur) + price * abs(signed)) / denom
                if denom
                else price
            )
            st["qty"] = cur + signed
            st["open_brk"] = float(st.get("open_brk", 0.0)) + _trade_charge(t)
            st["open_qty"] = float(st.get("open_qty", abs(cur))) + qty
            continue

        # Opposite side → this fill closes (this trade carries pnl_inr for
        # exactly the closed portion).
        closed_qty = min(abs(cur), qty)
        # Allocate a proportional slice of the still-unconsumed opening
        # brokerage to THIS closing fill. Summed across every closing fill
        # of a fully-closed lifecycle this equals the total opening
        # brokerage, so user_net = gross − (open + close brokerage) ==
        # admin Net P&L. Partial closes carry only their pro-rata slice.
        open_qty_pool = float(st.get("open_qty", abs(cur))) or abs(cur)
        open_brk_pool = float(st.get("open_brk", 0.0))
        open_brk_alloc = (
            open_brk_pool * (closed_qty / open_qty_pool) if open_qty_pool > 0 else 0.0
        )
        events.append(
            {
                "trade": t,
                "entry_avg": st["avg"],
                "opened_at": st["opened_at"],
                "closed_qty": closed_qty,
                "close_price": price,
                # Direction the user originally held (BUY = long, SELL = short).
                "opened_side": OrderAction.BUY.value if cur > 0 else OrderAction.SELL.value,
                # Pro-rata opening-leg brokerage for the closed quantity.
                "open_brokerage_alloc": open_brk_alloc,
            }
        )
        # Drain the consumed slice from the opening pool.
        st["open_brk"] = max(0.0, open_brk_pool - open_brk_alloc)
        st["open_qty"] = max(0.0, open_qty_pool - closed_qty)
        new_qty = cur + signed
        if abs(new_qty) < 1e-9:
            st["qty"] = 0.0
        elif (cur > 0) != (new_qty > 0):
            # Flipped — leftover opens a fresh opposite-direction lifecycle.
            # The flip fill's brokerage was booked as a CLOSE charge above,
            # so the new leg starts with an empty opening-brokerage pool.
            st["qty"] = new_qty
            st["avg"] = price
            st["opened_at"] = t.executed_at
            st["open_brk"] = 0.0
            st["open_qty"] = abs(new_qty)
        else:
            # Partial close — surviving leg keeps its avg + opened_at.
            st["qty"] = new_qty

    events.reverse()  # newest-first
    return events[:limit]


async def position_fills_query(p: Position) -> dict[str, Any]:
    """The fills that are `p`'s — each fill has ONE owner (`own_fills`), the
    one its Positions row bills — taken-back ones included, so a delete also
    reaches the closes a reopen undid; a reader rebuilding the book splices
    LIVE_FILL."""
    return {"_id": {"$in": [t.id for t in (await own_fills([p], live=False))[p.id]]}}


def in_reopen_gap(p: Position, ts: datetime) -> bool:
    return any(lo < ts < hi for lo, hi in p.reopen_gaps or [])


_OWN_SLACK = timedelta(seconds=5)


def _own_rank(p: Position, t: Trade) -> tuple[bool, bool, timedelta, float] | None:
    """How strongly `p` claims fill `t` (lower wins); None when it can't."""
    carried = t.product_type == ProductType.MIS and p.product_type in (ProductType.NRML, ProductType.CNC)
    if (p.product_type != t.product_type and not carried) or in_reopen_gap(p, t.executed_at):
        return None
    at, zero = t.executed_at, timedelta(0)
    off = max(p.opened_at - at if p.opened_at else zero, at - p.closed_at if p.closed_at else zero, zero)
    if off > _OWN_SLACK:
        return None
    newest = -p.opened_at.timestamp() if p.opened_at else float("inf")
    return (off > timedelta(seconds=1), carried, off, newest)


async def own_fills(rows: list[Position], *, live: bool = True) -> dict[Any, list[Trade]]:
    """Each live fill on the rows' (user, token) books, given to exactly ONE
    position — the one that held the book when it executed — so overlapping
    same-token positions (a scalper's re-entry, a reopened row, a carried
    NRML row beside MIS round trips) never bill a fill twice. Every position
    of the book competes, the closed neighbours a page doesn't list included.
    Of the spans (less reopen gaps) within 5 s of the fill: inside one (to
    1 s — the engine stamps the Trade just before apply_fill stamps the
    Position) beats the slack; the fill's own product beats a carried
    NRML / CNC row opened as MIS (the rollover flips only the doc); then the
    nearer span, then the newer position. {row id: its fills, oldest first}.
    `live=False` hands out the fills a delete / reopen took back as well."""
    # ponytail: time spans, not ownership — a Trade carries no position id; a
    # link stamped by apply_fill would make this exact. Re-entries < 1 s
    # apart can swap a fill between two of the client's rows (never twice).
    if not rows:
        return {}
    book: dict[str, Any] = {
        "user_id": {"$in": list({r.user_id for r in rows})},
        "instrument.token": {"$in": list({r.instrument.token for r in rows})},
    }
    opens = [r.opened_at for r in rows if r.opened_at]
    ends = [r.closed_at for r in rows if r.closed_at]
    fill_q: dict[str, Any] = {**book, **(LIVE_FILL if live else {})}
    pos_q = dict(book)
    if len(opens) == len(rows):  # else a row's start is unknown: the whole book
        fill_q["executed_at"] = {"$gte": min(opens) - _OWN_SLACK}
        # a neighbour closed up to 5 s before the first fill still competes
        pos_q["$or"] = [{"closed_at": None}, {"closed_at": {"$gte": min(opens) - 2 * _OWN_SLACK}}]
    if len(ends) == len(rows):  # all closed: nothing after the last close counts
        fill_q.setdefault("executed_at", {})["$lte"] = max(ends) + _OWN_SLACK
        pos_q["opened_at"] = {"$lte": max(ends) + 2 * _OWN_SLACK}
    held = {p.id: p for p in await Position.find(pos_q).to_list()} | {r.id: r for r in rows}
    books: dict[tuple[Any, str], list[Position]] = {}
    for p in sorted(held.values(), key=lambda p: (p.opened_at is not None, p.opened_at)):
        books.setdefault((p.user_id, p.instrument.token), []).append(p)
    fills: dict[tuple[Any, str], list[Trade]] = {}
    for t in await Trade.find(fill_q).sort("+executed_at").to_list():
        fills.setdefault((t.user_id, t.instrument.token), []).append(t)

    owned: dict[Any, list[Trade]] = {}
    for key, ts in fills.items():  # one sweep per book: positions join as they open
        ps, i, near = books.get(key, []), 0, []
        for t in ts:
            while i < len(ps) and ((o := ps[i].opened_at) is None or o - _OWN_SLACK <= t.executed_at):
                near.append(ps[i])
                i += 1
            near = [p for p in near if p.closed_at is None or p.closed_at + _OWN_SLACK >= t.executed_at]
            ranked = [(r, n) for n, p in enumerate(near) if (r := _own_rank(p, t)) is not None]
            if ranked:
                owned.setdefault(near[min(ranked)[1]].id, []).append(t)
    return {r.id: owned.get(r.id, []) for r in rows}


_QTY = Decimal("1e-8")
_OPEN_ORDER = [OrderStatus.OPEN.value, OrderStatus.PENDING.value, OrderStatus.PARTIAL.value]


def _restate(t: Any, qty: Decimal, price: Decimal) -> None:
    """Fill `t` as `qty` @ `price`; its value and net amount follow."""
    t.quantity = float(qty)
    t.price = Decimal128(str(quantize_basis(price)))
    t.value = to_decimal128(price * qty)
    chg = to_decimal(t.total_charges)
    t.net_amount = to_decimal128(to_decimal(t.value) + (chg if t.action == OrderAction.SELL else -chg))


def _shifted(v: Any, by: Decimal) -> Decimal128:
    return Decimal128(str(quantize_basis(to_decimal(v) + by)))


async def _split_off_consumed(t: Any, keep: Decimal) -> None:
    """Cut the units of fill `t` that closes already took into a fill of their
    own, so the statement rows that billed them keep their price and charge
    share. It lands 1 ms earlier so FIFO still takes it first; `t` keeps its id
    (a per-fill SL/TP points at it), the `keep` units and the rest of the
    charges."""
    from app.services.matching_engine import _trade_number  # imports this module

    total = abs(to_decimal(t.quantity))
    used = total - keep
    piece = Trade(**t.model_dump(exclude={"id", "revision_id"}))
    piece.trade_number = _trade_number()
    piece.executed_at = t.executed_at - timedelta(milliseconds=1)
    for f in ("brokerage", "total_charges"):
        share = quantize_money(to_decimal(getattr(t, f)) * used / total)
        setattr(piece, f, to_decimal128(share))
        setattr(t, f, to_decimal128(to_decimal(getattr(t, f)) - share))
    _restate(piece, used, to_decimal(t.price))
    _restate(t, keep, to_decimal(t.price))
    await piece.insert()


async def _orders_follow_fills(added: dict[Any, Decimal]) -> None:
    """Each order's size moves by the units `added` to its fills, and its
    average price follows them."""
    for oid, more in added.items():
        o = await Order.get(oid)
        fills = await Trade.find(Trade.order_id == oid).to_list()
        units = sum((abs(to_decimal(f.quantity)) for f in fills), ZERO)
        if o is None or units <= 0:
            continue
        if more and o.filled_quantity:
            r = (to_decimal(o.filled_quantity) + more) / to_decimal(o.filled_quantity)
            o.quantity = float(to_decimal(o.quantity) + more)
            o.filled_quantity = float(to_decimal(o.filled_quantity) + more)
            o.lots = float(to_decimal(o.lots) * r)
            o.margin_blocked = to_decimal128(to_decimal(o.margin_blocked) * r)
        value = sum((to_decimal(f.price) * abs(to_decimal(f.quantity)) for f in fills), ZERO)
        o.average_price = Decimal128(str(quantize_basis(value / units)))
        await o.save()


async def resync_position_fills(old: Position, new: Position) -> Decimal:
    """Carry an admin edit (`old` → `new`, not yet saved) onto the fills that
    every report is rebuilt from, so the statement says what the wallet does.
    Returns the rupees the wallet must move (0 for an OPEN position).

    OPEN — a quantity and/or entry-price edit reaches the lots the FIFO walk
    still holds for the position: each is scaled by new/old units (a pyramid
    keeps its ratio) and shifted by one amount (spacing kept) so they cost
    what they did + new avg × new qty − old avg × old qty.
    Units closes already took are cut off first and keep their price, so a
    statement already sent does not move; closing fills are never touched.
    opening_quantity moves with the units. When the walk holds none of the
    position's units as lots (a reopen whose undone closes still drained them
    — the re-close then bills off its own stamp —, a reversal's leg, a weekly
    re-seed) the fills are left as they are.

    CLOSED — every live close of the cycle is re-booked at its OWN close
    price and fx: pnl_inr moves by sign × (Δclose − Δavg) × units × fx, and
    the opening lots shift by Δavg (a specific-lot or pyramid history keeps its
    shape). A close price can only be set when the cycle has exactly one
    close (ConflictError otherwise, or when no close is found)."""
    side = old.opened_side or (OrderAction.BUY if old.quantity >= 0 else OrderAction.SELL)
    d_avg = to_decimal(new.avg_price) - to_decimal(old.avg_price)
    if new.status == PositionStatus.OPEN:
        await _resync_open_lots(old, new, side, d_avg)
        return ZERO
    return await _rebook_closed(old, new, side, d_avg)


async def _resync_open_lots(old: Position, new: Position, side: OrderAction, d_avg: Decimal) -> None:
    dq = abs(new.quantity) - abs(old.quantity)
    if dq:
        new.opening_quantity = float(old.opening_quantity or abs(old.quantity)) + dq
    if not dq and not d_avg:
        return
    mine = {
        t.id: t
        for t in await Trade.find(
            {**await position_fills_query(old), "action": side.value, "pnl_inr": None, **LIVE_FILL}
        ).to_list()
    }
    lots: list[dict[str, Any]] = []
    await list_closed_trade_events_fifo(old.user_id, limit=0, lots=lots)
    held = [(mine[f["tid"]], to_decimal(round(f["qty"], 8))) for f in lots if f.get("tid") in mine]
    units = sum((u for _, u in held), ZERO)
    if not held or abs(units - to_decimal(abs(old.quantity))) > _QTY:
        logger.warning(
            "position_fills_not_resynced",
            extra={"pos_id": str(old.id), "lot_units": str(units), "qty": old.quantity},
        )
        return
    k = to_decimal(abs(new.quantity)) / units
    # The held lots can cost more or less than avg × qty: an average-priced
    # partial close booked against the average while FIFO took a front lot.
    # That difference carries over unscaled, so the lots end up costing
    # held + new_avg·new_qty − old_avg·old_qty and the fills still net to
    # what the wallet booked.
    held_avg = sum((to_decimal(t.price) * u for t, u in held), ZERO) / units
    shift = d_avg - (held_avg - to_decimal(old.avg_price)) * to_decimal(dq) / to_decimal(abs(new.quantity))
    left = to_decimal(abs(new.quantity))
    added: dict[Any, Decimal] = {}  # order id → units added to its fills
    for i, (t, u) in enumerate(held):
        size = left if i == len(held) - 1 else (u * k).quantize(_QTY)
        left -= size
        if abs(to_decimal(t.quantity)) - u > _QTY:
            await _split_off_consumed(t, u)
        _restate(t, size, to_decimal(t.price) + shift)
        await t.save()
        added[t.order_id] = added.get(t.order_id, ZERO) + size - u
        # A per-fill SL/TP parked on this lot exits what it now holds.
        for o in await Order.find({"sl_tp_source_trade_id": t.id, "status": {"$in": _OPEN_ORDER}}).to_list():
            r = size / u
            o.quantity = float(to_decimal(o.quantity) * r)
            o.pending_quantity = float(to_decimal(o.pending_quantity) * r)
            o.lots = float(to_decimal(o.lots) * r)
            if o.cost_basis_override is not None:
                o.cost_basis_override = _shifted(o.cost_basis_override, shift)
            await o.save()
    await _orders_follow_fills(added)


SETTLE_REASONS = ("WEEKLY_SETTLEMENT", "EXPIRY_SETTLED")


async def cycle_closes(p: Position, side: OrderAction) -> list[Trade]:
    """The live closes of `p`'s current cycle (since its last reopen): its own
    fills (`position_fills_query`) against the `side` it holds, with a booked
    P&L. What a reopen undoes and a CLOSED edit re-books — one set for both."""
    q = await position_fills_query(p)
    if cycle := p.reopened_at or p.opened_at:
        q["executed_at"] = {"$gte": cycle - timedelta(seconds=1)}
    return await Trade.find(
        {**q, "action": {"$ne": side.value}, "pnl_inr": {"$ne": None}, **LIVE_FILL}
    ).to_list()


async def _rebook_closed(old: Position, new: Position, side: OrderAction, d_avg: Decimal) -> Decimal:
    sign = Decimal(1) if side == OrderAction.BUY else Decimal(-1)
    new_close = to_decimal(new.ltp)
    set_close = new_close != to_decimal(old.ltp)
    if not d_avg and not set_close:
        return ZERO
    q = await position_fills_query(old)
    closes = await cycle_closes(old, side)
    settled = old.close_reason in SETTLE_REASONS  # a close with no fill
    legs = len(closes) + int(settled)
    if not legs:
        raise ConflictError(
            "No closing fill found for this position, so the statement cannot follow a price edit."
        )
    if set_close and legs != 1:
        raise ConflictError(
            f"This position closed in {legs} parts; a close price belongs to one close. "
            "Edit the entry price instead."
        )
    native = inr = ZERO
    touched: dict[Any, Decimal] = {}
    for t in closes:
        units = abs(to_decimal(t.quantity))
        if t.closed_quantity is not None:
            units = min(units, to_decimal(t.closed_quantity))
        d = sign * ((new_close - to_decimal(t.price) if set_close else ZERO) - d_avg) * units
        fx = to_decimal(t.fx_rate) if t.fx_rate is not None else ZERO  # None: booked 1:1
        di = quantize_money(d * (fx if fx > 0 else Decimal(1)))
        t.pnl_inr = to_decimal128(to_decimal(t.pnl_inr) + di)
        if t.cost_basis_override is not None and d_avg:  # the lot it exited moved too
            t.cost_basis_override = _shifted(t.cost_basis_override, d_avg)
        if set_close:
            _restate(t, abs(to_decimal(t.quantity)), new_close)
        await t.save()
        touched[t.order_id] = ZERO
        native += d
        inr += di
    if settled:  # the walk bills it off the doc's avg_price / ltp
        units = to_decimal(abs(old.quantity) or old.opening_quantity or 0)
        d = sign * ((new_close - to_decimal(old.ltp) if set_close else ZERO) - d_avg) * units
        native += d
        inr += quantize_money(d * position_fx_rate(old))
    if d_avg:
        for t in await Trade.find({**q, "action": side.value, "pnl_inr": None, **LIVE_FILL}).to_list():
            _restate(t, abs(to_decimal(t.quantity)), to_decimal(t.price) + d_avg)
            await t.save()
            touched[t.order_id] = ZERO
    await _orders_follow_fills(touched)
    new.realized_pnl = to_decimal128(to_decimal(old.realized_pnl) + native)
    return inr


def _booked_gross(t: Any) -> Decimal | None:
    """The native gross the engine booked on closing fill `t`, or None for an
    unstamped fill. pnl_inr is that gross in rupees, net of the close
    brokerage — whatever basis it was realized against (the position average,
    a specific-lot override, an admin edit's resync)."""
    if t.pnl_inr is None:
        return None
    gross = to_decimal(t.pnl_inr) + to_decimal(t.total_charges or t.brokerage or 0)
    fx = to_decimal(t.fx_rate) if getattr(t, "fx_rate", None) is not None else ZERO
    return gross / fx if fx > 0 else gross


def _one_book_tokens(positions: list[Position]) -> set[str]:
    """Tokens whose fills form ONE FIFO book whatever their product type.

    The EOD carry flips a surviving MIS position to NRML and leaves its
    opening fills stamped MIS, and every later order on that token adopts
    NRML. Keyed on the FILL's product type, one position's lots sat in two
    queues: a close after the flip paired against half its own book
    (sign-flipped rows), units it could not pair were dropped, and the
    stranded lot later priced a fresh round trip. Only a token that HELD
    positions under two product types at the same time keeps them apart —
    those are genuinely separate books.
    """
    spans: dict[str, list[tuple]] = {}
    for p in positions:
        spans.setdefault(p.instrument.token, []).append(
            (
                p.opened_at.replace(tzinfo=None) if p.opened_at else datetime.min,
                p.closed_at.replace(tzinfo=None) if p.closed_at else datetime.max,
                p.product_type.value,
            )
        )
    out: set[str] = set()
    for token, rows in spans.items():
        ends: dict[str, Any] = {}  # product → latest close among those opened so far
        for opened, closed, product in sorted(rows):
            if any(end > opened for k, end in ends.items() if k != product):
                break  # held at once with a position under another product type
            ends[product] = max(ends.get(product, closed), closed)
        else:
            out.add(token)
    return out


async def list_closed_trade_events_fifo(
    user_id: str | PydanticObjectId,
    *,
    skip: int = 0,
    limit: int = 25,
    lots: list[dict[str, Any]] | None = None,
    until: datetime | None = None,
) -> tuple[list[dict], int]:
    """FIFO per-opening-fill closed blotter.

    Unlike ``list_closed_trade_events`` (which uses a running weighted-avg),
    this function tracks a QUEUE of individual opening fills per instrument.
    When a closing trade fires, it is matched FIFO against the queue and
    produces ONE output row per (opening-fill × closing-fill) pairing.

    Example — user holds:
        Fill A: BUY 100 @ 4339.89
        Fill B: BUY 100 @ 4339.99
    User sells 150 qty → two rows: 100 against fill A, 50 against fill B.
    The lots decide which fills survive, the rows' opened_at and the
    brokerage split; a stamped close is PRICED at what the wallet booked (the
    engine's average, or a specific-lot basis), so entry_price is that basis
    and P&L per row = (close_price - entry_price) × qty (for BUY positions).
    Brokerage is split proportionally across the sub-rows that a single
    closing trade produces.

    Returns (page_events, total_count) — newest-close-first, paginated.
    `lots`, when given, receives the lots still open at the end of the walk
    (each with its opening fill's id as "tid" and its book as "key"). `until`
    stops the walk there: the events up to it are unchanged and `lots` is the
    book as it stood then; each lot's "avg" is its book's engine average then
    (what Position.avg_price read at that instant — weighted on adds, kept on
    a close, re-derived on a specific-lot close, the settle price on a weekly
    re-open). Every event's "legs" are its brokerage as
    (charged_at, amount) — the opening fills' shares and the close's own — so
    a statement can bill only the legs charged inside its window; "brokerage"
    is their sum.
    """
    from collections import deque
    from app.models.trade import Trade

    # A deleted position's fills are out of the book, opening legs included,
    # and so is a close a reopen undid from §2.6 on (superseded_at). The whole
    # history: a newest-N cap left an older statement window with no rows and
    # cut a close off from its open (open leg's brokerage lost).
    # ponytail: every live fill of the user per call; project to the walk's
    # fields if a heavy client's Closed tab gets slow.
    trades = await (
        Trade.find(
            {"user_id": PydanticObjectId(user_id), "fifo_deleted": {"$ne": True}, "superseded_at": None}
        )
        .sort("-executed_at")
        .to_list()
    )
    trades.reverse()  # chronological for FIFO walk
    if not trades:
        return [], 0

    # Load this user's CLOSED Position docs ONCE — used to (a) interleave
    # WEEKLY_SETTLEMENT boundaries into the FIFO walk below and (b) enrich
    # the trade-derived events with close_reason. The Saturday mark-to-market
    # engine closes each open Position and re-opens an identical one at the
    # settlement price but writes NO Trade rows, so the FIFO walk can't see
    # those closes on its own.
    from datetime import datetime as _datetime
    from app.models.position import Position, PositionStatus

    _all_pos = await Position.find(Position.user_id == PydanticObjectId(user_id)).to_list()
    closed_pos = [_p for _p in _all_pos if _p.status == PositionStatus.CLOSED]

    def _naive(dt: Any) -> Any:
        return dt.replace(tzinfo=None) if dt else _datetime.min

    _one_book = _one_book_tokens(_all_pos)

    def _bookkey(token: str, product: str) -> tuple[str, str]:
        return (token, "") if token in _one_book else (token, product)

    # When each position on a token opened: an unstamped fill that opened one
    # is an open, never a close the engine forgot to stamp.
    _opened: dict[str, list] = {}
    for _p in _all_pos:
        if _p.opened_at:
            _opened.setdefault(_p.instrument.token, []).append(_naive(_p.opened_at))
    for _v in _opened.values():
        _v.sort()

    def _opened_by(t: Any) -> bool:
        ts = _naive(t.executed_at)
        o = _opened.get(t.instrument.token, [])
        i = bisect_left(o, ts - timedelta(seconds=2))
        return i < len(o) and o[i] <= ts + timedelta(seconds=2)

    def _against(lots: Any, side: str) -> bool:
        """Does the book hold any lot a `side` fill can close?"""
        return any(f["side"] != side for f in lots)

    # A close a reopen undid with the flag alone (before superseded_at, or
    # held back since) still takes its lots: the statements already sent pair
    # that way. The units the reopen gave back are held here instead, so
    # their open legs reach the re-close, a settlement or Carry Forward
    # rather than no row at all; pairing and gross are unchanged.
    _restored: dict[tuple[str, str], list[dict]] = {}
    _spans: dict[str, list] = {}
    for _p in _all_pos:
        if _p.opened_at:
            _spans.setdefault(_p.instrument.token, []).append(
                (_naive(_p.opened_at), _naive(_p.closed_at) if _p.closed_at else _datetime.max)
            )

    def _reopened(t: Any) -> bool:
        """A flag-only close a reopen undid: a position still spans it (a
        delete took its position's doc away)."""
        if not getattr(t, "superseded_by_reopen", False):
            return False
        ts = _naive(t.executed_at)
        return any(o <= ts <= c for o, c in _spans.get(t.instrument.token, ()))

    def _reclaim(token: str, side: str, qty: float) -> tuple[list[tuple[Any, float]], float]:
        """Take up to `qty` restored `side` units on `token`: their open legs
        and the units taken."""
        legs: list[tuple[Any, float]] = []
        want = qty
        for k, held in _restored.items():
            if k[0] != token:
                continue
            for f in held:
                if qty <= 1e-9:
                    break
                if f["side"] != side:
                    continue
                take = min(f["qty"], qty)
                legs.append((f["opened_at"], f["open_brk"] * take / f["original_qty"]))
                f["qty"] -= take
                qty -= take
            _restored[k] = [f for f in held if f["qty"] > 1e-9]
        return legs, want - qty

    # One boundary per settlement-style close (WEEKLY_SETTLEMENT or
    # EXPIRY_SETTLED), to be merged into the walk. Both close the position
    # WITHOUT writing a Trade row — weekly re-opens at the settlement price,
    # expiry is terminal (contract dead) — so the FIFO walk can't see either on
    # its own and the closed blotter / tradebook would miss them (they showed on
    # the admin's Position-based view but not the user's Trade-based one).
    _SETTLE_REASONS = ("WEEKLY_SETTLEMENT", "EXPIRY_SETTLED")
    # Weekly closes whose re-opened successor an admin later deleted: nothing
    # holds the re-seeded lot any more.
    _weekly = [_p.id for _p in closed_pos if _p.close_reason == "WEEKLY_SETTLEMENT"]
    _successor_gone = (
        {
            s.old_position_id
            for s in await PositionSettlement.find(
                {
                    "user_id": PydanticObjectId(user_id),
                    "old_position_id": {"$in": _weekly},
                    "successor_deleted_at": {"$ne": None},
                }
            ).to_list()
        }
        if _weekly
        else set()
    )
    _settle_boundaries: list[dict] = []
    for _p in closed_pos:
        if _p.close_reason not in _SETTLE_REASONS or not _p.closed_at:
            continue
        # quantity is left intact on a settlement close; fall back to
        # opening_quantity for any legacy/edited row that zeroed it.
        _sq = abs(float(_p.quantity or 0)) or abs(
            float(getattr(_p, "opening_quantity", 0) or 0)
        )
        if _sq <= 0:
            continue
        _sside = (
            _p.opened_side.value
            if getattr(_p, "opened_side", None) is not None
            else ("BUY" if float(_p.quantity or 0) >= 0 else "SELL")
        )
        _settle_boundaries.append({
            "ts": _p.closed_at,
            "key": _bookkey(_p.instrument.token, _p.product_type.value),
            "entry_price": float(str(_p.avg_price)),  # this cycle's entry
            "settle_price": float(str(_p.ltp)),       # settlement LTP = new avg
            "qty": _sq,
            "side": _sside,
            "instrument": _p.instrument,
            "product_type": _p.product_type,
            "pid": _p.id,
            # The row's open leg: when this position opened, not the
            # settlement instant.
            "opened_at": _p.opened_at or _p.closed_at,
            "close_reason": _p.close_reason,
            # The rate the settlement moved the wallet at (1 for INR and for
            # USD positions booked before the conversion).
            "fx_rate": float(position_fx_rate(_p)),
        })

    def _charge(tr: Any) -> float:
        try:
            return float(
                str(getattr(tr, "total_charges", None) or getattr(tr, "brokerage", None) or 0)
            )
        except Exception:
            return 0.0

    # Per (token, product_type): deque of open fills (front = oldest = next to close).
    # Each fill: {"price": float, "qty": float, "opened_at": datetime, "side": "BUY"|"SELL"}
    open_queues: dict[tuple[str, str], deque] = {}
    # The engine's average per book, replayed with apply_fill's rules: a
    # statement's Brought / Carry Forward prices a position as it stood at
    # its boundary, not at today's avg_price (a later add rewrote both).
    _avg: dict[tuple[str, str], Decimal] = {}
    events: list[dict] = []

    # Merge real trades with settlement boundaries into ONE chronological
    # stream. A weekly settlement = "close the whole position at the
    # settlement price, then re-open it there", so when the walk reaches one
    # we (1) emit its closed-blotter row and (2) reset that token's FIFO
    # basis to the settlement price. Without the reset, a later manual close
    # would pair against the now-stale ORIGINAL entry and report inflated,
    # double-counted P&L (the settlement row + an over-stated close row).
    # The (ts, kind-order, index) sort key avoids ever comparing the raw
    # Trade objects (which aren't orderable).
    _timeline: list[tuple] = []
    for _i, t in enumerate(trades):
        _timeline.append((_naive(t.executed_at), 0, _i, "trade", t))
    for _i, b in enumerate(_settle_boundaries):
        _timeline.append((_naive(b["ts"]), 1, _i, "settle", b))
    _timeline.sort(key=lambda x: (x[0], x[1], x[2]))

    _until = None
    if until is not None:
        _until = (until.astimezone(UTC) if until.tzinfo else until).replace(tzinfo=None)
    for _ts, _ord, _idx, _kind, _obj in _timeline:
        if _until is not None and _ts > _until:
            break
        if _kind == "settle":
            b = _obj
            sign = 1.0 if b["side"] == "BUY" else -1.0
            # The original opening fills are now closed out by this settlement.
            # A settlement closes the ENTIRE position for this token at the
            # settle price, so we must drain its opening fills before reseeding.
            #
            # Normally those fills sit in the exact (token, product_type) bucket.
            # But a position whose product_type FLIPPED mid-life — e.g. a MIS
            # open that a weekly roll re-books as NRML — leaves its opening fill
            # STRANDED in the old bucket. Clearing only the exact key then left
            # that stale fill behind, and a later same-token close in the OLD
            # product_type wrongly paired against it → a phantom closed-blotter
            # row with fabricated P&L (observed: SELL 7645 → 8155 = −51,000 on a
            # position that had actually been weekly-settled at 7987 long before).
            #
            # Fix: drain `b["qty"]` of open fills for the TOKEN — exact-key
            # bucket first, then any OTHER same-token bucket (oldest fills first)
            # — so a flipped fill in a sibling bucket is consumed too. Bounded by
            # the settled qty so a genuinely independent concurrent position on
            # the same token (different product_type) isn't over-drained.
            _token = b["key"][0]
            _remaining = b["qty"]
            _drain_keys: list[tuple[str, str]] = []
            if b["key"] in open_queues:
                _drain_keys.append(b["key"])
            _drain_keys += sorted(
                (
                    k for k in open_queues
                    if k[0] == _token and k != b["key"] and open_queues[k]
                ),
                key=lambda k: _naive(open_queues[k][0]["opened_at"]),
            )
            # Only the settled side's lots: the position held one side. The
            # settlement charges nothing itself; its row carries the opening
            # legs of the units it takes off the book (they were lost).
            _legs: list[tuple[Any, float]] = []
            for _bk in _drain_keys:
                _bq = open_queues[_bk]
                for _f in _bq:
                    if _remaining <= 1e-9:
                        break
                    if _f["side"] != b["side"]:
                        continue
                    _take = min(float(_f["qty"]), _remaining)
                    if _f.get("original_qty"):
                        _legs.append((_f["opened_at"], _f.get("open_brk", 0.0) * _take / _f["original_qty"]))
                    _f["qty"] = float(_f["qty"]) - _take
                    _remaining -= _take
                open_queues[_bk] = deque(_f for _f in _bq if _f["qty"] > 1e-9)
            if _remaining > 1e-9:
                _legs += _reclaim(_token, b["side"], _remaining)[0]
            # Native gross like every row here; fx_rate converts it to what
            # the wallet booked.
            events.append({
                "_row_id": f"wsettle_{b['pid']}",
                "_closed_at": b["ts"],
                "_superseded": False,
                "instrument": b["instrument"],
                "product_type": b["product_type"],
                "opened_side": b["side"],
                "entry_price": b["entry_price"],
                "close_price": b["settle_price"],
                "qty": b["qty"],
                "gross_pnl": (b["settle_price"] - b["entry_price"]) * b["qty"] * sign,
                "fx_rate": b["fx_rate"],
                "brokerage": sum(a for _, a in _legs),
                "legs": _legs,
                "opened_at": b["opened_at"],
                "closed_at": b["ts"],
                "instrument_token": b["key"][0],
                "close_reason": b.get("close_reason", "WEEKLY_SETTLEMENT"),
            })
            # WEEKLY re-opens at the settlement price (reseed one fill under the
            # settled key so the next close prices off it); EXPIRY is terminal
            # (contract dead) — leave the queues empty, no reseed.
            _sq = open_queues.setdefault(b["key"], deque())
            if b.get("close_reason") == "WEEKLY_SETTLEMENT" and b["pid"] not in _successor_gone:
                _sq.append({
                    "price": b["settle_price"],
                    "qty": b["qty"],
                    "opened_at": b["ts"],
                    "side": b["side"],
                    "open_brk": 0.0,
                    "original_qty": b["qty"],
                })
                _avg[b["key"]] = to_decimal(b["settle_price"])
            continue

        t = _obj
        key = _bookkey(t.instrument.token, t.product_type.value)
        qty = abs(float(t.quantity))
        if qty <= 0:
            continue
        price = float(str(t.price))
        is_buy = t.action == OrderAction.BUY
        side_str = "BUY" if is_buy else "SELL"

        q = own_q = open_queues.setdefault(key, deque())
        qkey = key

        # Cross-product-type fallback: admin force-closes sometimes record
        # the closing fill with a different product_type than the opening fill
        # (e.g. MIS open closed as NRML). The exact (token, product_type) queue
        # holds nothing to close, but another queue for the same token does.
        # Only kick in when pnl_inr is set (definitive closing signal).
        if t.pnl_inr is not None and not _against(q, side_str):
            alt_key = next(
                (k for k in open_queues if k[0] == t.instrument.token and _against(open_queues[k], side_str)),
                None,
            )
            if alt_key:
                q, qkey = open_queues[alt_key], alt_key

        # Primary signal: pnl_inr set = closing fill; None = opening fill.
        # Legacy fallback: fills booked before pnl_inr existed carry none, so
        # an unstamped fill facing a book that holds only the OPPOSITE side is
        # read as a close — unless it opened a position (a fresh open after a
        # deleted position left stale lots behind, which drained them and
        # billed the round trip twice), or the book also holds its own side
        # (an add).
        is_closing = t.pnl_inr is not None or (
            bool(q) and all(f["side"] != side_str for f in q) and not _opened_by(t)
        )

        if not is_closing:
            _held = to_decimal(sum(f["qty"] for f in q if f["side"] == side_str))
            _px = to_decimal(t.price)
            _avg[key] = (
                quantize_basis((_avg[key] * _held + _px * to_decimal(qty)) / (_held + to_decimal(qty)))
                if _held > 0 and key in _avg
                else _px
            )
            q.append({
                "price": price,
                "qty": qty,
                "opened_at": t.executed_at,
                "side": side_str,
                "open_brk": _charge(t),  # stored for pro-rata allocation on close
                "original_qty": qty,     # original fill qty for correct pro-rata on partial closes
                "live": not getattr(t, "superseded_by_reopen", False),
                "tid": t.id,
            })
            continue

        # ── Closing fill: consume from queue ─────────────────────────────
        # A reversal closes `closed_quantity` units and opens the rest on its
        # own side, carrying that share of the fill's brokerage. Closes booked
        # before the engine stamped closed_quantity close the whole fill.
        _closed = qty
        if getattr(t, "closed_quantity", None) is not None:
            _closed = min(qty, float(t.closed_quantity))
            _excess = qty - _closed
            if _excess > 1e-9:
                _avg[key] = to_decimal(t.price)  # the flip opens the other side here
                own_q.append({
                    "price": price,
                    "qty": _excess,
                    "opened_at": t.executed_at,
                    "side": side_str,
                    "open_brk": _charge(t) * _excess / qty,
                    "original_qty": _excess,
                    "live": not getattr(t, "superseded_by_reopen", False),
                })

        if not _against(q, side_str):
            # Queue is empty — no opening fill to pair against. This is the
            # EXPECTED state after an admin REOPEN: reopen flips the position
            # back to OPEN reusing the original entry but writes NO new
            # opening Trade, so the earlier stop-out / square-off closes
            # already drained the FIFO queue. When the user then closes the
            # reopened position the closing fill lands here with an empty
            # queue. The old code `continue`d — silently dropping the
            # re-close — so a profitable reopen→close (operator: "wallet me
            # +profit aaya par history me nahi dikha") never appeared in the
            # Closed blotter even though the wallet booked it.
            #
            # Recover the entry price ALGEBRAICALLY from the trade itself —
            # no Position lookup needed and it's exact: the matching engine
            # stores pnl_inr = raw_gross - brokerage, and
            #   raw_gross = (close - entry) * qty   for a long  (closed by SELL)
            #   raw_gross = (entry - close) * qty   for a short (closed by BUY)
            # so `entry` falls straight out. price>0 guards the phantom
            # zero-priced fills the matching engine sometimes writes.
            if t.pnl_inr is not None and _closed > 0 and price > 0:
                close_brk = _charge(t) * _closed / qty
                gross = float(_booked_gross(t))  # pnl_inr in native units, brokerage backed out
                # The closing action is the OPPOSITE of the opening side.
                opened_side = "SELL" if is_buy else "BUY"
                if opened_side == "BUY":
                    entry_price = price - (gross / _closed)
                else:
                    entry_price = price + (gross / _closed)
                _legs_ac = [(t.executed_at, close_brk)]
                if not getattr(t, "superseded_by_reopen", False):
                    _legs_ac = _reclaim(t.instrument.token, opened_side, _closed)[0] + _legs_ac
                events.append({
                    "_row_id": f"fifo_{t.id}_0",
                    "_closed_at": t.executed_at,
                    "_superseded": getattr(t, "superseded_by_reopen", False),
                    "instrument": t.instrument,
                    "product_type": t.product_type,
                    "opened_side": opened_side,
                    "entry_price": entry_price,
                    "close_price": price,
                    "qty": _closed,
                    "_order_id": t.order_id,
                    "gross_pnl": gross,
                    "fx_rate": float(str(t.fx_rate)) if getattr(t, "fx_rate", None) is not None else None,
                    "brokerage": sum(a for _, a in _legs_ac),
                    "legs": _legs_ac,
                    # No surviving opening fill — the position's own
                    # opened_at is filled in below; close time is the last resort.
                    "opened_at": t.executed_at,
                    "_open_unknown": True,
                    "closed_at": t.executed_at,
                    "instrument_token": t.instrument.token,
                })
            continue

        close_brk = _charge(t)
        remaining = _closed
        sub_idx = 0
        # Bill the close at what the wallet was charged. The engine books
        # (close − Position.avg_price) × qty — or against a specific-lot basis,
        # whose cost the re-derived average then releases — and stamps it on
        # pnl_inr. Pricing off each lot's own price billed the same trade a
        # second way: a partly closed pyramid printed a different week, and
        # across a weekly settlement (booked off the engine average) the gap
        # never washed out. The lots still decide which fills survive, the
        # opened_at and the brokerage split; the stamp is shared pro rata over
        # the units this close takes off the book. Unstamped (legacy) closes
        # keep the lot price.
        _booked = _booked_gross(t)
        _units = to_decimal(min(_closed, sum(f["qty"] for f in q if f["side"] != side_str)))
        # Specific-lot close (Active-tab Exit): this closing trade was booked
        # against a SPECIFIC tapped fill (cost_basis_override), not the FIFO
        # front — so pair it with the queued opening fill whose entry price
        # matches, and the Closed row shows that lot + a P&L equal to the wallet
        # booking. None (every other close) → pure FIFO front, unchanged.
        _basis = None
        try:
            if getattr(t, "cost_basis_override", None) is not None:
                _basis = float(str(t.cost_basis_override))
        except Exception:
            _basis = None
        _before = to_decimal(sum(f["qty"] for f in q if f["side"] != side_str))
        _undone = _reopened(t)

        while remaining > 1e-9:
            # A close takes only lots of the OTHER side: a book holding both
            # (a reversal's new leg, a stale lot) priced a sell against a short.
            _opp = [j for j in range(len(q)) if q[j]["side"] != side_str]
            if not _opp:
                break
            idx = next(
                (j for j in _opp if _basis is not None and abs(q[j]["price"] - _basis) < 1e-6),
                _opp[0],
            )
            front = q[idx]
            consume = min(front["qty"], remaining)

            # Effective opening basis for this pairing. With a specific-lot
            # close (cost_basis_override), the matching engine already booked
            # realized P&L against the OVERRIDE, not the queued fill — so the
            # Closed row must show that same basis, otherwise a duplicate
            # override-close that no longer finds its opening fill silently
            # pairs with the FIFO front (idx=0) and prints a wrong entry price
            # (e.g. 867.70 instead of 835.60) that disagrees with the booked
            # P&L. When there is no override, this is exactly front["price"].
            eff_basis = _basis if _basis is not None else front["price"]

            # Gross P&L for this (opening-fill × closing-fill) pairing
            if _booked is not None and _units > 0:
                gross = float(_booked * to_decimal(consume) / _units)
                _per_unit = _booked / _units
                _px = to_decimal(t.price)
                eff_basis = float(_px - _per_unit if front["side"] == "BUY" else _px + _per_unit)
            elif front["side"] == "BUY":
                gross = (price - eff_basis) * consume   # long close
            else:
                gross = (eff_basis - price) * consume   # short close

            # Total brokerage = pro-rata open-leg + pro-rata close-leg
            orig_qty = front.get("original_qty") or consume
            open_brk_alloc = front.get("open_brk", 0.0) * (consume / orig_qty) if orig_qty > 0 else 0.0
            close_brk_alloc = close_brk * (consume / qty) if qty > 0 else 0.0
            brk_alloc = open_brk_alloc + close_brk_alloc

            events.append({
                "_row_id": f"fifo_{t.id}_{sub_idx}",
                "_closed_at": t.executed_at,
                "_superseded": getattr(t, "superseded_by_reopen", False),
                "instrument": t.instrument,
                "product_type": t.product_type,
                "opened_side": front["side"],
                "entry_price": eff_basis,
                "close_price": price,
                "qty": consume,
                "_order_id": t.order_id,
                "gross_pnl": gross,
                "fx_rate": float(str(t.fx_rate)) if getattr(t, "fx_rate", None) is not None else None,
                "brokerage": brk_alloc,
                "legs": [(front["opened_at"], open_brk_alloc), (t.executed_at, close_brk_alloc)],
                "opened_at": front["opened_at"],
                "closed_at": t.executed_at,
                "instrument_token": t.instrument.token,
            })

            if _undone and front.get("live", True):
                _restored.setdefault(qkey, []).append({
                    "price": front["price"],
                    "qty": consume,
                    "opened_at": front["opened_at"],
                    "side": front["side"],
                    "open_brk": open_brk_alloc,
                    "original_qty": consume,
                })
            front["qty"] -= consume
            remaining -= consume
            sub_idx += 1

            if front["qty"] < 1e-9:
                del q[idx]

        if remaining > 1e-9 and sub_idx and not getattr(t, "superseded_by_reopen", False):
            # The units it took past the book: their open legs and their share
            # of this close's own charge.
            _more, _took_r = _reclaim(t.instrument.token, events[-1]["opened_side"], remaining)
            if _took_r > 1e-9:
                _more.append((t.executed_at, close_brk * _took_r / qty))
            events[-1]["legs"] = events[-1]["legs"] + _more
            events[-1]["brokerage"] += sum(a for _, a in _more)

        # A specific-lot close of part of the book re-derives the survivors'
        # average as the engine does (basis_override); any other close keeps it.
        _took = to_decimal(_closed - remaining)
        if _basis is not None and qkey in _avg and _before - _took > 0:
            _b = to_decimal(t.cost_basis_override)
            if _avg[qkey] * _before >= _b * _took:
                _avg[qkey] = quantize_basis((_avg[qkey] * _before - _b * _took) / (_before - _took))

    if lots is not None:
        lots.extend({**f, "key": _k, "avg": _avg.get(_k)} for _k, _q in open_queues.items() for f in _q)
        lots.extend(
            {**f, "key": _k, "avg": _avg.get(_k), "restored": True}
            for _k, _held in _restored.items()
            for f in _held
        )

    # Drop closing fills an admin REOPEN/DELETE later undid. They stay in the
    # collection (audit) and were processed above so the FIFO pairing of the
    # SURVIVING fills stayed correct (each undone close still consumed its
    # opening fill in order) — but they must not render, otherwise a
    # reopened-then-reclosed position shows every intermediate close instead
    # of just its final one. This makes the user Closed blotter match the
    # admin Position-doc view. (A delete that stamped `fifo_deleted` took its
    # fills out before the walk; only older deletes still reach here.)
    events = [e for e in events if not e.get("_superseded")]

    # Enrich events with close_reason from Position documents so the user
    # panel can distinguish STOP_OUT / SL_HIT / TP_HIT from USER closes.
    # The FIFO loop only touches Trade records; close_reason lives on Position.
    # (Settlement events were already stamped WEEKLY_SETTLEMENT inline above;
    # the 30s match below leaves them untouched.)
    if events:
        # (token, product_type) → [(closed_at, close_reason), ...] by closed_at;
        # the nearest close is one of the two around the row's (bisect — a
        # scan per row was quadratic in a long history on one script).
        _pos_map: dict[tuple, list] = {}
        for _p in closed_pos:
            _k = _bookkey(_p.instrument.token, _p.product_type.value)
            if _p.closed_at:
                _pos_map.setdefault(_k, []).append((_naive(_p.closed_at), _p.close_reason or "USER"))
        for _v in _pos_map.values():
            _v.sort(key=lambda x: x[0])
        for ev in events:
            if ev.get("close_reason"):
                continue  # already set (e.g. inline settlement rows)
            _k = _bookkey(ev["instrument_token"], ev["product_type"].value)
            _entries = _pos_map.get(_k)
            if _entries:
                _cat = _naive(ev["closed_at"])
                _i = bisect_left(_entries, _cat, key=lambda x: x[0])
                _best = min(_entries[max(_i - 1, 0) : _i + 1], key=lambda x: abs((x[0] - _cat).total_seconds()))
                if abs((_best[0] - _cat).total_seconds()) < 30:
                    ev["close_reason"] = _best[1]

        # A PARTIAL close leaves the position open, so no Position doc carries
        # its reason — read it off the closing order (e.g. the EOD rollover's
        # CARRY_FORWARD_PARTIAL).
        _oids = {ev["_order_id"] for ev in events if not ev.get("close_reason") and ev.get("_order_id")}
        if _oids:
            from app.models.order import Order as _Order

            _reasons = {
                o.id: o.close_reason
                for o in await _Order.find({"_id": {"$in": list(_oids)}, "close_reason": {"$ne": None}}).to_list()
            }
            for ev in events:
                if not ev.get("close_reason") and ev.get("_order_id") in _reasons:
                    ev["close_reason"] = _reasons[ev["_order_id"]]

    # Rows whose opening fill the FIFO walk couldn't find (consumed by an
    # earlier close, or a reopened cycle) showed the CLOSE time as the open
    # time ("opened 08:26 pm → closed 08:26 pm"). Use the opened_at of the
    # position that was open on that instrument when the close happened.
    _unknown = [ev for ev in events if ev.get("_open_unknown")]
    if _unknown:
        for ev in _unknown:
            _cat = _naive(ev["closed_at"])
            _cands = [
                _p.opened_at
                for _p in _all_pos
                if _p.instrument.token == ev["instrument_token"]
                and _p.opened_at
                and _naive(_p.opened_at) <= _cat
                and (not _p.closed_at or _naive(_p.closed_at) >= _cat)
            ]
            if _cands:
                ev["opened_at"] = max(_cands, key=_naive)

    # Newest-close first. Sort explicitly because the list mixes trade-derived
    # events with inline settlement events that were emitted at their own
    # timestamps — the old `events.reverse()` only worked for a purely
    # chronological list.
    def _close_sort_key(e: dict) -> Any:
        c = e.get("_closed_at")
        return c.replace(tzinfo=None) if c else _datetime.min

    events.sort(key=_close_sort_key, reverse=True)
    total = len(events)
    return events[skip : skip + limit], total


async def refresh_unrealized_pnl(
    position: Position,
    ltp: Decimal,
    *,
    prefetched_quote: dict | None = None,
) -> Position:
    """Mark unrealised P&L against the CLOSE-side price.

    A long is closed by SELLING (hits the bid); a short by BUYING (hits the
    ask). So mark-to-market must use the bid for longs and the ask for
    shorts — the price the user would actually realise right now. The
    last-traded LTP can lag the live quote on thin contracts (MCX silver /
    crude) and overstate the move; that mismatch made a SILVERM long show
    ₹-11,621 (against a lagging LTP) when the live bid implied only ₹-4,535
    (CL62329114 / PANKAJ).

    The quote is cached (700 ms TTL) and the caller's get_ltp fan-out
    already populated it this tick, so the extra get_quote is ~free. Falls
    back to `ltp` when the close side isn't published (illiquid / equity
    feeds with no depth).

    USD-quoted positions opened under the USD→INR rate (`position_is_usd`)
    are multiplied by the CURRENT admin rate, so live P&L — and the risk
    enforcer's stop-out maths — reads in the wallet's rupees, and an operator
    edit of `fx.usd_inr_rate` moves open P&L on the next tick. Positions
    booked before the conversion (no open stamp) stay 1:1.

    ── Zero-mark guard ── A missing tick / stale cache / failed fetch can
    hand us `ltp == 0`. `(0 - avg) × qty` would then equal the WHOLE
    notional and the risk enforcer would read a colossal phantom drawdown
    (21-May COPPER incident, loss_pct 9124 %). On a non-positive mark we
    leave the last good values and let the next valid tick refresh them.
    """
    if ltp is None or to_decimal(ltp) <= 0:
        return position

    qty = to_decimal(position.quantity)
    mark = to_decimal(ltp)
    # Prefer the close-side price: bid for a long, ask for a short.
    # `prefetched_quote` lets the risk enforcer pass in the WS-state dict
    # directly (zero network), bypassing get_quote / _overlay_all / REST.
    try:
        if prefetched_quote is not None:
            q = prefetched_quote
        else:
            from app.services.market_data_service import get_quote
            q = await get_quote(position.instrument.token)
        side_raw = q.get("bid") if qty > 0 else q.get("ask")
        side = to_decimal(side_raw) if side_raw not in (None, 0, "0") else None
        if side is not None and side > 0:
            mark = side
    except Exception:
        pass

    position.ltp = Decimal128(str(mark))
    pnl = (mark - to_decimal(position.avg_price)) * qty
    from app.services.market_data_service import get_usd_inr_rate, position_is_usd

    if position_is_usd(position):
        pnl = pnl * to_decimal(round(get_usd_inr_rate(), 4))
    position.unrealized_pnl = Decimal128(str(quantize_money(pnl)))
    return position


def position_fx_rate(position) -> Decimal:
    """Rupees per unit of the position's realized P&L.

    close rate → open rate → current rate for a position opened under the
    USD→INR conversion; 1 for INR instruments AND for USD positions booked
    before the conversion existed (no open stamp — settled 1:1). The close
    rate comes first because the engine booked the P&L at it: a reversal must
    hand back the same rupees it took, not today's number.
    """
    from app.services.market_data_service import get_usd_inr_rate, position_is_usd

    if not position_is_usd(position):
        return Decimal(1)
    for stamp in (position.close_usd_inr_rate, position.open_usd_inr_rate):
        if stamp is not None and to_decimal(stamp) > 0:
            return to_decimal(stamp)
    return to_decimal(get_usd_inr_rate())


def realized_pnl_inr(position) -> Decimal:
    """Position.realized_pnl is stored in the instrument's NATIVE currency;
    every wallet movement is in rupees — convert through this."""
    return quantize_money(to_decimal(position.realized_pnl or 0) * position_fx_rate(position))


async def list_holdings(user_id: str | PydanticObjectId) -> list[Holding]:
    return await Holding.find(Holding.user_id == PydanticObjectId(user_id)).to_list()


# ── Intraday → carryforward auto-rollover ───────────────────────────
def _positive(v: Any) -> Decimal | None:
    if v is None:
        return None
    try:
        d = to_decimal(v)
    except (TypeError, ValueError, ArithmeticError):
        return None
    return d if d > 0 else None


def exit_mark(qty: Any, quote: dict | None, ltp: Any = None, last_mark: Any = None, avg: Any = None) -> Decimal:
    """Price a position would EXIT at: the bid for a long, the ask for a
    short. A missing or crossed book (bid > ask) falls back to live LTP →
    the position's last stored mark → avg price. The carry is never priced
    at the entry when anything live exists."""
    q = quote or {}
    bid, ask = _positive(q.get("bid")), _positive(q.get("ask"))
    if bid and ask and bid > ask:
        bid = ask = None
    side = bid if to_decimal(qty) > 0 else ask
    for v in (side, ltp, last_mark, avg):
        d = _positive(v)
        if d is not None:
            return d
    return Decimal(0)


def overnight_margin(settings: dict, qty: Any, mark: Any, lot_size: Any, is_usd: bool = False) -> Decimal:
    """Overnight (carry-forward) margin for `qty` units at `mark` — the ONE
    formula the EOD rollover and the positions page ("CF Required") use.

      • fixed mode with an overnight ₹/lot → ₹/lot × lots (already INR);
      • otherwise → qty × mark × overnight % ÷ overnight leverage, × USD→INR
        for USD-quoted instruments (this branch only).

    `mark` is the exit-side price (exit_mark). This platform has no
    strike-% margin mode, so written options use the same two branches.
    """
    q = abs(to_decimal(qty))
    ovn_fixed = to_decimal(settings.get("overnight_fixed_margin_per_lot") or 0)
    if settings.get("margin_calc_mode") == "fixed" and ovn_fixed > 0:
        return quantize_money(ovn_fixed * q / to_decimal(max(1, int(lot_size or 1))))
    pct = to_decimal(settings.get("overnight_margin_percentage") or 100) / Decimal(100)
    lev = to_decimal(settings.get("overnight_leverage") or 1)
    if lev <= 0:
        lev = Decimal(1)
    m = q * to_decimal(mark) * pct / lev
    if is_usd:
        from app.services.market_data_service import get_usd_inr_rate

        m *= to_decimal(get_usd_inr_rate())
    return quantize_money(m)


async def position_required_margin(p: Position) -> Decimal:
    """Margin an open position of this size needs now, by its product's tier
    — NRML via overnight_margin (crypto / forex rows resolve overnight =
    intraday), MIS via the intraday tier — at the exit-side mark. Used where
    no opening order's `margin_blocked` exists to copy (admin reopen of a
    weekly-settled or carried position)."""
    from app.models._base import ProductType as _PT
    from app.services import netting_service
    from app.services.market_data_service import get_quote, get_usd_inr_rate, position_is_usd

    s = (
        await netting_service.get_effective_settings(
            p.user_id,
            p.instrument.segment,
            action="BUY" if p.quantity >= 0 else "SELL",
            option_type=_option_type(p.instrument.symbol),
            product_type=p.product_type.value,
            symbol=p.instrument.symbol,
        )
    ).get("settings") or {}
    try:
        q = await get_quote(str(p.instrument.token)) or {}
    except Exception:  # noqa: BLE001
        q = {}
    mark = exit_mark(p.quantity, q, q.get("ltp"), p.ltp, p.avg_price)
    qty = abs(to_decimal(p.quantity))
    # MIS and NRML both lock the intraday tier (a carry never re-margins).
    if p.product_type not in (_PT.MIS, _PT.NRML):
        return overnight_margin(s, qty, mark, p.instrument.lot_size, position_is_usd(p))
    fixed = to_decimal(s.get("fixed_margin_per_lot") or 0)
    if s.get("margin_calc_mode") == "fixed" and fixed > 0:
        return quantize_money(fixed * qty / to_decimal(max(1, int(p.instrument.lot_size or 1))))
    lev = to_decimal(s.get("leverage") or 1)
    m = qty * mark * to_decimal(s.get("margin_percentage") or 100) / Decimal(100) / (lev if lev > 0 else Decimal(1))
    if position_is_usd(p):
        m *= to_decimal(get_usd_inr_rate())
    return quantize_money(m)


def carry_step(min_lot: Any, lot_size: Any) -> Decimal:
    """Smallest quantity the rollover trims to: one min-lot in units
    (min_lot × lot_size — 1,250 for a NATURALGAS lot, 65 for NIFTY, 0.01 for
    crypto), one share where lots don't apply (min_lot 0). Trimming in single
    units left carried F&O/MCX at odd sizes (11-Nov: COPPER 369 of a 2,500 lot)."""
    m = to_decimal(min_lot or 0) * to_decimal(lot_size or 1)
    return m if m > 0 else Decimal(1)


def floor_to_step(x: Decimal, step: Decimal) -> Decimal:
    from decimal import ROUND_FLOOR

    return (x / step).to_integral_value(rounding=ROUND_FLOOR) * step


def plan_carry(
    items: list[tuple[Any, Decimal, Decimal, Decimal, Decimal]],
    available: Decimal,
) -> dict[Any, Decimal]:
    """Portfolio-FIFO carry plan for one user's book → {key: carriable qty}.

    `items` = (key, qty, overnight_margin, square_brokerage, step), OLDEST
    first. `available` = equity less the margin the user's other open
    positions keep locked (_carry_funds). If the whole book's overnight
    margin fits, everything carries in full. Otherwise the oldest positions
    are squared first — each frees its overnight margin LESS the brokerage
    its square books — and the position where the shortfall closes carries
    only the part the funds cover (floored to its step). Every newer
    position carries in full.
    """
    plan = {key: qty for key, qty, *_ in items}
    need = sum((it[2] for it in items), Decimal(0))
    if need <= available:
        return plan
    released = Decimal(0)
    for key, qty, margin, brokerage, step in items:
        gap = (need - available) - released
        if gap <= 0:
            break
        net = max(margin - brokerage, Decimal(0))
        if margin <= 0 or net <= gap:
            plan[key] = Decimal(0)
            released += net
            continue
        keep = floor_to_step(qty * (net - gap) / net, step)
        plan[key] = keep
        released += (qty - keep) / qty * net
    return plan


def affordable_carry(qty: Decimal, cash: Decimal, locked: Decimal, full_margin: Decimal, step: Decimal) -> Decimal:
    """Qty of a position whose overnight margin the free cash plus the margin
    it already locks covers right now — one step short, as headroom for the
    square's brokerage / P&L. The executor's last resort when the plan's
    estimate was off and a flip can't be funded: carry this much, square the
    rest, instead of squaring the whole position."""
    if full_margin <= 0:
        return qty
    keep = floor_to_step(qty * (cash + locked) / full_margin, step) - step
    return max(min(keep, qty - step), Decimal(0))


def rollover_fire_at(group: str, fire_at: Any, day: Any, muhurat_close: Any = None) -> Any:
    """When `group` rolls on the IST `day`: `fire_at`, a Muhurat session's
    close + 1 min, or None when it doesn't roll that day. The international
    markets close their Mon-Fri sessions on Tue-Sat mornings, crypto every
    day; neither keeps the Indian calendar."""
    if group == "INTL":
        return fire_at if day.weekday() in (1, 2, 3, 4, 5) else None
    if group == "CRYPTO":
        return fire_at
    if muhurat_close is not None:
        return rollover_fire_time(muhurat_close, 1)
    return None if is_weekend(day) else fire_at


def rollover_fire_time(close: Any, delay_min: int) -> Any:
    """close + delay as a wall-clock time, clamped to 23:59. divmod, because
    a naive minute add ("15:66") never matches and silently skips the day."""
    from datetime import time as _time

    h, m = divmod(close.hour * 60 + close.minute + delay_min, 60)
    return _time(23, 59) if h > 23 else _time(h, m)


async def _tokens_expiring_today(positions: list) -> set[str]:
    """Tokens among `positions` whose contract expires today (IST) — from the
    Instrument doc, else parsed from the symbol."""
    from datetime import datetime as _dt

    from app.models.instrument import Instrument as _Instr
    from app.services.expiry_cleanup import parse_symbol_expiry as _parse
    from app.utils.time_utils import now_ist as _now_ist

    today = _now_ist().date()
    tokens = list({str(p.instrument.token) for p in positions if p.instrument.token})
    exp_by_token: dict[str, Any] = {}
    try:
        for i in await _Instr.find({"token": {"$in": tokens}}).to_list():
            e = getattr(i, "expiry", None)
            exp_by_token[str(i.token)] = e.date() if isinstance(e, _dt) else e
    except Exception:  # noqa: BLE001
        logger.exception("expiry_day_instrument_lookup_failed")
    out: set[str] = set()
    for p in positions:
        tok = str(p.instrument.token or "")
        e = exp_by_token.get(tok) or _parse(getattr(p.instrument, "symbol", None))
        if e == today:
            out.add(tok)
    return out


def _option_type(symbol: str | None) -> str | None:
    """CE / PE from an option trading symbol (strike digit before the
    suffix), else None — so the resolver applies per-side option settings."""
    sym = (symbol or "").upper()
    if len(sym) >= 3 and sym[-3].isdigit() and sym.endswith(("CE", "PE")):
        return sym[-2:]
    return None


async def _square_brokerage(p: Position, mark: Decimal) -> Decimal:
    """Brokerage a market square of the whole position would book now.
    Resolved WITH the option type: without it an option square was priced
    at the generic segment commission (₹20/lot vs the ₹100/lot option
    brokerage actually charged), the plan came up short by exactly that and
    a planned carry failed its margin block (30-Oct J4MP6E)."""
    from app.services import brokerage_calculator, netting_service

    try:
        close_action = OrderAction.SELL if p.quantity > 0 else OrderAction.BUY
        netting = await netting_service.get_effective_settings(
            p.user_id,
            p.instrument.segment,
            action=close_action.value,
            option_type=_option_type(p.instrument.symbol),
            product_type=p.product_type.value,
            symbol=p.instrument.symbol,
        )
        charges = await brokerage_calculator.calculate(
            segment_type=p.instrument.segment,
            action=close_action,
            product_type=p.product_type,
            qty=abs(float(p.quantity)),
            price=mark,
            lot_size=int(p.instrument.lot_size or 1),
            netting_override=netting.get("settings"),
            is_closing=True,
            charge_on=netting.get("settings", {}).get("charge_on"),
        )
        return to_decimal(charges.total)
    except Exception:  # noqa: BLE001
        logger.warning("cf_square_brokerage_estimate_failed", extra={"position_id": str(p.id)})
        return Decimal(0)


async def _carry_funds(wallet: Any, rolling: set[Any]) -> Decimal:
    """What funds tonight's carry of the `rolling` positions (ids): the
    user's EQUITY (wallet_service.equity_of — the Equity tile; the floating
    P&L of the whole open book, live at the exit side by
    refresh_unrealized_pnl as the risk enforcer and positions page mark it)
    less the margin every OTHER open position keeps locked through this
    rollover (another group's book, a contract left to the expiry job).

    Equity counts every open position's margin once, through used margin;
    the rolling positions' share of it is theirs to re-use for the carry,
    the rest stays locked and can't fund it:

        equity = available + used + floating      used = rolling + others
        funds  = equity − others = available + rolling locked + floating
        need   = Σ overnight margin of the rolling positions (plan_carry)

    e.g. available ₹2,000, floating +₹8,000; an MCX leg rolls with ₹1,000
    locked and ₹9,000 overnight margin; a crypto leg keeps ₹3,000 locked.
    Equity 2,000 + 4,000 + 8,000 = ₹14,000, funds 14,000 − 3,000 = ₹11,000
    ≥ ₹9,000: carries in full, though the cash alone (₹3,000) is short.
    Floating −₹2,000 instead: equity ₹4,000, funds ₹1,000, ₹8,000 short."""
    from app.services.market_data_service import get_ltp

    floating = locked_elsewhere = Decimal(0)
    for p in await Position.find(
        Position.user_id == wallet.user_id, Position.status == PositionStatus.OPEN
    ).to_list():
        try:
            await refresh_unrealized_pnl(p, await get_ltp(p.instrument.token))
        except Exception:  # noqa: BLE001
            pass
        floating += to_decimal(p.unrealized_pnl or 0)
        if p.id not in rolling:
            locked_elsewhere += to_decimal(p.margin_used or 0)
    return wallet_service.equity_of(wallet, floating) - locked_elsewhere


async def _notify_user(uid: Any, title: str, message: str, ntype: str) -> None:
    """Bell row + live in-app toast (UserWsBridge's `notification` case) +
    Web Push for one user — the admin-broadcast path. Best-effort."""
    from app.core.redis_client import publish
    from app.models.notification import Notification, NotificationLevel, NotificationType
    from app.services import push_service

    try:
        await Notification(
            user_id=uid,
            type=NotificationType(ntype),
            level=NotificationLevel.WARNING,
            title=title,
            message=message,
            data={"link": "/positions"},
        ).insert()
        await publish(
            f"user:{uid}:notification",
            {
                "type": "notification",
                "payload": {"title": title, "message": message, "link": "/positions", "level": "WARNING"},
            },
        )
        await push_service.send_to_user(
            uid, title=title, body=message, url="/positions", tag=f"mp-carry-{uid}"
        )
    except Exception:  # noqa: BLE001
        logger.exception("carry_notify_failed", extra={"user_id": str(uid)})


_CF_CLOSE_LABEL = {"CARRY_FORWARD_OFF": "carry-forward off", "EOD_OVERNIGHT_DISABLED": "intraday only"}


async def convert_intraday_to_carry(
    segment_set: frozenset[str] | set[str], dry_run: bool = False
) -> dict[str, int]:
    """EOD rollover for one segment group: carry what each user's funds
    cover, square the rest, flip carried MIS positions to NRML. Every user it
    squared anything for is notified (bell + toast + push) with what and why.

    `dry_run` (intraday_to_carry_loop, before the close): plan only — nothing
    is squared, flipped or written — and each user whose funds fall short is
    warned with the amount and what the sweep would square.

    1. Contracts expiring today are left to the expiry job. Positions the
       user didn't opt in to carry (per-position toggle) and segments with
       `selling_overnight=false` are squared whole.
    2. Per user a portfolio-FIFO plan (plan_carry) sizes what carries:
       funds = equity − the margin the user's other open positions keep
       locked (_carry_funds; credit limit NOT counted); need = Σ overnight
       margin at the exit-side mark.
    3. Squares are MARKET is_squareoff orders filled at the exit-side mark
       (the feed is often dead at the close). A carried MIS position locks
       the overnight-margin delta and flips to NRML; a flip that can't be
       funded retries once after the user's other squares, then squares
       whole. Every carried position pays the segment's carry charge once.
    4. used_margin is reconciled per user; anything still MIS is logged.

    Returns {converted, force_closed, trimmed, skipped, charged, left_in_mis}.
    """
    from app.core.redis_client import cache_delete_pattern
    from app.models._base import OrderType as _OT, ProductType as _PT
    from app.models.audit_log import AuditAction
    from app.models.transaction import TransactionType
    from app.models.user import User as _User
    from app.services import (
        audit_service,
        netting_service,
        order_service,
        user_service,
        wallet_service,
    )
    from app.services.market_data_service import (
        get_quote,
        get_usd_inr_rate,
        position_is_usd,
    )

    out = {"converted": 0, "force_closed": 0, "trimmed": 0, "skipped": 0, "charged": 0, "left_in_mis": 0}
    if not segment_set:
        return out

    rows = await Position.find(
        {
            "status": PositionStatus.OPEN.value,
            "product_type": {"$in": [_PT.MIS.value, _PT.NRML.value]},
            "instrument.segment": {"$in": list(segment_set)},
        }
    ).to_list()

    # Settlement snapshot BEFORE closing anything, so the post-sweep
    # close-ordering correction nets only the phantom this rollover books.
    phantom_before: dict = {}
    for _uid in {p.user_id for p in rows}:
        try:
            _w0 = await wallet_service.get_or_create(_uid)
            phantom_before[_uid] = to_decimal(_w0.settlement_outstanding)
        except Exception:  # noqa: BLE001
            pass

    expiring = await _tokens_expiring_today(rows)
    converted_user_ids: set = set()
    touched_users: set = set()
    carry_feature: dict = {}
    closed: dict = {}  # user_id → ["SWIGGY × 1000 (low margin)", …] for the notification
    would_square: set = set()  # dry run: step-1 squares, whose margin frees up for the carry

    async def _square(pos: Position, qty_close: Decimal, reason: str, mark: Decimal) -> bool:
        """Square `qty_close` units at the exit-side mark; stamp `reason` on
        the order, and on the position if that flattened it."""
        user_doc = await _User.get(pos.user_id)
        if user_doc is None:
            return False
        q = float(qty_close)
        payload: dict[str, Any] = {
            "token": pos.instrument.token,
            "action": (OrderAction.SELL if pos.quantity > 0 else OrderAction.BUY).value,
            "order_type": _OT.MARKET.value,
            "product_type": pos.product_type.value,
            "lots": max(0.01, q / max(1, pos.instrument.lot_size or 1)),
            "force_quantity": q,
            "is_squareoff": True,
            "placed_from": "INTRADAY_ROLLOVER",
            "close_reason": reason,
        }
        if mark > 0:
            payload["expected_price"] = str(mark)
        await order_service.place_order(user=user_doc, payload=payload)
        closed.setdefault(pos.user_id, []).append(
            f"{pos.instrument.symbol} × {q:g} ({_CF_CLOSE_LABEL.get(reason, 'low margin')})"
        )
        try:
            ref = await Position.get(pos.id)
            if ref and ref.status == PositionStatus.CLOSED and not ref.close_reason:
                ref.close_reason = reason
                await ref.save()
        except Exception:  # noqa: BLE001
            pass
        return True

    async def _square_whole(pos: Position, reason: str, mark: Decimal) -> None:
        try:
            if await _square(pos, to_decimal(abs(pos.quantity)), reason, mark):
                out["force_closed"] += 1
                return
        except Exception:  # noqa: BLE001
            logger.exception("cf_square_failed", extra={"position_id": str(pos.id), "reason": reason})
        out["skipped"] += 1

    async def _carry(pos: Position, s: dict, mark: Decimal) -> bool:
        """Flip a carried MIS position to NRML — its locked (intraday) margin
        is unchanged — and charge the carry fee once."""
        if pos.product_type == _PT.MIS:
            # Operator 2026-11-11: the carry keeps the INTRADAY margin locked at
            # entry — used margin never changes overnight. The overnight tier is
            # only the funds check in plan_carry that sizes what carries.
            old_margin = new_margin = to_decimal(pos.margin_used)
            pos.product_type = _PT.NRML
            await pos.save()
            await _recompute_tracker(
                user_id=pos.user_id, segment_type=pos.segment_type, token=pos.instrument.token
            )
            try:
                await audit_service.log_event(
                    action=AuditAction.UPDATE,
                    entity_type="Position",
                    entity_id=pos.id,
                    actor_id=None,
                    target_user_id=pos.user_id,
                    metadata={
                        "kind": "INTRADAY_TO_CARRY_CONVERSION",
                        "symbol": pos.instrument.symbol,
                        "qty": str(pos.quantity),
                        "mark": str(mark),
                        "margin_before": str(old_margin),
                        "margin_after": str(new_margin),
                    },
                )
            except Exception:  # noqa: BLE001
                pass
            out["converted"] += 1
            converted_user_ids.add(pos.user_id)

        pct = to_decimal(s.get("carry_forward_charge_percent") or 0)
        if pct > 0:
            price = mark if mark > 0 else to_decimal(pos.avg_price)
            fee = pct / Decimal(100) * to_decimal(abs(pos.quantity)) * price
            if position_is_usd(pos):
                fee *= to_decimal(get_usd_inr_rate())
            fee = quantize_money(fee)
            if fee > 0:
                await wallet_service.adjust(
                    pos.user_id,
                    -fee,
                    transaction_type=TransactionType.ADJUSTMENT,
                    narration=f"Carry-forward charge {float(pct):g}% · {pos.instrument.symbol}",
                    reference_type="Position",
                    reference_id=str(pos.id),
                )
                out["charged"] += 1
        return True

    # ── 1. Per-position gates; collect what's left per user ────────────────
    by_user: dict = {}
    for pos in rows:
        tok = str(pos.instrument.token)
        if tok in expiring:
            continue  # the expiry job settles it at the proper price
        touched_users.add(pos.user_id)
        try:
            quote = await get_quote(tok) or {}
        except Exception:  # noqa: BLE001
            quote = {}
        mark = exit_mark(pos.quantity, quote, quote.get("ltp"), pos.ltp, pos.avg_price)

        # Per-position Carry-Forward opt-out: when the user's pool has the
        # toggle feature on, a position the user did NOT flip ON is squared.
        try:
            if pos.user_id not in carry_feature:
                _ud = await _User.get(pos.user_id)
                carry_feature[pos.user_id] = bool(_ud and await user_service.carry_toggle_enabled_for(_ud))
            if carry_feature[pos.user_id] and not bool(getattr(pos, "user_carry_forward", False)):
                if dry_run:
                    would_square.add(pos.id)
                else:
                    await _square_whole(pos, "CARRY_FORWARD_OFF", mark)
                continue
        except Exception:  # noqa: BLE001
            logger.exception("carry_forward_optout_close_failed", extra={"pos_id": str(pos.id)})

        # NRML settings with the option type, so per-side option overrides
        # apply (without it option-writing carry margin is under-computed).
        otype = _option_type(pos.instrument.symbol)
        try:
            resolved = await netting_service.get_effective_settings(
                pos.user_id,
                pos.instrument.segment,
                action="BUY" if pos.quantity >= 0 else "SELL",
                option_type=otype,
                product_type="NRML",
                symbol=pos.instrument.symbol,
            )
        except Exception:  # noqa: BLE001
            out["skipped"] += 1
            continue
        s = resolved.get("settings") or {}

        if not bool(s.get("selling_overnight", True)):
            if dry_run:
                would_square.add(pos.id)
            else:
                await _square_whole(pos, "EOD_OVERNIGHT_DISABLED", mark)
            continue
        by_user.setdefault(pos.user_id, []).append((pos, s, mark))

    # ── 2-3. Plan + execute per user ───────────────────────────────────────
    for uid, items in by_user.items():
        items.sort(key=lambda it: it[0].opened_at.timestamp() if it[0].opened_at else float("-inf"))
        try:
            wallet = await wallet_service.get_or_create(uid)
            available = await _carry_funds(wallet, {p.id for p, _s, _m in items} | would_square)
        except Exception:  # noqa: BLE001
            logger.exception("cf_funds_read_failed", extra={"user_id": str(uid)})
            out["skipped"] += len(items)
            continue

        plan_items = []
        for pos, s, mark in items:
            qty = to_decimal(abs(pos.quantity))
            plan_items.append((
                pos.id,
                qty,
                overnight_margin(s, qty, mark, pos.instrument.lot_size, position_is_usd(pos)),
                await _square_brokerage(pos, mark),
                carry_step(s.get("min_lot"), pos.instrument.lot_size),
            ))
        try:
            plan = plan_carry(plan_items, available)
            short_reason = "CARRY_FORWARD_TRIM"
        except Exception:  # noqa: BLE001
            logger.exception("cf_plan_failed_per_position_fallback", extra={"user_id": str(uid)})
            free = max(available, Decimal(0))
            plan = {
                k: (min(q, floor_to_step(q * free / m, st)) if m > 0 else q)
                for k, q, m, _b, st in plan_items
            }
            short_reason = "CARRY_FORWARD_FAIL"
        need = sum((it[2] for it in plan_items), Decimal(0))
        logger.info(
            "cf_plan",
            extra={
                "user_id": str(uid),
                "available": str(available),
                "need": str(need),
                "plan": {str(k): str(v) for k, v in plan.items()},
                "dry_run": dry_run,
            },
        )

        if dry_run:
            would = []
            for (pos, _s, _m), (_k, qty, _om, _b, step) in zip(items, plan_items):
                keep = plan.get(pos.id, qty)
                if keep < qty:
                    would.append(f"{pos.instrument.symbol} × {float(qty if keep < step else qty - keep):g}")
            if would:
                await _notify_user(
                    uid,
                    "⚠️ Low funds for overnight carry",
                    f"Your funds are ₹{need - available:,.2f} short of the ₹{need:,.2f} overnight margin "
                    f"for your open positions. Add funds (contact your admin) or reduce positions before "
                    f"the market closes, or end-of-day carry-forward will square off: {', '.join(would)}.",
                    "MARGIN",
                )
            continue

        # Squares first, so the cash they free is there for the flips.
        carry_list = []
        for (pos, s, mark), (_k, qty, _m, _b, step) in zip(items, plan_items):
            keep = plan.get(pos.id, qty)
            if keep < qty and keep < step:
                await _square_whole(pos, short_reason, mark)
                continue
            if keep < qty:
                try:
                    ok = await _square(pos, qty - keep, "CARRY_FORWARD_PARTIAL", mark)
                except Exception:  # noqa: BLE001
                    logger.exception("cf_partial_square_failed", extra={"position_id": str(pos.id)})
                    ok = False
                if not ok:
                    out["skipped"] += 1
                    continue
                out["trimmed"] += 1
                # The partial close changed qty / margin — never save the stale doc.
                pos = await Position.get(pos.id)
                if pos is None or pos.status != PositionStatus.OPEN:
                    continue
            carry_list.append((pos, s, mark))

        deferred = []
        for pos, s, mark in carry_list:
            try:
                if not await _carry(pos, s, mark):
                    deferred.append((pos, s, mark))
            except Exception:  # noqa: BLE001
                logger.exception("cf_carry_failed", extra={"position_id": str(pos.id)})
                deferred.append((pos, s, mark))
        # Retry once (cash may have been locked by legs squared after it).
        # Still unfunded → the plan's estimate was off (30-Oct J4MP6E: option
        # brokerage under-priced, a planned carry squared whole): carry what
        # the cash covers NOW and square only the rest. Nothing fits → square
        # whole. Never leave a position MIS overnight at intraday leverage
        # with half the margin it needs.
        for pos, s, mark in deferred:
            ok = False
            fresh = None
            try:
                fresh = await Position.get(pos.id)
                ok = fresh is None or fresh.status != PositionStatus.OPEN or await _carry(fresh, s, mark)
                if not ok:
                    w_now = await wallet_service.get_or_create(fresh.user_id)
                    qty = to_decimal(abs(fresh.quantity))
                    step = carry_step(s.get("min_lot"), fresh.instrument.lot_size)
                    keep = affordable_carry(
                        qty,
                        to_decimal(w_now.available_balance) + to_decimal(w_now.credit_limit),
                        to_decimal(fresh.margin_used),
                        overnight_margin(s, qty, mark, fresh.instrument.lot_size, position_is_usd(fresh)),
                        step,
                    )
                    logger.warning(
                        "cf_carry_resized_to_cash",
                        extra={"position_id": str(fresh.id), "qty": str(qty), "keep": str(keep)},
                    )
                    if keep >= step and await _square(fresh, qty - keep, "CARRY_FORWARD_PARTIAL", mark):
                        out["trimmed"] += 1
                        fresh = await Position.get(fresh.id)
                        ok = fresh is None or fresh.status != PositionStatus.OPEN or await _carry(fresh, s, mark)
            except Exception:  # noqa: BLE001
                logger.exception("cf_carry_retry_failed", extra={"position_id": str(pos.id)})
            if not ok:
                await _square_whole(fresh or pos, "CARRY_FORWARD_FAIL", mark)

    if dry_run:
        return out

    for uid, lines in closed.items():
        await _notify_user(
            uid,
            "Positions squared off at end-of-day carry-forward",
            f"Squared off: {', '.join(lines)}. Everything else was carried forward. "
            "Details: Positions → Closed.",
            "SQUAREOFF",
        )

    # ── 4. Reconcile + verify ──────────────────────────────────────────────
    for uid in touched_users:
        try:
            await wallet_service.recompute_used_margin(uid)
        except Exception:  # noqa: BLE001
            logger.exception("cf_used_margin_reconcile_failed", extra={"user_id": str(uid)})

    try:
        await cache_delete_pattern("netting_eff:*")
    except Exception:  # noqa: BLE001
        pass

    if (out["force_closed"] or out["trimmed"]) and phantom_before:
        try:
            await wallet_service.net_phantom_settlement_for_users(phantom_before)
        except Exception:  # noqa: BLE001
            pass

    # Same (user, token) can now hold two NRML rows (an older carry + today's
    # flipped leg) — fold them into one, exactly like the weekly reopen does.
    for _uid in converted_user_ids:
        try:
            await consolidate_open_positions(_uid)
        except Exception:  # noqa: BLE001
            logger.exception("intraday_to_carry_consolidate_failed user=%s", _uid)

    left = await Position.find(
        {
            "status": PositionStatus.OPEN.value,
            "product_type": _PT.MIS.value,
            "instrument.segment": {"$in": list(segment_set)},
        }
    ).to_list()
    left = [p for p in left if str(p.instrument.token) not in expiring]
    out["left_in_mis"] = len(left)
    for p in left:
        logger.warning(
            "cf_left_in_mis",
            extra={"position_id": str(p.id), "user_id": str(p.user_id), "symbol": p.instrument.symbol},
        )
    return out


# Module-level kill switch + state — same pattern as risk_enforcer_loop.
_intraday_loop_stop = False
_last_rollover_day: dict[str, str] = {}


def stop_intraday_to_carry_loop() -> None:
    global _intraday_loop_stop
    _intraday_loop_stop = True


async def settle_expiring_today(segment_group: frozenset[str] | set[str]) -> dict[str, int]:
    """Expiry-day auto-settlement.

    At a segment group's close (driven by `intraday_to_carry_loop`), force-close
    EVERY open position whose instrument EXPIRES TODAY, at its live close price
    (the clearing price). Expiring contracts must NOT carry forward — they settle
    on the expiry day itself, not the day-after cleanup sweep. Reuses
    `settle_expired_position` (books realized P&L, releases margin, flips CLOSED;
    idempotent). Returns counts.
    """
    import logging as _logging

    from app.services import market_data_service as _mds

    _log = _logging.getLogger(__name__)
    seg = list(segment_group)

    open_pos = await Position.find(
        {"status": PositionStatus.OPEN.value, "segment_type": {"$in": seg}}
    ).to_list()
    if not open_pos:
        return {"settled": 0, "instruments": 0}

    expiring = await _tokens_expiring_today(open_pos)
    if not expiring:
        return {"settled": 0, "instruments": 0}

    settled = 0
    for p in open_pos:
        if str(p.instrument.token or "") not in expiring:
            continue
        # Clearing price = the live LTP at close; settle_expired_position falls
        # back to the position's frozen ltp if the token no longer ticks.
        px = None
        try:
            _l = await _mds.get_ltp(p.instrument.token)
            if _l:
                px = to_decimal(_l)
        except Exception:  # noqa: BLE001
            px = None
        try:
            if await settle_expired_position(p, settlement_price=px, reason="EXPIRY_SETTLED") == "settled":
                settled += 1
        except Exception:  # noqa: BLE001
            _log.exception("expiry_day_settle_position_failed", extra={"position_id": str(p.id)})
    _log.info("expiry_day_settled", extra={"instruments": len(expiring), "settled": settled})
    return {"settled": settled, "instruments": len(expiring)}


async def intraday_to_carry_loop(interval_sec: float = 60.0) -> None:
    """Wake every minute; once per IST day per segment group, at its sweep
    time, run `convert_intraday_to_carry` against that group.

        • NSE/BSE/F&O → 15:41 (NSE_BSE_ROLLOVER, operator-set), after
          the 15:30 close's last ticks
        • MCX         → close + 1 min
        • Forex / US stocks / indices / commodity CFDs → 03:30, Tue-Sat
          (the Mon-Fri sessions' close)
        • Crypto      → 03:30, every day

    Weekends and the exchange's full-day holidays are skipped (not for the
    international markets or crypto, which keep neither). The "done
    today" marker is persisted in Redis as well as memory, so a restart
    after the close never sweeps the same book a second time.
    """
    import asyncio as _asyncio
    import logging as _logging
    from datetime import time as _time

    from app.core.redis_client import cache_get, cache_set
    from app.models._base import Exchange as _Exchange
    from app.models.holiday import TradingHoliday as _TradingHoliday
    from app.utils.time_utils import (
        CRYPTO_SEGMENTS,
        INTL_ROLLOVER,
        INTL_SEGMENTS,
        INDIAN_EQUITY_FNO_SEGMENTS,
        MCX_CLOSE,
        NSE_BSE_ROLLOVER,
        MCX_SEGMENTS,
        now_ist,
    )

    _log = _logging.getLogger(__name__)
    global _intraday_loop_stop
    _intraday_loop_stop = False

    groups = (
        ("INDIAN_EQUITY_FNO", INDIAN_EQUITY_FNO_SEGMENTS, NSE_BSE_ROLLOVER),
        ("MCX", MCX_SEGMENTS, rollover_fire_time(MCX_CLOSE, 1)),
        ("INTL", INTL_SEGMENTS, INTL_ROLLOVER),
        ("CRYPTO", CRYPTO_SEGMENTS, INTL_ROLLOVER),
    )

    async def _done(group: str, day: str) -> bool:
        if _last_rollover_day.get(group) == day:
            return True
        try:
            if await cache_get(f"cf_rollover_done:{group}:{day}"):
                _last_rollover_day[group] = day
                return True
        except Exception:  # noqa: BLE001
            _log.exception("cf_rollover_marker_read_failed", extra={"group": group})
        return False

    async def _mark_done(group: str, day: str) -> None:
        _last_rollover_day[group] = day
        try:
            await cache_set(f"cf_rollover_done:{group}:{day}", {"done": True}, ttl_sec=3 * 86400)
        except Exception:  # noqa: BLE001
            _log.exception("cf_rollover_marker_write_failed", extra={"group": group})
    # Primary exchange per group, for the full-day-holiday guard below.
    _group_exchange = {
        "INDIAN_EQUITY_FNO": _Exchange.NSE,
        "MCX": _Exchange.MCX,
    }

    async def _holiday(group: str, day: Any) -> Any:
        """The group's full-day exchange holiday on `day`, if any. FAIL-OPEN:
        a lookup error reads as no holiday, so a guard bug can never
        suppress a real EOD sweep."""
        try:
            _exch = _group_exchange.get(group)
            if _exch is not None:
                return await _TradingHoliday.find_one(
                    _TradingHoliday.holiday_date == day,
                    _TradingHoliday.exchange == _exch,
                    _TradingHoliday.is_full_day == True,  # noqa: E712
                )
        except Exception:  # noqa: BLE001
            _log.exception("cf_holiday_lookup_failed", extra={"group": group})
        return None

    # Low-carry-margin warning lead: NSE/F&O warns at 15:15 for the 15:41
    # sweep (15 min before the 15:30 close), MCX / intl ~25 min before theirs.
    # ponytail: assumes every fire time is after 00:26 (all are) — an earlier
    # one would make rollover_fire_time's negative divmod raise.
    warn_lead_min = 26

    while not _intraday_loop_stop:
        try:
            now = now_ist()
            from app.utils.time_utils import muhurat_window as _mw

            _mu = _mw(now.date())  # Muhurat day: roll at the session close
            day_key = now.strftime("%Y%m%d")
            for group_name, group_set, close_at in groups:
                fire_at = rollover_fire_at(group_name, close_at, now.date(), _mu[1] if _mu else None)
                if fire_at is not None and now.time() < fire_at:
                    # Before the sweep: once a day, warn users whose funds
                    # won't cover tonight's carry (a dry run of the same plan).
                    warn_key = f"{group_name}:warn"
                    warn_at = rollover_fire_time(fire_at, -warn_lead_min)
                    if now.time() >= warn_at and not await _done(warn_key, day_key):
                        # Marked first: a failing run never re-warns every minute.
                        await _mark_done(warn_key, day_key)
                        if await _holiday(group_name, now.date()) is None:
                            await convert_intraday_to_carry(group_set, dry_run=True)
                    continue
                if fire_at is None or await _done(group_name, day_key):
                    continue
                # Full-day exchange holiday → market never opened, so
                # nothing should roll or be squared off today. Mark the
                # day done so we don't re-check every minute.
                holiday = await _holiday(group_name, now.date())
                if holiday is not None:
                    await _mark_done(group_name, day_key)
                    _log.info(
                        "intraday_to_carry_skipped_holiday",
                        extra={"group": group_name, "date": day_key},
                    )
                    continue
                # Expiry-day settlement FIRST — close every open position
                # on an instrument expiring TODAY at its close/clearing
                # price, so an expiring contract is never carried forward.
                try:
                    exp_summary = await settle_expiring_today(group_set)
                    if exp_summary.get("settled"):
                        _log.info(
                            "expiry_day_settled_group",
                            extra={"group": group_name, **exp_summary},
                        )
                except Exception:  # noqa: BLE001
                    _log.exception(
                        "expiry_day_settle_failed", extra={"group": group_name}
                    )
                summary = await convert_intraday_to_carry(group_set)
                await _mark_done(group_name, day_key)
                _log.info(
                    "intraday_to_carry_rolled",
                    extra={"group": group_name, **summary},
                )
        except Exception:  # noqa: BLE001
            _log.exception("intraday_to_carry_loop_failed")
        try:
            await _asyncio.sleep(interval_sec)
        except _asyncio.CancelledError:
            return


async def consolidate_open_positions(user_id: PydanticObjectId | str) -> int:
    """Collapse fragmented OPEN positions to at most ONE per (token, product).

    `apply_fill` already merges same-instrument fills into a single position,
    but the weekly-settlement reopen creates a fresh doc per settled position
    (it never nets same-instrument ones), so a user can end up with the same
    stock split across many rows. This folds them back:

      • same-side lots → one weighted-avg position;
      • a BUY+SELL mix on the same instrument → net, and the overlapping qty
        realises P&L to the wallet (same formula a close uses). Right after a
        settlement every lot is at the identical settlement price, so that
        offset P&L is 0 — this stays money-neutral in the settlement path.

    Idempotent: a user with no duplicates is a no-op. Called at the end of the
    weekly-settlement batch so the reopen can never leave positions fragmented.
    Returns the number of (token, product) groups collapsed.
    """
    from collections import defaultdict

    uid = PydanticObjectId(str(user_id))
    opens = await Position.find(
        Position.user_id == uid,
        Position.status == PositionStatus.OPEN,
    ).to_list()

    groups: dict[tuple, list[Position]] = defaultdict(list)
    for p in opens:
        groups[(p.instrument.token, p.product_type.value)].append(p)

    def _wavg(lots: list[Position], qty_abs: float) -> Decimal:
        if qty_abs <= 0:
            return ZERO
        s = ZERO
        for p in lots:
            s += to_decimal(p.avg_price) * to_decimal(abs(float(p.quantity or 0)))
        return s / to_decimal(qty_abs)

    merged = 0
    for _key, lots in groups.items():
        if len(lots) <= 1:
            continue
        buys = [p for p in lots if float(p.quantity or 0) > 0]
        sells = [p for p in lots if float(p.quantity or 0) < 0]
        buy_qty = sum(float(p.quantity or 0) for p in buys)
        sell_qty = sum(-float(p.quantity or 0) for p in sells)
        if buy_qty <= 0 and sell_qty <= 0:
            continue

        buy_avg = quantize_basis(_wavg(buys, buy_qty))
        sell_avg = quantize_basis(_wavg(sells, sell_qty))
        offset = min(buy_qty, sell_qty)
        realized = (
            quantize_money((sell_avg - buy_avg) * to_decimal(offset)) if offset > 0 else ZERO
        )
        net_signed = buy_qty - sell_qty
        keep = min(lots, key=lambda p: p.opened_at or p.id.generation_time)

        # Book the offset's realised P&L (0 for same-side / same-price groups).
        if realized != ZERO:
            from app.core.exceptions import InsufficientFundsError
            from app.models.transaction import TransactionType
            from app.services import wallet_service

            narr = f"Auto-consolidate {lots[0].instrument.symbol}: netted offset {offset}"
            try:
                await wallet_service.adjust(
                    uid, realized, transaction_type=TransactionType.PNL,
                    narration=narr, reference_type="POSITION_DEFRAG",
                    reference_id=str(keep.id),
                )
            except InsufficientFundsError:
                if realized < ZERO:
                    await wallet_service.force_debit(
                        uid, -realized, transaction_type=TransactionType.PNL,
                        narration=f"{narr} (shortfall → outstanding)",
                        reference_type="POSITION_DEFRAG", reference_id=str(keep.id),
                    )
                else:
                    raise

        if net_signed == 0:
            for p in lots:
                await p.delete()
        else:
            net_side_lots = buys if net_signed > 0 else sells
            net_side_qty = buy_qty if net_signed > 0 else sell_qty
            net_side_margin = sum((to_decimal(p.margin_used or 0) for p in net_side_lots), ZERO)
            net_margin = (
                quantize_money(net_side_margin * to_decimal(abs(net_signed)) / to_decimal(net_side_qty))
                if net_side_qty > 0 else ZERO
            )
            largest = max(net_side_lots, key=lambda p: abs(float(p.quantity or 0)))
            keep.quantity = net_signed
            keep.opened_side = OrderAction.BUY if net_signed > 0 else OrderAction.SELL
            keep.avg_price = Decimal128(str(buy_avg if net_signed > 0 else sell_avg))
            keep.margin_used = Decimal128(str(net_margin))
            keep.realized_pnl = Decimal128("0")
            keep.opening_quantity = abs(net_signed)
            keep.stop_loss = largest.stop_loss
            keep.target = largest.target
            await keep.save()
            for p in lots:
                if p.id != keep.id:
                    await p.delete()
        merged += 1

    if merged:
        try:
            from app.services import wallet_service
            await wallet_service.recompute_used_margin(uid)
        except Exception:  # noqa: BLE001
            logger.exception("consolidate_recompute_margin_failed user=%s", uid)
        logger.info("consolidated_open_positions user=%s groups=%s", uid, merged)
    return merged
