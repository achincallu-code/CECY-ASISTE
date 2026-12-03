import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as module


class FakeCursor:
    def __init__(self, rows=()):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def __iter__(self):
        return iter(self._rows)


class FakePostgreSQLConnection:
    def __init__(self):
        self.queries = []

    def execute(self, query, parameters=()):
        self.queries.append((query, parameters))
        if "information_schema.columns" in query:
            return FakeCursor()
        return FakeCursor()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def close(self):
        pass


class PostgreSQLCompatibilityTests(unittest.TestCase):
    def test_sqlite_insert_ignore_and_placeholders_are_adapted(self):
        query = module.adapt_postgres_sql(
            "INSERT OR IGNORE INTO subjects(group_id,name) VALUES(?,?)"
        )
        self.assertEqual(
            query,
            "INSERT INTO subjects(group_id,name) VALUES(%s,%s) ON CONFLICT DO NOTHING",
        )

    def test_schema_uses_postgresql_types_and_timestamp_expressions(self):
        schema = module.adapt_postgres_schema(
            "CREATE TABLE files(id INTEGER PRIMARY KEY AUTOINCREMENT, document BLOB)"
        )
        self.assertEqual(
            schema,
            "CREATE TABLE files(id SERIAL PRIMARY KEY, document BYTEA)",
        )
        self.assertEqual(
            module.adapt_postgres_sql("UPDATE files SET updated_at=CURRENT_TIMESTAMP"),
            "UPDATE files SET updated_at=CURRENT_TIMESTAMP::text",
        )

    def test_postgresql_row_supports_sqlite_key_and_position_access(self):
        row = module.PostgreSQLRow(("id", "name"), (4, "Ana"))
        self.assertEqual(row["name"], "Ana")
        self.assertEqual(row[0], 4)
        self.assertEqual(tuple(row), (4, "Ana"))

    def test_postgresql_schema_initialization_uses_compatible_ddl(self):
        connection = FakePostgreSQLConnection()
        with patch.dict(os.environ, {"DATABASE_URL": "postgresql://user:pass@db.example/neon"}), \
                patch.object(module.psycopg, "connect", return_value=connection):
            module.init_db()

        schema = "\n".join(query for query, _ in connection.queries)
        self.assertIn("SERIAL PRIMARY KEY", schema)
        self.assertIn("document BYTEA NOT NULL", schema)
        self.assertIn("DEFAULT CURRENT_TIMESTAMP::text", schema)
        self.assertNotIn("AUTOINCREMENT", schema)
        self.assertNotIn("PRAGMA", schema)

    def test_neon_url_gets_ssl_when_not_explicit(self):
        with patch.dict(os.environ, {"DATABASE_URL": "postgres://user:pass@db.example/neon"}):
            self.assertEqual(
                module.postgres_url(),
                "postgresql://user:pass@db.example/neon?sslmode=require",
            )

    def test_health_probe_uses_local_database(self):
        original_path = module.DB_PATH
        try:
            with tempfile.TemporaryDirectory() as temporary_directory:
                module.DB_PATH = Path(temporary_directory) / "health.db"
                module.init_db()
                response = module.app.test_client().get("/health")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json, {"status": "ok"})
        finally:
            module.DB_PATH = original_path


if __name__ == "__main__":
    unittest.main()
