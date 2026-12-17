import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from engineering import postgres, sandbox
from tests.benchmarks import reproduce_laravel_54401 as laravel


class PostgresTests(unittest.TestCase):
    def test_resolver_cannot_attach_postgres(self):
        with self.assertRaisesRegex(ValueError, "resolver"):
            with sandbox._container("php", resolver=True, postgres=True):
                self.fail("Resolver started with a database")

    @patch("engineering.postgres.subprocess.run")
    def test_readiness_timeout_cleans_up_before_client_start(self, run):
        run.side_effect = [None, None, subprocess.TimeoutExpired("exec", 30), None, None]
        with self.assertRaises(subprocess.TimeoutExpired):
            with sandbox._container("php", postgres=True):
                self.fail("Client started before PostgreSQL was ready")
        create, launch, ready, stop, remove = [call.args[0] for call in run.call_args_list]
        server = launch[launch.index("--name") + 1]
        self.assertIn(postgres.IMAGE, launch)
        self.assertIn("--network=none", launch)
        self.assertIn(server, ready)
        self.assertEqual(stop[-3:], ["rm", "--force", server])
        self.assertEqual(remove[-3:], ["volume", "rm", create[-1]])

    @patch("engineering.postgres.subprocess.run")
    def test_client_failure_removes_client_before_server_and_socket(self, run):
        with self.assertRaisesRegex(RuntimeError, "fixture failed"):
            with sandbox._container("php", postgres=True) as session:
                name = session._name
                raise RuntimeError("fixture failed")
        commands = [call.args[0] for call in run.call_args_list]
        client = commands[3]
        self.assertIn("--network=none", client)
        self.assertIn("src=" + name + "-socket", client[client.index("--mount") + 1])
        self.assertTrue(client[client.index("--mount") + 1].endswith(",readonly"))
        self.assertEqual([cmd[-3:] for cmd in commands[-3:]], [
            ["rm", "--force", name],
            ["rm", "--force", name + "-pg"],
            ["volume", "rm", name + "-socket"],
        ])


class LaravelTests(unittest.TestCase):
    def setUp(self):
        self.data = {
            "integer.direct": {"ids": [10]}, "integer.eager": {"ids": [10]},
            "varchar.direct": {"ids": [10]},
            "varchar.eager": {"state": "42883", "error": "character varying = integer",
                              "sql": 'select * from integrations where "owner_id" in (1)'},
        }

    def test_requires_expected_failure_and_all_controls(self):
        self.assertTrue(laravel.reproduced(self.data))
        for case in self.data:
            with self.subTest(case=case):
                self.assertFalse(laravel.reproduced(self.data | {case: {"ids": [10, 11]}}))
        for field in ("state", "error", "sql"):
            eager = self.data["varchar.eager"] | {field: "unexpected"}
            self.assertFalse(laravel.reproduced(self.data | {"varchar.eager": eager}))

    @patch.object(laravel, "repository_session")
    def test_records_both_outcomes_without_overwriting(self, repository_session):
        session = repository_session.return_value.__enter__.return_value
        with tempfile.TemporaryDirectory() as directory, patch.object(laravel, "REPORTS", Path(directory)):
            for expected in (True, False):
                if not expected:
                    self.data["varchar.eager"] = {"ids": [10]}
                session._input.return_value = sandbox.Result(0, json.dumps(self.data).encode(), False)
                with redirect_stdout(io.StringIO()) as stream:
                    self.assertEqual(laravel.main(), 0 if expected else 1)
                report = json.loads(stream.getvalue())
                self.assertEqual(report["commit"], laravel.COMMIT)
                self.assertIs(report["reproduced"], expected)
            saved = [json.loads(p.read_text(encoding="utf-8")) for p in Path(directory).glob("*.json")]
            self.assertCountEqual([row["reproduced"] for row in saved], [True, False])
        repository_session.assert_called_with("laravel/framework", laravel.COMMIT, "php",
                                              profile="laravel-database", postgres=True)


@unittest.skipUnless(os.getenv("DAVID_DOCKER_TEST") == "1", "requires local Docker")
class LivePostgresTests(unittest.TestCase):
    def test_private_database_per_session(self):
        # Both sessions must be able to create the same table without a DROP.
        for _ in range(2):
            with sandbox._container("php", postgres=True) as session:
                check = session.run_command(["php", "-r", """
                    $host = getenv("DB_HOST");
                    if ($host !== getenv("PGHOST") || is_writable($host)) exit(1);
                    $db = new PDO("pgsql:host=$host;dbname=" . getenv("DB_DATABASE"),
                                  getenv("DB_USERNAME"), getenv("DB_PASSWORD"));
                    $sql = "SELECT current_user = 'david' AND current_database() = 'david'
                            AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole
                            AND inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''
                            FROM pg_roles WHERE rolname = current_user";
                    if ($db->query($sql)->fetchColumn() !== true) exit(2);
                    $db->exec("CREATE TABLE example (id integer PRIMARY KEY)");
                    $db->exec("INSERT INTO example VALUES (42)");
                """])
                self.assertEqual(check.returncode, 0, check.output)
                read = session.run_command(["php", "-r", """
                    $db = pg_connect("application_name=david_test");
                    echo pg_fetch_result(pg_query($db, "SELECT id FROM example"), 0, 0);
                """])
                self.assertEqual(read.returncode, 0, read.output)
                self.assertEqual(read.output, b"42")
