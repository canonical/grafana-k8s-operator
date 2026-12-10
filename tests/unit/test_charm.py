# Copyright 2020 Canonical Ltd.
# See LICENSE file for licensing details.

from dataclasses import replace
import json
from unittest.mock import patch

import ops
from ops import ActiveStatus, BlockedStatus
from pytest import mark, raises
import yaml
from ops.testing import (ActionFailed,
                        Relation,
                        Context,
                        Model,
                        Network,
                        BindAddress,
                        Address,
                        CharmEvents,
                        PeerRelation,
                        Secret,
                        State)

from charm import GrafanaCharm
import src.grafana_client as grafana_client
from src.constants import CONFIG_PATH, DATASOURCES_PATH, DB_CA_CERT_PATH, PROVISIONING_PATH

MINIMAL_DATASOURCES_CONFIG = {
    "apiVersion": 1,
    "datasources": [],
    "deleteDatasources": [],
}

BASIC_DATASOURCES = [
    {
        "access": "proxy",
        "isDefault": "false",
        "name": "juju_test-model_abcdef_prometheus_0",
        "orgId": "1",
        "type": "prometheus",
        "url": "http://1.2.3.4:1234",
        "jsonData": {"timeout": 300},
    }
]

SOURCE_DATA = {
    "model": "test-model",
    "model_uuid": "abcdef",
    "application": "prometheus",
    "type": "prometheus",
}

DASHBOARD_CONFIG = {
    "apiVersion": 1,
    "providers": [
        {
            "name": "Default",
            "updateIntervalSeconds": "5",
            "type": "file",
            "options": {"path": "/etc/grafana/provisioning/dashboards"},
        }
    ],
}

DB_SECRET = Secret({
    "password": "password",
    "uris": "postgresql://relation_id_01:password@someaddress:5432/somemodel-grafana-grafana-k8s",
    "username": "relation_id_01",
})

DB_CONFIG = {
    "database": "somemodel-grafana-k8s-grafana-k8s",
    "secret-user": DB_SECRET.id,
    "endpoints": "someaddress:5432",
}

DB_TLS_CA = "-----BEGIN CERTIFICATE-----\nMIIBdatabaseCA\n-----END CERTIFICATE-----\n"

DATABASE_CONFIG_INI = """[database]
type = postgres
host = someaddress:5432
name = {}-grafana-k8s
user = relation_id_01
password = password
url = postgres://relation_id_01:password@someaddress:5432/{}-grafana-k8s

"""


@mark.parametrize("leader", (False, True))
def test_peer_relation_guards(ctx:Context, leader, containers):
    # GIVEN no peer relation
    state = State(leader=leader, containers=containers)

    # WHEN an install event is fired
    with ctx(ctx.on.install(), state) as mgr:
        # THEN no exceptions are raised
        mgr.run()
        charm = mgr.charm
        # AND there is no peer data
        assert charm.peers.data is None


def test_datasource_config_is_updated_by_raw_grafana_source_relation(ctx:Context, base_state, peer_relation: PeerRelation):
    # GIVEN a datasource relation with 1 unit
    datasource = Relation(
        "grafana-source",
        remote_app_name="prometheus",
        remote_units_data={
            0: {"grafana_source_host": "1.2.3.4:1234"},
        },
        remote_app_data={
            "grafana_source_data": json.dumps(
                SOURCE_DATA
            )
        },
    )

    state = replace(base_state, relations={datasource, peer_relation})

    # WHEN running a relation_changed event
    with ctx(ctx.on.relation_changed(datasource), state) as mgr:
        out = mgr.run()
        charm = mgr.charm
        config = charm.unit.get_container("grafana").pull(DATASOURCES_PATH)
        # THEN grafana shares back over the same relation a mapping of datasource uids
        assert yaml.safe_load(config).get("datasources") == BASIC_DATASOURCES

    updated_peer_relation = out.get_relation(peer_relation.id)
    # WHEN running a relation_broken event
    updated_peer_relation = PeerRelation("grafana", local_app_data=updated_peer_relation.local_app_data)
    state = replace(state, relations={updated_peer_relation, datasource})
    with ctx(ctx.on.relation_departed(datasource), state) as mgr:
        mgr.run()
        charm = mgr.charm
        config = yaml.safe_load(charm.unit.get_container("grafana").pull(DATASOURCES_PATH))
        # THEN datasources config is empty AND datasources to delete is not empty
        assert config.get("datasources") == []
        assert config.get("deleteDatasources") == [{"name": "juju_test-model_abcdef_prometheus_0", "orgId": 1}]



