"""The risk sweep runs in its own service (PROCESS_ROLE=risk); the web workers
(PROCESS_ROLE=web) only stand by for it.

- A web worker takes no risk shard while the service's heartbeat is fresh,
  and does once it has been gone a minute.
- A web worker running a shard hands it back when the heartbeat returns.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

from app import main
from app.services import risk_enforcer


def _service_last_seen(ago_sec: float):
    return patch.object(main, "_risk_service_seen", time.monotonic() - ago_sec)


def test_a_web_worker_stands_by_while_the_risk_service_beats():
    try:
        with _service_last_seen(5):
            assert main._risk_backup_admit(0) is False
        with _service_last_seen(61):
            assert main._risk_backup_admit(0) is True
    finally:
        main._risk_shard_release(0)


async def test_a_web_worker_hands_the_shard_back_when_the_service_returns():
    async def sweep():
        risk_enforcer._running_shards.add(7)
        while 7 in risk_enforcer._running_shards:  # noqa: ASYNC110 — as the real sweep
            await asyncio.sleep(0.01)

    with patch.object(main, "_RISK_SERVICE_BEAT_SEC", 0.01), _service_last_seen(120):
        run = asyncio.create_task(main._risk_backup_run(7, sweep))
        await asyncio.sleep(0.05)
        assert not run.done() and 7 in risk_enforcer._running_shards  # sweeping for it
        main._risk_service_seen = time.monotonic()  # the service is back
        await asyncio.wait_for(run, 1)
    assert 7 not in risk_enforcer._running_shards
