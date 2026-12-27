"""The verified selection is recorded on one session, without executing scripts or DDL."""

from unittest.mock import MagicMock

import pytest

from dblift.core.migration.history.migration_history_manager import MigrationHistoryManager
from dblift.core.migration.migration import Migration
from dblift.db.plugins.oracle.provider import OracleProvider
from dblift.db.plugins.postgresql.provider import PostgreSqlProvider


@pytest.fixture(params=[OracleProvider, PostgreSqlProvider])
def manager(request):
    provider = request.param.__new__(request.param)
    provider._tx = None
    conn = provider._connection = MagicMock(closed=False, invalidated=False)
    conn.connection.driver_connection.autocommit = False
    conn.in_transaction.return_value = False
    conn.get_transaction.return_value = conn.begin.return_value
    conn.begin.return_value.is_active = True
    conn.execute.return_value.rowcount = 1
    provider.create_migration_history_table_if_not_exists = MagicMock(
        side_effect=AssertionError("no DDL")
    )
    return MigrationHistoryManager(provider, "orders", "operator", table_name="custom_history")


@pytest.fixture
def scripts():
    return [Migration(script_name=f"V{i}__index.sql", checksum=i) for i in (43, 45)]


def test_commit_exact_rows_after_metadata(manager, scripts):
    provider = manager.provider
    conn = provider.connection
    tx = conn.begin.return_value
    writes = []

    def insert(statement, params):
        assert provider._tx is tx
        if str(statement).lstrip().startswith("INSERT"):
            assert "CUSTOM_HISTORY" in str(statement).upper()
            writes.append(list(params.values()))
        return MagicMock(rowcount=1)

    conn.execute.side_effect = insert

    def persist():
        assert provider._tx is tx
        tx.commit.assert_not_called()
        assert [item[0] for item in writes] == ["43", "45"]
        assert writes[0][:6] == ["43", "[marked] index", "SQL", "V43__index.sql", 43, "operator"]
        assert writes[0][-2:] == [0, True]
        assert len(writes[1][1].encode()) <= 200

    scripts[1].description = "é" * 150
    check = MagicMock(return_value=None)
    manager.record_mark_batch(scripts, check_lock=check, after_record=persist)
    assert scripts[0].description == "index"
    assert check.call_count >= 4
    assert provider._tx is None
    tx.commit.assert_called_once_with()
    tx.rollback.assert_not_called()
    conn.commit.assert_not_called()


@pytest.mark.parametrize("bad", ["borrowed", "autocommit", "closed", "explicit", "other"])
def test_reject_unsafe_session(manager, scripts, bad):
    p = manager.provider
    conn = p.connection
    if bad == "borrowed":
        p._external_connection = True
    if bad == "autocommit":
        conn.connection.driver_connection.autocommit = True
    if bad == "closed":
        conn.closed = True
    if bad == "explicit":
        p._tx = MagicMock()
    if bad == "other":
        p.canonical_dialect_key = "cockroachdb"
    with pytest.raises(RuntimeError):
        manager.record_mark_batch(scripts, check_lock=lambda: None, after_record=lambda: None)
    conn.execute.assert_not_called()
    conn.begin.assert_not_called()
    conn.rollback.assert_not_called()


@pytest.mark.parametrize(
    "fault", ["second", "receipt", "lock", "session", "transaction", "cancel", "rollback", "commit"]
)
def test_abort_whole_batch(manager, scripts, fault):
    provider = manager.provider
    conn = provider.connection
    tx = conn.begin.return_value
    recorded = False

    def check():
        if fault == "lock" and recorded:
            raise ValueError("lost")

    def persist():
        nonlocal recorded
        recorded = True
        if fault == "cancel":
            raise KeyboardInterrupt
        if fault == "transaction":
            conn.get_transaction.return_value = MagicMock()
        if fault == "session":
            conn.connection.driver_connection = MagicMock(autocommit=False)
        if fault == "commit":
            tx.commit.side_effect = ValueError("secret")
        if fault == "rollback":
            tx.rollback.side_effect = ValueError("secret")
        if fault in ("receipt", "rollback"):
            raise ValueError("secret")

    def insert(statement, params):
        if params["p0"] == "45":
            raise ValueError("secret")
        return MagicMock(rowcount=1)

    if fault == "second":
        conn.execute.side_effect = insert
    with pytest.raises(KeyboardInterrupt if fault == "cancel" else RuntimeError) as exc:
        manager.record_mark_batch(scripts, check_lock=check, after_record=persist)
    assert "secret" not in str(exc.value)
    assert recorded is (fault != "second")
    if fault != "commit":
        tx.commit.assert_not_called()
    tx.rollback.assert_called_once_with()
    if fault in ("rollback", "commit"):
        conn.invalidate.assert_called_once()
    assert provider._tx is None


def test_failed_session_cannot_reconnect_in_batch(manager, scripts):
    provider = manager.provider
    conn = provider.connection
    provider.create_connection = MagicMock()

    def write():
        conn.closed = True
        provider.execute_statement("INSERT INTO receipt VALUES (?)", params=[43])

    with pytest.raises(RuntimeError):
        manager.record_mark_batch(scripts, check_lock=lambda: None, after_record=write)
    provider.create_connection.assert_not_called()
    conn.begin.return_value.commit.assert_not_called()
    conn.begin.return_value.rollback.assert_called_once_with()


def test_mark_only_accepts_distinct_versioned_scripts(manager, scripts):
    for items in (
        [],
        [scripts[0], scripts[0]],
        [Migration(script_name="R__refresh.sql", checksum=43)],
    ):
        with pytest.raises(ValueError):
            manager.record_mark_batch(items, check_lock=lambda: None, after_record=lambda: None)
    manager.provider.connection.begin.assert_not_called()


def test_reject_failed_read_cleanup(manager, scripts):
    conn = manager.provider.connection
    conn.in_transaction.return_value = True
    conn.rollback.side_effect = ValueError("failed read cleanup")
    with pytest.raises(RuntimeError):
        manager.record_mark_batch(scripts, check_lock=lambda: None, after_record=lambda: None)
    conn.begin.assert_not_called()
    conn.invalidate.assert_called_once_with()


def test_lost_commit_ack_invalidates_without_rolling_back_completed_transaction(manager, scripts):
    conn = manager.provider.connection
    tx = conn.begin.return_value

    def lost_ack():
        tx.is_active = False
        raise RuntimeError("commit response lost")

    tx.commit.side_effect = lost_ack
    with pytest.raises(RuntimeError, match="Unable to confirm"):
        manager.record_mark_batch(scripts, check_lock=lambda: None, after_record=lambda: None)
    tx.rollback.assert_not_called()
    conn.invalidate.assert_called_once_with()
    assert manager.provider._tx is None
