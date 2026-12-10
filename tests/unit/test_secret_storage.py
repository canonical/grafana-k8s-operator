#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for the secret_storage module."""

from unittest.mock import MagicMock

import pytest
from ops.model import ModelError, SecretNotFoundError

from secret_storage import SecretStorage

DEFAULT_CONTENT = {"password": "generated"}


@pytest.fixture
def charm():
    charm = MagicMock()
    charm.unit.is_leader.return_value = True
    return charm


@pytest.fixture
def storage(charm):
    return SecretStorage(charm, "admin-password", default=lambda: dict(DEFAULT_CONTENT))


def test_existing_secret_is_returned(storage, charm):
    # GIVEN the secret already exists
    secret_mock = MagicMock()
    secret_mock.get_content.return_value = {"password": "existing"}
    charm.model.get_secret.return_value = secret_mock

    # WHEN the contents are read
    contents = storage.contents

    # THEN the existing content is returned and no new secret is created
    assert contents == {"password": "existing"}
    charm.model.get_secret.assert_called_once_with(label="admin-password")
    charm.app.add_secret.assert_not_called()


def test_missing_secret_is_created_by_leader(storage, charm):
    # GIVEN the secret does not exist yet
    charm.model.get_secret.side_effect = SecretNotFoundError("not found")

    # WHEN the leader reads the contents
    contents = storage.contents

    # THEN a new secret is created with the default content
    assert contents == DEFAULT_CONTENT
    charm.app.add_secret.assert_called_once_with(
        content=DEFAULT_CONTENT, label="admin-password", description=None
    )


def test_transient_error_does_not_create_secret(storage, charm):
    # GIVEN get_secret fails with an error other than "not found"
    charm.model.get_secret.side_effect = ModelError("ERROR net/http: TLS handshake timeout")

    # WHEN the leader reads the contents
    # THEN the error is raised so the hook can be retried
    with pytest.raises(ModelError, match="TLS handshake timeout"):
        storage.contents  # noqa: B018

    # AND no new secret is created
    charm.app.add_secret.assert_not_called()
