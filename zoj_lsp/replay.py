"""Persistent, bounded nonce consumption; no identity or source is stored here."""
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading


class ReplayError(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class ReplayLedger:
    """Commit each nonce before admission so a gateway restart cannot replay it."""
    def __init__(self, path: Path, max_entries: int):
        self.path = Path(path)
        self.max_entries = max_entries
        self.lock = threading.Lock()
        self.connection = None
        try:
            if type(max_entries) is not int or max_entries < 1:
                raise ValueError()
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.path.parent.is_symlink() or self.path.is_symlink():
                raise ValueError()
            self.path.parent.chmod(0o700)
            try:
                descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                    raise ValueError()
            finally:
                os.close(descriptor)
            self.connection = sqlite3.connect(self.path, timeout=1, isolation_level=None, check_same_thread=False)
            self.connection.execute("PRAGMA journal_mode=DELETE")
            self.connection.execute("PRAGMA synchronous=EXTRA")
            self.connection.execute("PRAGMA trusted_schema=OFF")
            self.connection.execute("CREATE TABLE IF NOT EXISTS consumed_nonces (issuer TEXT NOT NULL, jti TEXT NOT NULL, expires_at INTEGER NOT NULL, PRIMARY KEY(issuer,jti))")
            self.connection.execute("CREATE INDEX IF NOT EXISTS consumed_nonces_expiry ON consumed_nonces(expires_at)")
            parent = os.open(self.path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            if self.connection is not None:
                self.connection.close()
                self.connection = None
            raise ReplayError("persistence_unavailable") from None

    def consume(self, issuer: str, jti: str, expires_at: int, now: int) -> None:
        if (issuer not in {"contest", "problems"} or not isinstance(jti, str)
                or not re.fullmatch(r"[0-9a-f]{32}", jti)
                or type(now) is not int or type(expires_at) is not int
                or not 0 <= now <= expires_at < 2**63):
            raise ReplayError("persistence_unavailable")
        with self.lock:
            connection = self.connection
            if connection is None:
                raise ReplayError("persistence_unavailable")
            try:
                # Single writer transaction covers pruning, uniqueness, capacity
                # and the durable insert. No unexpired nonce is ever evicted.
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("DELETE FROM consumed_nonces WHERE expires_at < ?", (now,))
                if connection.execute("SELECT 1 FROM consumed_nonces WHERE issuer=? AND jti=?", (issuer, jti)).fetchone():
                    raise ReplayError("ticket_reused")
                count = connection.execute("SELECT count(*) FROM consumed_nonces").fetchone()[0]
                if count >= self.max_entries:
                    raise ReplayError("capacity")
                connection.execute("INSERT INTO consumed_nonces(issuer,jti,expires_at) VALUES (?,?,?)", (issuer, jti, expires_at))
                connection.commit()
            except ReplayError:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
                raise
            except (sqlite3.Error, OSError, ValueError, TypeError):
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
                raise ReplayError("persistence_unavailable") from None

    def close(self):
        with self.lock:
            if self.connection is not None:
                self.connection.close()
                self.connection = None