def test_config_is_updated_with_database_relation(ctx, base_state, peer_relation):
    # GIVEN a database relation with app data
    database_rel = Relation("pgsql", remote_app_name="pgsql", remote_app_data=DB_CONFIG)
    model=Model("somemodel")
    state = replace(base_state, model=model, relations={database_rel, peer_relation}, secrets={DB_SECRET})

    # WHEN running a relation_changed event
    with ctx(ctx.on.relation_changed(database_rel), state) as mgr:
        mgr.run()
        charm = mgr.charm
        config = charm.unit.get_container("grafana").pull(CONFIG_PATH)
        # THEN we get grafana-config.ini updated with config
        assert config.read() == DATABASE_CONFIG_INI.format(model.uuid, model.uuid)


@mark.parametrize(
    "tls_content, expected_tls_ini, expected_ca",
    (
        ({"tls": "True"}, "ssl_mode = require\n", None),
        (
            {"tls": "True", "tls-ca": DB_TLS_CA},
            f"ssl_mode = verify-ca\nca_cert_path = {DB_CA_CERT_PATH}\n",
            DB_TLS_CA,
        ),
        ({"tls": "False", "tls-ca": DB_TLS_CA}, "", None),
    ),
)
def test_config_is_updated_with_tls_database_relation(
    ctx, base_state, peer_relation, tls_content, expected_tls_ini, expected_ca
):
    # GIVEN a database relation that also publishes TLS info
    tls_secret = Secret(tls_content)
    database_rel = Relation(
        "pgsql",
        remote_app_name="pgsql",
        remote_app_data={**DB_CONFIG, "secret-tls": tls_secret.id},
    )
    model = Model("somemodel")
    state = replace(
        base_state,
        model=model,
        relations={database_rel, peer_relation},
        secrets={DB_SECRET, tls_secret},
    )

    # WHEN running a relation_changed event
    with ctx(ctx.on.relation_changed(database_rel), state) as mgr:
        mgr.run()
        container = mgr.charm.unit.get_container("grafana")
        # THEN the database section sets the SSL mode matching the published TLS info
        expected_ini = DATABASE_CONFIG_INI.format(model.uuid, model.uuid)[:-1] + expected_tls_ini + "\n"
        assert container.pull(CONFIG_PATH).read() == expected_ini
        # AND the database CA is pushed only when it is used
        if expected_ca:
            assert container.pull(DB_CA_CERT_PATH).read() == expected_ca
        else:
            assert not container.exists(DB_CA_CERT_PATH)


def test_upgrade_refreshes_stored_database_info(ctx, base_state):
    # GIVEN database info stored by a previous charm revision, without the TLS fields
    tls_secret = Secret({"tls": "True", "tls-ca": DB_TLS_CA})
    database_rel = Relation(
        "pgsql",
        remote_app_name="pgsql",
        remote_app_data={**DB_CONFIG, "secret-tls": tls_secret.id},
    )
    model = Model("somemodel")
    stored_db_info = {
        "type": "postgres",
        "host": "someaddress:5432",
        "name": f"{model.uuid}-grafana-k8s",
        "user": "relation_id_01",
        "password": "password",
    }
    peer_relation = PeerRelation("grafana", local_app_data={"database": json.dumps(stored_db_info)})
    state = replace(
        base_state,
        model=model,
        relations={database_rel, peer_relation},
        secrets={DB_SECRET, tls_secret},
    )

    # WHEN the charm is upgraded
    with ctx(ctx.on.upgrade_charm(), state) as mgr:
        out = mgr.run()
        config = mgr.charm.unit.get_container("grafana").pull(CONFIG_PATH).read()

    # THEN the stored database info includes the TLS fields
    db_info = json.loads(out.get_relation(peer_relation.id).local_app_data["database"])
    assert db_info["tls"] == "True"
    assert db_info["tls-ca"] == DB_TLS_CA
    # AND grafana is configured to verify the database certificate
    assert "ssl_mode = verify-ca" in config


