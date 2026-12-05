#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Grafana against a PostgreSQL database with TLS enabled.

With TLS enabled, postgresql-k8s only allows TLS connections (hostssl pg_hba rules),
so a healthy Grafana database connection proves the connection is encrypted.
"""

import asyncio
import configparser
import logging

import pytest
from helpers import check_grafana_is_ready, oci_image

logger = logging.getLogger(__name__)

GRAFANA = "grafana"
POSTGRESQL = "postgresql"
CA = "ca"
UNITS = 2
CONFIG_PATH = "/etc/grafana/grafana-config.ini"
DB_CA_CERT_PATH = "/etc/grafana/database-ca.crt"

grafana_resources = {
    "grafana-image": oci_image("./charmcraft.yaml", "grafana-image"),
}


@pytest.mark.abort_on_fail
async def test_deploy_with_tls_database(ops_test, grafana_charm):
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
            trust=True,
        ),
        ops_test.model.deploy(
            "self-signed-certificates",
            application_name=CA,
            channel="1/stable",
        ),
    )

    # Enable TLS on the database before Grafana connects to it
    await ops_test.model.add_relation(f"{POSTGRESQL}:client-certificates", CA)
    await ops_test.model.wait_for_idle(
        apps=[POSTGRESQL, CA], status="active", timeout=1200, idle_period=30
    )

    await ops_test.model.add_relation(f"{GRAFANA}:pgsql", f"{POSTGRESQL}:database")
    await asyncio.gather(
        ops_test.model.wait_for_idle(
            apps=[GRAFANA],
            status="active",
            wait_for_exact_units=UNITS,
            timeout=1200,
            idle_period=30,
            raise_on_error=False,
        ),
        ops_test.model.wait_for_idle(
            apps=[POSTGRESQL], status="active", timeout=1200, idle_period=30
        ),
    )
    await ops_test.model.wait_for_idle(
        apps=[GRAFANA, POSTGRESQL], status="active", timeout=600, idle_period=30
    )


@pytest.mark.abort_on_fail
async def test_grafana_verifies_database_certificate(ops_test):
    for i in range(UNITS):
        unit_name = f"{GRAFANA}/{i}"
        rc, stdout, stderr = await ops_test.juju(
            "ssh", "--container", "grafana", unit_name, "cat", CONFIG_PATH
        )
        assert rc == 0, stderr
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(stdout)
        assert config["database"]["ssl_mode"] == "verify-ca"
        assert config["database"]["ca_cert_path"] == DB_CA_CERT_PATH

        rc, stdout, stderr = await ops_test.juju(
            "ssh", "--container", "grafana", unit_name, "cat", DB_CA_CERT_PATH
        )
        assert rc == 0, stderr
        assert "BEGIN CERTIFICATE" in stdout


@pytest.mark.abort_on_fail
async def test_grafana_is_connected_to_tls_database(ops_test):
    await asyncio.gather(
        *(check_grafana_is_ready(ops_test, GRAFANA, i) for i in range(UNITS))
    )
