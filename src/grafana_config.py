# Copyright 2025 Canonical
# See LICENSE file for licensing details.
"""Grafana config generator."""

import configparser
import logging
from io import StringIO
from typing import Any, Callable, Dict, Optional

import yaml
from charms.hydra.v0.oauth import OauthProviderConfig
from ops import ActiveStatus, BlockedStatus

import custom_ini_config
from constants import DATABASE_PATH, DASHBOARDS_DIR, DB_CA_CERT_PATH
from models import DatasourceConfig


logger = logging.getLogger()


def _csv_to_list(roles: Optional[str]) -> list[str]:
    if not roles:
        return []
    return [role.strip().strip("'") for role in roles.split(',') if role.strip()]


class GrafanaConfig:
    """Grafana config generator."""

    def __init__(self,
                *,
                datasources_config: DatasourceConfig,
                oauth_config: Optional[OauthProviderConfig] = None,
                auth_env_config: Callable[[],Any] = lambda: {},
                admin_roles: Optional[str] = None,
                editor_roles: Optional[str] = None,
                db_config: Callable[[],Optional[Dict[str, str]]]  = lambda: None,
                db_type: str = "",
                db_conn_max_lifetime_seconds: int = 60,
                enable_reporting: bool = True,
                enable_external_db: bool = False,
                tracing_endpoint: Optional[str] = None,
                custom_config: Optional[str] = None,
                secret_getter: Callable[[str], Optional[str]] = lambda _: None,
                 ):
        self._datasources_config = datasources_config
        self._oauth_config = oauth_config
        self._auth_env_config = auth_env_config
        self._db_config = db_config
        self._admin_roles = _csv_to_list(admin_roles)
        self._editor_roles = _csv_to_list(editor_roles)
        self._db_type = db_type
        self._db_conn_max_lifetime_seconds = db_conn_max_lifetime_seconds
        self._enable_reporting = enable_reporting
        self._enable_external_db = enable_external_db
        self._tracing_endpoint = tracing_endpoint
        self._custom_config = custom_config
        self._secret_getter = secret_getter


    @property
    def oauth_config(self) -> Optional[OauthProviderConfig]:
        """Generate oauth config."""
        return self._oauth_config

    @property
    def auth_env_config(self) -> Any:
        """Generate auth environment config."""
        return self._auth_env_config()

    @property
    def role_attribute_path(self) -> Optional[str]:
        """Generate role attribute path."""
        group_claim_path  = "groups[*]"
        if not self._admin_roles and not self._editor_roles:
            return None

        role_paths = []
        for admin_role in self._admin_roles:
            role_paths.append(f"contains({group_claim_path}, '{admin_role}') && 'Admin'")
        for editor_role in self._editor_roles:
            role_paths.append(f"contains({group_claim_path}, '{editor_role}') && 'Editor'")

        role_paths.append("'Viewer'")

        return " || ".join(role_paths)

    def _db_tls_enabled(self, db_config: Dict[str, str]) -> bool:
        return self._db_type == "postgres" and db_config.get("tls", "").lower() == "true"

    @property
    def db_tls_ca(self) -> Optional[str]:
        """CA of the database server, when it has TLS enabled and published one."""
        db_config = self._db_config()
        if db_config and self._db_tls_enabled(db_config):
            return db_config.get("tls-ca") or None
        return None

    def get_status(self):
        """Intended to be called by collect-unit-status."""
        try:
            custom_ini_config.validate(self._custom_config)
            custom_ini_config.resolve_secrets(self._custom_config, self._secret_getter)
        except ValueError as e:
            logger.error("Invalid custom_config: %s", e)
            return BlockedStatus("Invalid custom_config; see debug-log")
        return ActiveStatus()

    def generate_grafana_config(self) -> str:
        """Generate a configuration for Grafana."""
        configs = [self._generate_tracing_config(), self._generate_analytics_config(), self._generate_database_config()]
        if self._custom_config is not None:
            try:
                custom_ini_config.validate(self._custom_config)
                resolved_config = custom_ini_config.resolve_secrets(
                    self._custom_config, self._secret_getter
                )
            except ValueError:
                pass
            else:
                if resolved_config is not None:
                    configs.append(resolved_config)

        if not self._enable_external_db:
            with StringIO() as data:
                config_ini = configparser.ConfigParser()
                config_ini["database"] = {
                    "type": "sqlite3",
                    "path": DATABASE_PATH,
                }
                config_ini.write(data)
                data.seek(0)
                configs.append(data.read())
        return "\n".join(filter(bool, configs))

    def generate_datasource_config(self) -> str:
        """Template out a Grafana datasource config.

        Template using the sources (and removed sources) the consumer knows about, and dump it to
        YAML.

        Returns:
            A string-dumped YAML config for the datasources
        """
        # Boilerplate for the config file
        datasources_dict = {"apiVersion": 1, "datasources": [], "deleteDatasources": []}

        for source_info in self._datasources_config.datasources():
            source = {
                "orgId": "1",
                "access": "proxy",
                "isDefault": "false",
                "name": source_info["source_name"],
                "type": source_info["source_type"],
                "url": source_info["url"],
            }
            if source_info.get("extra_fields", None):
                source["jsonData"] = source_info.get("extra_fields")
            if source_info.get("secure_extra_fields", None):
                source["secureJsonData"] = source_info.get("secure_extra_fields")

            # set timeout for querying this data source
            timeout = int(source.get("jsonData", {}).get("timeout", 0))
            configured_timeout = self._datasources_config.query_timeout
            if timeout < configured_timeout:
                json_data = source.get("jsonData", {})
                json_data.update({"timeout": configured_timeout})
                source["jsonData"] = json_data

            datasources_dict["datasources"].append(source)  # type: ignore[attr-defined]

        # Also get a list of all the sources which have previously been purged and add them
        for name in self._datasources_config.datasources_to_delete():
            source = {"orgId": 1, "name": name}
            datasources_dict["deleteDatasources"].append(source)  # type: ignore[attr-defined]

        datasources_string = yaml.dump(datasources_dict)
        return datasources_string

    def generate_dashboard_config(self) -> str:
        """Generate a configuration for watching Grafana dashboards in a directory."""
        dashboard_config = {
            "apiVersion": 1,
            "providers": [
                {
                    "name": "Default",
                    "updateIntervalSeconds": "5",
                    "type": "file",
                    "options": {"path": DASHBOARDS_DIR},
                }
            ],
        }
        return yaml.dump(dashboard_config)


    def _generate_tracing_config(self) -> str:
        """Generate tracing configuration.

        Returns:
            A string containing the required tracing information to be stubbed into the config
            file.
        """
        if self._tracing_endpoint is None:
            return ""

        config_ini = configparser.ConfigParser()
        config_ini["tracing.opentelemetry"] = {
            "sampler_type": "probabilistic",
            "sampler_param": "0.01",
        }
        # ref: https://github.com/grafana/grafana/blob/main/conf/defaults.ini#L1505
        config_ini["tracing.opentelemetry.otlp"] = {
            "address": self._tracing_endpoint,
        }

        # This is silly, but a ConfigParser() handles this nicer than
        # raw string manipulation
        data = StringIO()
        config_ini.write(data)
        ret = data.getvalue()
        return ret


    def _generate_analytics_config(self) -> str:
        """Generate analytics configuration.

        Returns:
            A string containing the analytics config to be stubbed into the config file.
        """
        if self._enable_reporting:
            return ""
        config_ini = configparser.ConfigParser()
        # Ref: https://grafana.com/docs/grafana/latest/setup-grafana/configure-grafana/#analytics
        config_ini["analytics"] = {
            "application_insights_auto_route_tracking": "false",
            "application_insights_connection_string": "false",
            "feedback_links_enabled": "false",
            "reporting_enabled": "false",
            "check_for_updates": "false",
            "check_for_plugin_updates": "false",
        }

        data = StringIO()
        config_ini.write(data)
        ret = data.getvalue()
        return ret


    def _generate_database_config(self) -> str:
        """Generate a database configuration.

        Returns:
            A string containing the required database information to be stubbed into the config
            file.
        """
        config_ini = configparser.ConfigParser()
        db_type = self._db_type
        db_config = self._db_config()
        if not db_config:
            return ""

        db_url = f"{db_type}://{db_config.get('user')}:{db_config.get('password')}@{db_config.get('host')}/{db_config.get('name')}"
        config_ini["database"] = {
            "type": db_type,
            "host": db_config.get("host", ""),
            "name": db_config.get("name", ""),
            "user": db_config.get("user", ""),
            "password": db_config.get("password", ""),
            "url": db_url,
            "conn_max_lifetime": str(self._db_conn_max_lifetime_seconds),
        }
        # A TLS-enabled PostgreSQL rejects plaintext connections (hostssl-only pg_hba)
        if self._db_tls_enabled(db_config):
            if db_config.get("tls-ca"):
                config_ini["database"]["ssl_mode"] = "verify-ca"
                config_ini["database"]["ca_cert_path"] = DB_CA_CERT_PATH
            else:
                config_ini["database"]["ssl_mode"] = "require"

        # This is still silly
        data = StringIO()
        config_ini.write(data)
        ret = data.getvalue()
        return ret