def test_upgrade_preserves_stored_database_info_when_relation_data_is_incomplete(ctx, base_state):
    # GIVEN stored connection info but no credentials available on the relation
    database_rel = Relation("pgsql", remote_app_name="pgsql")
    stored_db_info = json.dumps({
        "type": "postgres",
        "host": DB_CONFIG["endpoints"],
        "name": DB_CONFIG["database"],
        "user": "relation_id_01",
        "password": "password",
    })
    peer_relation = PeerRelation("grafana", local_app_data={"database": stored_db_info})
    state = replace(base_state, relations={database_rel, peer_relation})

    # WHEN the charm is upgraded
    out = ctx.run(ctx.on.upgrade_charm(), state)

    # THEN the stored connection info is unchanged
    assert out.get_relation(peer_relation.id).local_app_data["database"] == stored_db_info


@mark.parametrize("event", ("secret_changed", "leader_elected"))
def test_database_tls_refreshes_on_secret_change_or_leader_election(ctx, base_state, event):
    # GIVEN a database relation whose TLS secret got enabled after grafana stored the connection info
    database_rel = Relation("pgsql", remote_app_name="pgsql")
    tls_secret = Secret(
        tracked_content={"tls": "False"},
        latest_content={"tls": "True", "tls-ca": DB_TLS_CA},
        label=f"pgsql.{database_rel.id}.tls.secret",
    )
    database_rel = replace(database_rel, remote_app_data={**DB_CONFIG, "secret-tls": tls_secret.id})
    model = Model("somemodel")
    stored_db_info = {
        "type": "postgres",
        "host": "someaddress:5432",
        "name": f"{model.uuid}-grafana-k8s",
        "user": "relation_id_01",
        "password": "password",
        "tls": "False",
        "tls-ca": "",
    }
    peer_relation = PeerRelation("grafana", local_app_data={"database": json.dumps(stored_db_info)})
    state = replace(
        base_state,
        model=model,
        relations={database_rel, peer_relation},
        secrets={DB_SECRET, tls_secret},
    )

    # WHEN Juju notifies the leader or elects a new one without replaying the secret change
    trigger = ctx.on.secret_changed(tls_secret) if event == "secret_changed" else ctx.on.leader_elected()
    with ctx(trigger, state) as mgr:
        out = mgr.run()
        config = mgr.charm.unit.get_container("grafana").pull(CONFIG_PATH).read()

    # THEN the stored database info is refreshed from the secret
    db_info = json.loads(out.get_relation(peer_relation.id).local_app_data["database"])
    assert db_info["tls"] == "True"
    assert db_info["tls-ca"] == DB_TLS_CA
    # AND grafana is configured to verify the database certificate
    assert "ssl_mode = verify-ca" in config


