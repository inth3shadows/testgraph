import sqlite3
import unittest

from testgraph import integrity


class PendingRefsTest(unittest.TestCase):
    def test_locked_pending_count_blocks_when_schema_pin_matches(self):
        class LockedOnCount(sqlite3.Connection):
            def execute(self, sql, *args):
                if "FROM unresolved_refs" in sql:
                    raise sqlite3.OperationalError("database is locked")
                return super().execute(sql, *args)

        conn = sqlite3.connect(":memory:", factory=LockedOnCount)
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE schema_versions(version INTEGER);
            INSERT INTO schema_versions VALUES (8);
            CREATE TABLE unresolved_refs(status TEXT);
            CREATE TABLE files(path TEXT, indexed_at INTEGER);
        """)

        blocking, warnings = integrity.check(conn, ".", {}, schema_pin=8)
        assert any("pending" in problem for problem in blocking), (blocking, warnings)
