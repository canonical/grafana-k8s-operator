#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Grafana's database writes while a PostgreSQL pod is deleted.

Three Grafana units share a three-unit PostgreSQL cluster. Locust creates orgs (database
writes) through every Grafana unit while a PostgreSQL pod is deleted:
- replica pod: the primary is untouched, so no write may fail;
- primary pod: Patroni has to promote a replica, so writes may fail for a bounded time.

Afterwards, writes must succeed again, and every acknowledged write must be readable through
every Grafana unit.
"""

import logging
import time
from pathlib import Path
from typing import List

import jubilant
import pytest
import sh
from helpers import (
    WRITE_INTERVAL_SECONDS,
    OrgWriteLoad,
    WriteLoadResult,
    create_org_at,
    grafana_url,
    is_database_ok_at,
    list_org_names_at,
    oci_image,
)
from tenacity import retry, stop_after_attempt, wait_fixed

logger = logging.getLogger(__name__)

GRAFANA = "grafana"
POSTGRESQL = "postgresql"
UNITS = 3

# Time of writes before the pod is deleted.
BASELINE_SECONDS = 10
# Time of writes after the database has recovered.
SETTLE_SECONDS = 20
# Longest tolerated outage of the writes when the primary is deleted.
PRIMARY_FAILOVER_BUDGET_SECONDS = 120
# Each Grafana unit is written to at most once per WRITE_INTERVAL_SECONDS.
MAX_FAILED_WRITES_PER_UNIT_ON_PRIMARY_DELETION = (
    PRIMARY_FAILOVER_BUDGET_SECONDS // WRITE_INTERVAL_SECONDS
)

RESOURCES = {
    "grafana-image": oci_image("./charmcraft.yaml", "grafana-image"),
}


@pytest.fixture(scope="module")
def juju(ops_test) -> jubilant.Juju:
    return jubilant.Juju(model=ops_test.model.name)


@pytest.fixture(scope="module")
def admin_password(juju: jubilant.Juju) -> str:
    return juju.run(f"{GRAFANA}/leader", "get-admin-password").results["admin-password"]


@pytest.fixture(scope="module")
def unit_urls(juju: jubilant.Juju) -> List[str]:
    """Base URL of the API of every Grafana unit."""
    units = juju.status().apps[GRAFANA].units
    return [grafana_url(unit.address) for unit in units.values()]


def _all_active_with_all_units(status: jubilant.Status, *apps: str) -> bool:
    return all(len(status.apps[app].units) == UNITS for app in apps) and (
        jubilant.all_active(status, *apps) and jubilant.all_agents_idle(status, *apps)
    )


@retry(stop=stop_after_attempt(10), wait=wait_fixed(10), reraise=True)
def _get_primary(juju: jubilant.Juju) -> str:
    """Name of the PostgreSQL unit that is currently the primary."""
    for unit in juju.status().apps[POSTGRESQL].units:
        primary = juju.run(unit, "get-primary").results.get("primary", "None")
        if primary != "None":
            return primary
    raise RuntimeError("PostgreSQL reports no primary")


def _delete_pod_while_writing(
    juju: jubilant.Juju, load: OrgWriteLoad, postgresql_unit: str
) -> WriteLoadResult:
    """Delete a PostgreSQL pod, with writes going on from before until PostgreSQL recovered."""
    pod = postgresql_unit.replace("/", "-")
    with load:
        time.sleep(BASELINE_SECONDS)
        logger.info("Deleting pod %s", pod)
        sh.kubectl.delete.pod(pod, namespace=juju.model)  # type: ignore
        juju.wait(
            lambda status: _all_active_with_all_units(status, POSTGRESQL), delay=10, timeout=1200
        )
        _get_primary(juju)
    assert load.result
    return load.result


def _write_for_a_while(load: OrgWriteLoad) -> WriteLoadResult:
    with load:
        time.sleep(SETTLE_SECONDS)
    assert load.result
    return load.result


def _assert_acknowledged_writes_are_readable(
    unit_urls: List[str], admin_password: str, org_prefix: str, *results: WriteLoadResult
):
    """Grafana must have stored every org it acknowledged, and show it through every unit."""
    acknowledged = sum(result.successes for result in results)
    for url in unit_urls:
        orgs = [n for n in list_org_names_at(url, admin_password) if n.startswith(org_prefix)]
        assert len(orgs) >= acknowledged, f"{url} shows {len(orgs)} of {acknowledged} orgs"


@pytest.mark.abort_on_fail
def test_deploy_three_grafana_three_postgresql(juju: jubilant.Juju, grafana_charm: Path):
    juju.deploy(grafana_charm, GRAFANA, num_units=UNITS, resources=RESOURCES, trust=True)
    juju.deploy("postgresql-k8s", POSTGRESQL, channel="16/stable", num_units=UNITS, trust=True)
    juju.integrate(f"{GRAFANA}:pgsql", f"{POSTGRESQL}:database")
    juju.wait(
        lambda status: _all_active_with_all_units(status, GRAFANA, POSTGRESQL),
        delay=10,
        timeout=1800,
    )


@pytest.mark.abort_on_fail
def test_writes_through_every_unit_are_shared(unit_urls: List[str], admin_password: str):
    """A write through any Grafana unit is readable through all of them, i.e. none uses SQLite."""
    org_names = [f"sanity-{i}" for i in range(len(unit_urls))]
    for url, org_name in zip(unit_urls, org_names):
        create_org_at(url, admin_password, org_name)
    for url in unit_urls:
        assert set(org_names) <= list_org_names_at(url, admin_password)


@pytest.mark.abort_on_fail
def test_replica_pod_deletion_is_inconsequential(
    juju: jubilant.Juju, unit_urls: List[str], admin_password: str, tmp_path: Path
):
    primary = _get_primary(juju)
    replica = next(unit for unit in juju.status().apps[POSTGRESQL].units if unit != primary)

    load = OrgWriteLoad(unit_urls, admin_password, "replica", tmp_path)
    during = _delete_pod_while_writing(juju, load, replica)
    after = _write_for_a_while(OrgWriteLoad(unit_urls, admin_password, "replica-after", tmp_path))

    assert during.failures == 0, during.errors
    assert after.failures == 0, after.errors
    assert all(is_database_ok_at(url) for url in unit_urls)
    _assert_acknowledged_writes_are_readable(unit_urls, admin_password, "replica", during, after)


@pytest.mark.abort_on_fail
def test_primary_pod_deletion_causes_only_a_short_outage(
    juju: jubilant.Juju, unit_urls: List[str], admin_password: str, tmp_path: Path
):
    primary = _get_primary(juju)

    load = OrgWriteLoad(unit_urls, admin_password, "primary", tmp_path)
    during = _delete_pod_while_writing(juju, load, primary)
    after = _write_for_a_while(OrgWriteLoad(unit_urls, admin_password, "primary-after", tmp_path))

    for url, stats in during.per_unit.items():
        logger.info("%s: %d of %d writes failed", url, stats.failures, stats.attempts)
    logger.info("Write errors: %s", during.errors)
    for url, stats in during.per_unit.items():
        assert stats.failures <= MAX_FAILED_WRITES_PER_UNIT_ON_PRIMARY_DELETION, (
            f"{url}: {stats.failures} of {stats.attempts} writes failed, {during.errors}"
        )
    assert after.failures == 0, after.errors
    assert _get_primary(juju) != primary, "PostgreSQL did not fail over to another unit"
    assert all(is_database_ok_at(url) for url in unit_urls)
    _assert_acknowledged_writes_are_readable(unit_urls, admin_password, "primary", during, after)