@mark.parametrize("event", ("relation_broken", "tls_disabled"))
def test_database_ca_is_removed_when_no_longer_used(ctx, base_state, event):
    # GIVEN a database relation with TLS enabled and a CA, already configured in grafana
    database_rel = Relation("pgsql", remote_app_name="pgsql")
    tls_secret = Secret(
        tracked_content={"tls": "True", "tls-ca": DB_TLS_CA},
        latest_content={"tls": "False"},
        label=f"pgsql.{database_rel.id}.tls.secret",
    )
    database_rel = replace(database_rel, remote_app_data={**DB_CONFIG, "secret-tls": tls_secret.id})
    model = Model("somemodel")
    stored_db_info = {
        "type": "postgres",
        "host": "someaddress:5432",
        "name": f"{model.uuid}-grafana-k8s",
        "user": "relation_id_01",
        "password": "password",
        "tls": "True",
        "tls-ca": DB_TLS_CA,
    }
    peer_relation = PeerRelation("grafana", local_app_data={"database": json.dumps(stored_db_info)})
    state = replace(
        base_state,
        model=model,
        relations={database_rel, peer_relation},
        secrets={DB_SECRET, tls_secret},
    )

    # WHEN the relation is removed, or the database disables TLS
    trigger = (
        ctx.on.relation_broken(database_rel)
        if event == "relation_broken"
        else ctx.on.secret_changed(tls_secret)
    )
    with ctx(trigger, state) as mgr:
        container = mgr.charm.unit.get_container("grafana")
        container.push(DB_CA_CERT_PATH, DB_TLS_CA, make_dirs=True)
        tls_config_ini = (
            DATABASE_CONFIG_INI.format(model.uuid, model.uuid)[:-1]
            + f"ssl_mode = verify-ca\nca_cert_path = {DB_CA_CERT_PATH}\n\n"
        )
        container.push(CONFIG_PATH, tls_config_ini, make_dirs=True)
        mgr.run()

        # THEN the database CA is gone
        assert not container.exists(DB_CA_CERT_PATH)
        # AND grafana no longer uses SSL to reach the database
        assert "ssl_mode" not in container.pull(CONFIG_PATH).read()


def test_unrelated_secret_change_keeps_stored_database_info(ctx, base_state):
    # GIVEN a database relation and some secret not related to it
    database_rel = Relation("pgsql", remote_app_name="pgsql", remote_app_data=DB_CONFIG)
    other_secret = Secret({"foo": "bar"}, label="some-other-secret")
    peer_relation = PeerRelation("grafana")
    state = replace(
        base_state,
        relations={database_rel, peer_relation},
        secrets={DB_SECRET, other_secret},
    )

    # WHEN that other secret changes
    out = ctx.run(ctx.on.secret_changed(other_secret), state)

    # THEN the database info is not (re)stored
    assert "database" not in out.get_relation(peer_relation.id).local_app_data


def test_dashboard_path_is_initialized(ctx, base_state, peer_relation):
    # GIVEN grafana source and metrics relations
    grafana_source_rel = Relation("grafana-source", remote_app_name="prometheus")
    metrics_rel = Relation("metrics-endpoint", remote_app_name="prometheus")
    state = replace(base_state, relations={peer_relation, grafana_source_rel, metrics_rel})

    # WHEN running a relation changed event
    with ctx(ctx.on.relation_changed(metrics_rel), state) as mgr:
        mgr.run()
        charm = mgr.charm
        # THEN dashboards config file is created
        dashboards_dir_path = PROVISIONING_PATH + "/dashboards/default.yaml"
        config = charm.unit.get_container("grafana").pull(dashboards_dir_path)
        assert yaml.safe_load(config) == DASHBOARD_CONFIG

def test_datasource_timeout_value_overrides_config_if_larger(ctx, base_state, peer_relation):
    # GIVEN a datasource relation
    source_data = SOURCE_DATA.copy()
    # set relation data with timeout value larger than default
    source_data["extra_fields"] = {"timeout": 600}  # type: ignore
    datasource_rel = Relation("grafana-source",
                            remote_app_name="prometheus",
                            remote_app_data={"grafana_source_data": json.dumps(source_data)},
                            remote_units_data={
                                0: {"grafana_source_host": "1.2.3.4:1234"},
                            },
                            )
    state = replace(base_state, relations={datasource_rel, peer_relation})
    # WHEN running a relation_changed event
    with ctx(ctx.on.relation_changed(datasource_rel), state) as mgr:
        mgr.run()
        charm = mgr.charm
        config = charm.unit.get_container("grafana").pull(DATASOURCES_PATH)
        expected_source_data = BASIC_DATASOURCES.copy()
        expected_source_data[0]["jsonData"]["timeout"] = 600
        # THEN datasources config gets updated with the timeout value
        assert yaml.safe_load(config).get("datasources") == expected_source_data


