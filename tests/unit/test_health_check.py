# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

from dataclasses import replace

from ops import ActiveStatus, WaitingStatus, pebble
from ops.testing import CharmEvents, CheckInfo
from ops.pebble import Layer

from constants import GRAFANA_HEALTH_CHECK
from tests.unit.conftest import GRAFANA_FQDN


def test_layer_has_api_health_check(ctx, base_state):
    with ctx(CharmEvents.config_changed(), base_state) as mgr:
        mgr.run()
        checks = mgr.charm.unit.get_container("grafana").get_plan().checks

    check = checks[GRAFANA_HEALTH_CHECK].to_dict()
    # Must not be "ready" or "alive": Juju maps those to Kubernetes probes.
    assert "level" not in check
    assert check["http"]["url"] == f"http://{GRAFANA_FQDN}:3000/api/health"


def _state_with_check(base_state, status):
    container = next(iter(base_state.containers))
    container = replace(
        container,
        layers={
            "grafana": Layer(
                {"checks": {GRAFANA_HEALTH_CHECK: {"override": "replace",
                                                   "http": {"url": "http://localhost:3000/api/health"}}}}
            )
        },
        check_infos={CheckInfo(GRAFANA_HEALTH_CHECK, status=status)},
    )
    return replace(base_state, containers={container}), container


def test_failing_health_check_sets_waiting_status(ctx, base_state):
    state, container = _state_with_check(base_state, pebble.CheckStatus.DOWN)
    info = next(iter(container.check_infos))
    out = ctx.run(ctx.on.pebble_check_failed(container, info), state)
    assert isinstance(out.unit_status, WaitingStatus)
    assert "/api/health" in out.unit_status.message


def test_recovered_health_check_sets_active_status(ctx, base_state):
    state, container = _state_with_check(base_state, pebble.CheckStatus.UP)
    info = next(iter(container.check_infos))
    out = ctx.run(ctx.on.pebble_check_recovered(container, info), state)
    assert out.unit_status == ActiveStatus()
