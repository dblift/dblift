"""Entering the client context does not open a database connection."""

import pytest

from dblift.api.client import DBLiftClient


def _config(tmp_path, db_path):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "V1__init.sql").write_text("CREATE TABLE t (id INTEGER PRIMARY KEY);\n")
    config = tmp_path / "dblift.yaml"
    config.write_text(
        f"database:\n  type: sqlite\n  path: {db_path}\nmigrations:\n  directory: {migrations}\n"
    )
    return config


@pytest.mark.unit
def test_enter_does_not_create_the_database_file(tmp_path):
    db_path = tmp_path / "missing" / "app.db"
    config = _config(tmp_path, db_path)

    with DBLiftClient.from_config_file(str(config)) as client:
        assert not db_path.exists()
        assert client.migrate().success

    assert db_path.exists()


@pytest.mark.unit
@pytest.mark.parametrize("release", ["", "/approved/revision"])
def test_migrate_refuses_an_unhandled_release_before_connecting(tmp_path, monkeypatch, release):
    db_path = tmp_path / "missing" / "app.db"
    config = _config(tmp_path, db_path)
    monkeypatch.setenv("DBLIFT_RELEASE_DIR", release)
    with DBLiftClient.from_config_file(str(config)) as client:
        result = client.migrate()
        assert not result.success
        assert "DBLIFT_RELEASE_DIR" in result.error_message
        assert not db_path.exists()


@pytest.mark.unit
@pytest.mark.parametrize(("capability", "expected"), [(True, True), ("false", False)])
def test_only_an_explicitly_capable_wrapper_can_delegate_migrate(
    tmp_path, monkeypatch, capability, expected
):
    class Wrapper(DBLiftClient):
        supports_verified_migrate = capability

        def migrate(self, **kwargs):
            return super().migrate(**kwargs)

    db_path = tmp_path / "app.db"
    config = _config(tmp_path, db_path)
    monkeypatch.setenv("DBLIFT_RELEASE_DIR", "/approved/revision")
    with Wrapper.from_config_file(str(config)) as client:
        result = client.migrate()
        assert result.success is expected
        assert bool(result.migrations_applied) is expected
        assert db_path.exists() is expected