def test_datasource_timeout_value_is_overridden_by_config_if_smaller(ctx, base_state, peer_relation):
    # GIVEN a datasource relation
    source_data = SOURCE_DATA.copy()
    # set relation data with timeout value smaller than default
    source_data["extra_fields"] = {"timeout": 200}  # type: ignore
    datasource_rel = Relation("grafana-source",
                            remote_app_name="prometheus",
                            remote_app_data={"grafana_source_data": json.dumps(source_data)},
                            remote_units_data={
                                0: {"grafana_source_host": "1.2.3.4:1234"},
                            },
                            )
    state = replace(base_state, relations={datasource_rel, peer_relation})
    # WHEN running a relation_changed event
    with ctx(ctx.on.relation_changed(datasource_rel), state) as mgr:
        mgr.run()
        charm = mgr.charm
        config = charm.unit.get_container("grafana").pull(DATASOURCES_PATH)
        expected_source_data = BASIC_DATASOURCES.copy()
        # THEN datasources config keep the default timeout value
        expected_source_data[0]["jsonData"]["timeout"] = 300
        assert yaml.safe_load(config).get("datasources") == expected_source_data

@mark.parametrize(
    "event",
    (
        CharmEvents.update_status(),
        CharmEvents.start(),
        CharmEvents.install(),
        CharmEvents.config_changed(),
    ),
)
def test_workload_version_is_set(ctx:Context, base_state, event):
    # GIVEN a running workload container
    # WHEN running any event
    out = ctx.run(event, base_state)
    # THEN we get the workload version set
    assert out.workload_version == "0.1.0"

@mark.parametrize(
    "event",
    (
        CharmEvents.update_status(),
        CharmEvents.start(),
        CharmEvents.install(),
        CharmEvents.config_changed(),
    ),
)
@patch.object(grafana_client.GrafanaClient, "build_info", new={"version": "1.0.0"})
def test_bare_charm_has_no_subpath_set_in_layer(ctx, base_state, event):
    # GIVEN a running workload container
    # WHEN running any event
    with ctx(event, base_state) as mgr:
        mgr.run()
        charm = mgr.charm
        # THEN in the grafana pebble layer, GF_SERVER_ROOT_URL is set
        pebble_layer = charm._grafana_service._layer
        assert pebble_layer.to_dict()["services"]["grafana"]["environment"]["GF_SERVER_ROOT_URL"] == "http://grafana-k8s-0.testmodel.svc.cluster.local:3000"


def test_config_is_updated_with_authentication_config(ctx, base_state, peer_relation):
    # GIVEN a grafana-auth relation
    example_auth_conf = {
        "proxy": {
            "enabled": True,
            "header_name": "X-WEBAUTH-USER",
            "header_property": "email",
            "auto_sign_up": False,
            "sync_ttl": 10,
        }
    }
    auth_rel = Relation("grafana-auth", remote_app_name="auth_provider", remote_app_data={"auth": json.dumps(example_auth_conf)})

    state = replace(base_state, relations={auth_rel, peer_relation})
    # WHEN a relation_changed event is fired
    with ctx(ctx.on.relation_changed(auth_rel), state) as mgr:
        mgr.run()
        charm = mgr.charm
        # THEN auth env vars are set in the pebble layer
        plan = charm.unit.get_container("grafana").get_plan().services["grafana"].to_dict()
        assert "GF_AUTH_PROXY_ENABLED" in plan["environment"].keys()
        assert plan["environment"]["GF_AUTH_PROXY_ENABLED"] == "True"


