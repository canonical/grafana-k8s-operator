#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Grafana's database write path while PostgreSQL pods are destroyed.

Three Grafana units share a three-unit PostgreSQL cluster. Every Grafana unit is
hammered with writes (``POST /api/orgs`` inserts a row in the shared database) while
a PostgreSQL pod is deleted, and for a while afterwards.

Two scenarios are exercised:
- a *replica* pod is deleted: the primary is untouched, so no write may fail at all;
- the *primary* pod is deleted: Patroni needs to promote a replica, so writes may fail
  during the failover, but only for a bounded time, and must work again afterwards.

In both cases every write acknowledged by a Grafana unit must be readable from all
Grafana units once the dust settles.
"""

import asyncio
import logging
import math
import time
from dataclasses import dataclass
from typing import Dict, List, Tuple

import aiohttp
import pytest
import sh
from helpers import grafana_password, oci_image, unit_address
from tenacity import retry, stop_after_attempt, wait_fixed
from workload import Grafana

logger = logging.getLogger(__name__)

GRAFANA = "grafana"
POSTGRESQL = "postgresql"
UNITS = 3

# Seconds of writes before the pod is deleted, to prove the writes work to begin with.
BASELINE = 10
# Seconds of writes after the database is fully recovered.
SETTLE = 20
WRITE_INTERVAL = 1
REQUEST_TIMEOUT = 5
# Longest tolerated stretch without a successful write from a Grafana unit when the
# primary is deleted (Patroni failover + Grafana re-establishing its connections).
PRIMARY_FAILOVER_BUDGET = 120

grafana_resources = {
    "grafana-image": oci_image("./charmcraft.yaml", "grafana-image"),
}


@dataclass(frozen=True)
class Write:
    """Outcome of one attempt to write to the database through Grafana."""

    at: float  # time.monotonic() when the attempt started
    unit: str  # Grafana unit the write went through
    org_name: str
    ok: bool
    detail: str


@pytest.fixture(scope="module")
async def grafana_clients(ops_test) -> Dict[str, Grafana]:
    """One API client per Grafana unit, keyed by unit name."""
    password = await grafana_password(ops_test, GRAFANA)
    return {
        f"{GRAFANA}/{i}": Grafana(host=await unit_address(ops_test, GRAFANA, i), pw=password)
        for i in range(UNITS)
    }


async def _write_org(
    session: aiohttp.ClientSession, unit: str, client: Grafana, org_name: str
) -> Write:
    """Create an org: a write to the Grafana database."""
    started = time.monotonic()
    try:
        async with session.post(f"{client.base_uri}/api/orgs", json={"name": org_name}) as resp:
            body = await resp.text()
            write = Write(started, unit, org_name, resp.status == 200, f"{resp.status} {body[:200]}")
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        write = Write(started, unit, org_name, False, f"{type(e).__name__}: {e}")
    # A timeline of every attempt: when, through which unit, what came back, which row.
    logger.info(
        "write t=%.1f unit=%s org=%s %s: %s",
        write.at,
        unit,
        org_name,
        "ok" if write.ok else "FAILED",
        write.detail,
    )
    return write


async def _writer(unit: str, client: Grafana, prefix: str, stop: asyncio.Event) -> List[Write]:
    """Keep writing through one Grafana unit until told to stop."""
    writes: List[Write] = []
    # Short timeout: a dead TCP connection to the deleted primary must not hang the loop and
    # hide the actual length of the outage.
    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
    async with aiohttp.ClientSession(headers=client.headers, timeout=timeout) as session:
        while not stop.is_set():
            writes.append(await _write_org(session, unit, client, f"{prefix}-{len(writes)}"))
            try:
                await asyncio.wait_for(stop.wait(), WRITE_INTERVAL)
            except asyncio.TimeoutError:
                pass
    return writes


def _longest_outage(writes: List[Write]) -> float:
    """Longest stretch (seconds) between a first failed write and the next good one.

    Infinite if the writes never recovered.
    """
    longest = 0.0
    outage_start = None
    for write in writes:
        if write.ok and outage_start is not None:
            longest = max(longest, write.at - outage_start)
            outage_start = None
        elif not write.ok and outage_start is None:
            outage_start = write.at
    return math.inf if outage_start is not None else longest


@retry(stop=stop_after_attempt(10), wait=wait_fixed(10), reraise=True)
async def _get_primary(ops_test) -> str:
    """Name of the PostgreSQL unit that is currently the primary."""
    for unit in ops_test.model.applications[POSTGRESQL].units:
        action = await unit.run_action("get-primary")
        action = await action.wait()
        primary = action.results.get("primary", "None")
        if primary != "None":
            return primary
    raise RuntimeError("PostgreSQL reports no primary")


async def _wait_for_cluster_recovered(ops_test) -> None:
    await ops_test.model.wait_for_idle(
        apps=[POSTGRESQL],
        status="active",
        wait_for_exact_units=UNITS,
        timeout=1200,
        idle_period=30,
    )
    await _get_primary(ops_test)


async def _delete_pod_under_write_load(
    ops_test, clients: Dict[str, Grafana], victim: str, prefix: str
) -> Tuple[Dict[str, List[Write]], float]:
    """Delete the pod of a PostgreSQL unit while all Grafana units are being written to.

    Returns the writes attempted through each Grafana unit, and the `time.monotonic()`
    at which the deletion started (to be compared with `Write.at`).
    """
    pod = victim.replace("/", "-")
    stop = asyncio.Event()
    writers = {
        unit: asyncio.create_task(_writer(unit, client, f"{prefix}-{unit.replace('/', '')}", stop))
        for unit, client in clients.items()
    }
    try:
        await asyncio.sleep(BASELINE)

        killed_at = time.monotonic()
        logger.info("Deleting pod %s", pod)
        # Blocks until the pod is gone (termination grace period included), so run it off
        # the event loop to keep the writers going throughout.
        await asyncio.to_thread(
            sh.kubectl.delete.pod, pod, namespace=ops_test.model_name  # type: ignore
        )
        logger.info("Pod %s is gone, waiting for PostgreSQL to recover", pod)

        await _wait_for_cluster_recovered(ops_test)
        await asyncio.sleep(SETTLE)
    finally:
        stop.set()
        results = dict(zip(writers, await asyncio.gather(*writers.values())))

    return results, killed_at


async def _assert_acked_writes_are_readable(clients: Dict[str, Grafana], acked: List[str]):
    """Every acknowledged write must be visible through every Grafana unit (read path)."""
    for unit, client in clients.items():
        found = set()
        async with aiohttp.ClientSession(
            headers=client.headers, timeout=aiohttp.ClientTimeout(total=30)
        ) as session:
            for page in range(1000):  # Grafana's org search pages are 0-based
                async with session.get(
                    f"{client.base_uri}/api/orgs", params={"perpage": 100, "page": page}
                ) as resp:
                    assert resp.status == 200, f"{unit}: GET /api/orgs -> {resp.status}"
                    new = {org["name"] for org in await resp.json()} - found
                if not new:
                    break
                found |= new
        missing = set(acked) - found
        assert not missing, f"{unit} cannot read {len(missing)} acknowledged writes, e.g. {sorted(missing)[:5]}"


async def _assert_grafana_healthy(ops_test, clients: Dict[str, Grafana]):
    await ops_test.model.wait_for_idle(
        apps=[GRAFANA], status="active", wait_for_exact_units=UNITS, timeout=600, idle_period=30
    )
    for unit, client in clients.items():
        assert await asyncio.wait_for(client.is_ready(), 60), f"{unit}: database not ok"


@pytest.mark.abort_on_fail
async def test_deploy_three_grafana_three_postgresql(ops_test, grafana_charm):
    await asyncio.gather(
        ops_test.model.deploy(
            grafana_charm,
            resources=grafana_resources,
            application_name=GRAFANA,
            num_units=UNITS,
            trust=True,
        ),
        ops_test.model.deploy(
            "postgresql-k8s",
            application_name=POSTGRESQL,
            channel="16/stable",
            num_units=UNITS,
            trust=True,
        ),
    )
    await ops_test.model.add_relation(f"{GRAFANA}:pgsql", f"{POSTGRESQL}:database")
    await asyncio.gather(
        ops_test.model.wait_for_idle(
            apps=[GRAFANA],
            status="active",
            wait_for_exact_units=UNITS,
            timeout=1800,
            idle_period=30,
            raise_on_error=False,
        ),
        ops_test.model.wait_for_idle(
            apps=[POSTGRESQL],
            status="active",
            wait_for_exact_units=UNITS,
            timeout=1800,
            idle_period=30,
        ),
    )
    await ops_test.model.wait_for_idle(
        apps=[GRAFANA, POSTGRESQL], status="active", timeout=600, idle_period=30
    )


@pytest.mark.abort_on_fail
async def test_writes_through_every_unit_are_shared(ops_test, grafana_clients):
    """Sanity check: a write through any Grafana unit is readable through all of them."""
    writes = []
    for unit, client in grafana_clients.items():
        async with aiohttp.ClientSession(
            headers=client.headers, timeout=aiohttp.ClientTimeout(total=30)
        ) as session:
            writes.append(
                await _write_org(session, unit, client, f"sanity-{unit.replace('/', '')}")
            )
    assert all(w.ok for w in writes), [w.detail for w in writes if not w.ok]
    await _assert_acked_writes_are_readable(grafana_clients, [w.org_name for w in writes])


@pytest.mark.abort_on_fail
async def test_writes_survive_replica_pod_deletion(ops_test, grafana_clients):
    primary = await _get_primary(ops_test)
    replica = next(
        u.name for u in ops_test.model.applications[POSTGRESQL].units if u.name != primary
    )
    logger.info("Primary is %s, deleting replica %s", primary, replica)

    results, _ = await _delete_pod_under_write_load(
        ops_test, grafana_clients, replica, "replica"
    )

    # The primary is untouched: not a single write may fail, before, during or after.
    failed = [(unit, w.detail) for unit, ws in results.items() for w in ws if not w.ok]
    assert not failed, f"{len(failed)} writes failed, e.g. {failed[:3]}"

    await _assert_grafana_healthy(ops_test, grafana_clients)
    await _assert_acked_writes_are_readable(
        grafana_clients, [w.org_name for ws in results.values() for w in ws]
    )


@pytest.mark.abort_on_fail
async def test_writes_survive_primary_pod_deletion(ops_test, grafana_clients):
    primary = await _get_primary(ops_test)
    logger.info("Deleting primary %s", primary)

    results, killed_at = await _delete_pod_under_write_load(
        ops_test, grafana_clients, primary, "primary"
    )

    for unit, writes in results.items():
        before = [w for w in writes if w.at < killed_at]
        assert before and all(w.ok for w in before), f"{unit}: writes failed before the deletion"

        # Grafana must keep serving writes: any gap is bounded by the failover time...
        outage = _longest_outage(writes)
        logger.info("%s: %d writes, longest write outage %.1fs", unit, len(writes), outage)
        assert outage <= PRIMARY_FAILOVER_BUDGET, f"{unit}: no write succeeded for {outage:.0f}s"

        # ...and writes must be back to normal once the cluster is healthy again.
        tail = writes[-SETTLE // (WRITE_INTERVAL * 2) :]
        failed = [w.detail for w in tail if not w.ok]
        assert not failed, f"{unit}: writes still failing after recovery: {failed[:3]}"

    # A different unit must have been elected, i.e. the write path really failed over.
    new_primary = await _get_primary(ops_test)
    logger.info("Primary moved from %s to %s", primary, new_primary)
    assert new_primary != primary, f"{primary} is still the primary after its pod was deleted"

    await _assert_grafana_healthy(ops_test, grafana_clients)
    await _assert_acked_writes_are_readable(
        grafana_clients, [w.org_name for ws in results.values() for w in ws if w.ok]
    )
