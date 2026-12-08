import concurrent.futures
from pathlib import Path
import sqlite3
import stat

import pytest

from zoj_lsp.replay import ReplayError, ReplayLedger


def test_consumed_nonce_survives_a_new_gateway_ledger(tmp_path):
    path = tmp_path / "state/replay.sqlite3"
    first = ReplayLedger(path, 8)
    first.consume("contest", "a" * 32, 1035, 1000)
    first.close()
    second = ReplayLedger(path, 8)
    with pytest.raises(ReplayError, match="ticket_reused"):
        second.consume("contest", "a" * 32, 1035, 1001)
    second.consume("problems", "a" * 32, 1035, 1001)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    columns = [row[1] for row in second.connection.execute("PRAGMA table_info(consumed_nonces)")]
    assert columns == ["issuer", "jti", "expires_at"]
    second.close()


def test_full_ledger_never_evicts_unexpired_nonce_and_prunes_only_expired(tmp_path):
    ledger = ReplayLedger(tmp_path / "state/replay.sqlite3", 1)
    ledger.consume("contest", "a" * 32, 1035, 1000)
    with pytest.raises(ReplayError, match="capacity"):
        ledger.consume("contest", "b" * 32, 1060, 1035)
    with pytest.raises(ReplayError, match="ticket_reused"):
        ledger.consume("contest", "a" * 32, 1060, 1035)
    ledger.consume("contest", "b" * 32, 1060, 1036)
    assert ledger.connection.execute("SELECT jti FROM consumed_nonces").fetchall() == [("b" * 32,)]
    ledger.close()


def test_two_connections_cannot_consume_the_same_nonce_concurrently(tmp_path):
    path = tmp_path / "state/replay.sqlite3"
    ledgers = [ReplayLedger(path, 8), ReplayLedger(path, 8)]
    def consume(ledger):
        try:
            ledger.consume("contest", "a" * 32, 1035, 1000)
            return "accepted"
        except ReplayError as error:
            return error.reason
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        results = list(pool.map(consume, ledgers))
    assert sorted(results) == ["accepted", "ticket_reused"]
    for ledger in ledgers:
        ledger.close()


def test_failed_persistence_never_accepts_or_falls_back_to_memory(tmp_path):
    ledger = ReplayLedger(tmp_path / "state/replay.sqlite3", 8)
    ledger.connection.execute("PRAGMA query_only=ON")
    with pytest.raises(ReplayError, match="persistence_unavailable"):
        ledger.consume("contest", "a" * 32, 1035, 1000)
    ledger.connection.execute("PRAGMA query_only=OFF")
    assert ledger.connection.execute("SELECT count(*) FROM consumed_nonces").fetchone()[0] == 0
    ledger.close()
    with pytest.raises(ReplayError, match="persistence_unavailable"):
        ledger.consume("contest", "b" * 32, 1035, 1000)
    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"not a sqlite database")
    corrupt.chmod(0o600)
    with pytest.raises(ReplayError, match="persistence_unavailable"):
        ReplayLedger(corrupt, 8)


def test_symlink_or_world_readable_ledger_is_rejected(tmp_path):
    target = tmp_path / "original.sqlite3"
    target.touch(mode=0o600)
    symlink = tmp_path / "link.sqlite3"
    symlink.symlink_to(target)
    with pytest.raises(ReplayError, match="persistence_unavailable"):
        ReplayLedger(symlink, 8)
    target.chmod(0o644)
    with pytest.raises(ReplayError, match="persistence_unavailable"):
        ReplayLedger(target, 8)