@patch("socket.getfqdn", lambda: "1.2.3.4")
def test_primary_sets_correct_peer_data(ctx, base_state, peer_relation):
    # GIVEN a grafana app with 2 units
    database_rel = Relation("pgsql", remote_app_name="pgsql", remote_app_data=DB_CONFIG)
    state = replace(base_state, planned_units=2, relations={database_rel, peer_relation}, secrets={DB_SECRET}, networks={Network("grafana", bind_addresses=[BindAddress([Address("1.2.3.4")])])})
    # WHEN a config_changed event is fired on the leader unit
    with ctx(ctx.on.config_changed(), state) as mgr:
        mgr.run()
        charm = mgr.charm
        unit_binding = charm.model.get_binding("grafana")
        assert unit_binding


def test_blocked_status_on_invalid_dashboard(ctx: Context, base_state, peer_relation):
    # GIVEN a grafana-dashboard relation whose local app data contains validation errors
    # (as written by GrafanaDashboardConsumer._render_dashboards_and_signal_changed)
    dashboard_rel = Relation(
        "grafana-dashboard",
        remote_app_name="some-charm",
        local_app_data={
            "event": json.dumps({
                "errors": [{"dashboard_id": "file:my_dash.json", "error": "KeyError: 'query'"}]
            })
        },
    )
    state = replace(base_state, relations={peer_relation, dashboard_rel})

    # WHEN any event fires (update-status triggers collect-unit-status)
    with ctx(ctx.on.update_status(), state) as mgr:
        mgr.run()
        # THEN the unit is blocked with a relevant message
        assert mgr.charm.unit.status == BlockedStatus("Invalid dashboards. See debug-log")


def test_active_status_without_invalid_dashboards(ctx: Context, base_state, peer_relation):
    # GIVEN a grafana-dashboard relation with no validation errors in app data
    dashboard_rel = Relation(
        "grafana-dashboard",
        remote_app_name="some-charm",
        local_app_data={},
    )
    state = replace(base_state, relations={peer_relation, dashboard_rel})

    # WHEN any event fires
    with ctx(ctx.on.update_status(), state) as mgr:
        mgr.run()
        # THEN the unit is active (no invalid dashboards)
        assert mgr.charm.unit.status == ActiveStatus()


def _admin_password_secret_get_fails():
    """Make the admin-password secret lookup fail with a non-NotFound error."""
    original = ops.model.Model.get_secret

    def get_secret(self, *, id=None, label=None):
        if label == "admin-password":
            raise ops.ModelError("ERROR net/http: TLS handshake timeout")
        return original(self, id=id, label=label)

    return patch.object(ops.model.Model, "get_secret", get_secret)


def test_leader_does_not_create_secret_on_transient_secret_error(ctx, base_state):
    # GIVEN a leader unit whose admin-password secret lookup fails with a transient error
    with _admin_password_secret_get_fails():
        with patch.object(ops.model.Application, "add_secret") as add_secret:
            # WHEN any hook runs
            # THEN the hook errors out, so that juju retries it
            with raises(Exception) as exc_info:
                ctx.run(ctx.on.update_status(), base_state)

    assert isinstance(exc_info.value.__cause__, ops.ModelError)
    assert "TLS handshake timeout" in str(exc_info.value.__cause__)
    # AND no new admin-password secret is created
    add_secret.assert_not_called()


def test_follower_ignores_transient_secret_error(ctx, base_state):
    # GIVEN a follower unit whose admin-password secret lookup fails with a transient error
    state = replace(base_state, leader=False)
    with _admin_password_secret_get_fails():
        # WHEN any hook runs
        # THEN the hook succeeds, because followers don't need the admin password
        ctx.run(ctx.on.update_status(), state)


@mark.parametrize("leader", (True, False))
def test_get_admin_password_action_fails_on_secret_error(ctx, base_state, leader):
    # GIVEN a unit whose admin-password secret lookup fails with a transient error
    state = replace(base_state, leader=leader)
    with _admin_password_secret_get_fails():
        # WHEN the get-admin-password action runs
        # THEN the action fails with a clear message
        with raises(ActionFailed) as failure:
            ctx.run(ctx.on.action("get-admin-password"), state)

    assert failure.value.message == GrafanaCharm.GetAdminPWDFailures.secret_unavailable
