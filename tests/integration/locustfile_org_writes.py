# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Locust file: create orgs (database writes) through every Grafana unit.

Started by `helpers.OrgWriteLoad`, which provides the configuration as environment variables.
Locust creates one user per Grafana unit.
"""

import itertools
import os
import uuid

from locust import HttpUser, constant, task

UNIT_URLS = os.environ["GRAFANA_UNIT_URLS"].split(",")
ADMIN_PASSWORD = os.environ["GRAFANA_ADMIN_PASSWORD"]
ORG_PREFIX = os.environ["ORG_PREFIX"]
WRITE_INTERVAL_SECONDS = float(os.environ["WRITE_INTERVAL_SECONDS"])
REQUEST_TIMEOUT_SECONDS = float(os.environ["REQUEST_TIMEOUT_SECONDS"])

_unit_counter = itertools.count()


class OrgWriter(HttpUser):
    # Placeholder: `on_start` assigns each user one Grafana unit.
    host = "http://unset"
    wait_time = constant(WRITE_INTERVAL_SECONDS)

    def on_start(self):
        self.unit_url = UNIT_URLS[next(_unit_counter) % len(UNIT_URLS)]
        self.client.base_url = self.unit_url
        self.client.auth = ("admin", ADMIN_PASSWORD)

    @task
    def create_org(self):
        # HTTP errors (e.g. the 401s Grafana returns during a failover) and timeouts are
        # recorded as failures. The stats are named after the unit.
        self.client.post(
            "/api/orgs",
            json={"name": f"{ORG_PREFIX}-{uuid.uuid4()}"},
            name=self.unit_url,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
