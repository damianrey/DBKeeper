"""Testes da barra de progresso (sem banco de dados real).

Rodar a partir da pasta do projeto:
    .venv38\\Scripts\\python -m unittest tests.test_progress -v
"""

import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backup_app import backup, restore

REAL_POPEN = subprocess.Popen
CREDS = SimpleNamespace(host="localhost", port=3306, user="u", password="p")


class FakeCursor:
    """Cursor do pyodbc simulado: cada conjunto de resultados traz suas mensagens."""

    def __init__(self, batches, with_messages=True):
        self._batches = list(batches)
        self._with_messages = with_messages
        self.statements = []

    def _load(self):
        batch = self._batches.pop(0) if self._batches else []
        if self._with_messages:
            self.messages = [("01000", f"[Microsoft][SQL Server]{text}") for text in batch]

    def execute(self, statement):
        self.statements.append(statement)
        self._load()

    def nextset(self):
        if not self._batches:
            return False
        self._load()
        return True


class PercentMessageTests(unittest.TestCase):
    def test_percent_messages_are_reported(self):
        seen = []
        cursor = FakeCursor([["10 percent processed."], ["55 percent processed.", "100 percent processed."],
                             ["Processed 2000 pages for database 'x'."]])
        backup.execute_all(cursor, "BACKUP ...", seen.append)
        self.assertEqual(seen, [0.10, 0.55, 1.0])

    def test_cursor_without_messages_is_ignored(self):
        seen = []
        backup.execute_all(FakeCursor([["10 percent processed."]], with_messages=False), "BACKUP ...", seen.append)
        self.assertEqual(seen, [])

    def test_backup_and_verify_split(self):
        seen = []
        per_statement = [[["50 percent processed."], ["100 percent processed."]],  # BACKUP
                         [["100 percent processed."]]]                              # VERIFYONLY
        cursor = FakeCursor([])
        original_execute = cursor.execute

        def execute(statement):
            cursor._batches = per_statement.pop(0)
            original_execute(statement)

        cursor.execute = execute
        backup.backup_and_verify(cursor, "vendas", r"C:\b\vendas.bak", seen.append)
        self.assertAlmostEqual(seen[0], 0.45)
        self.assertAlmostEqual(seen[1], 0.90)
        self.assertAlmostEqual(seen[-1], 1.0)
        self.assertIn("STATS = 5", cursor.statements[0])
        self.assertIn("STATS = 5", cursor.statements[1])


class HelperTests(unittest.TestCase):
    def test_throttled_only_reports_new_percent(self):
        seen = []
        report = backup.throttled(seen.append)
        for fraction in (0.001, 0.002, 0.011, 0.5, 0.501, 1.2):
            report(fraction)
        self.assertEqual(seen, [0.001, 0.011, 0.5, 1.0])

    def test_sub_range(self):
        seen = []
        backup.sub_range(seen.append, 0.4, 0.6)(0.5)
        self.assertAlmostEqual(seen[0], 0.7)

    def test_restore_stage_announces_start(self):
        seen = []
        callback = restore._stage(lambda label, fraction: seen.append((label, fraction)), "Restaurando", 0.5, 0.5)
        callback(1.0)
        self.assertEqual(seen, [("Restaurando", 0.5), ("Restaurando", 1.0)])

    def test_progress_value(self):
        from backup_app.ui import PROGRESS_STEPS, progress_value
        self.assertEqual(progress_value(1, 4, 0.5), PROGRESS_STEPS * 3 // 8)
        self.assertEqual(progress_value(2, 4, -1), PROGRESS_STEPS // 2)
        self.assertEqual(progress_value(0, 1, -1), -1)
        self.assertEqual(progress_value(0, 0, 0.5), -1)


class DumpEstimateTests(unittest.TestCase):
    def test_estimate_is_capped_until_the_end(self):
        seen = []

        def fake_run(mysqldump, defaults_file, creds, database, partial, flags, charset="utf8", on_size=None):
            on_size(500)
            on_size(5000)  # o .sql pode ficar maior que o banco
            Path(partial).write_bytes(b"x\n-- Dump completed\n")
            return SimpleNamespace(returncode=0, stderr="")

        with tempfile.TemporaryDirectory() as folder:
            with mock.patch.object(backup, "_run_mysqldump_cmd", fake_run):
                result = backup._dump_mysql("mysqldump", CREDS, "db", Path(folder) / "db.sql", "8.0.1",
                                            1000, seen.append)
        self.assertTrue(result.success)
        self.assertEqual(seen, [0.5, 0.99, 1.0])


class ProcessTests(unittest.TestCase):
    """Executa scripts Python no lugar do mysqldump e do mysql."""

    def setUp(self):
        self._folder = tempfile.TemporaryDirectory()
        self.folder = Path(self._folder.name)

    def tearDown(self):
        self._folder.cleanup()

    def script(self, name, body):
        path = self.folder / name
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        return str(path)

    def popen_running(self, script, *extra):
        def fake_popen(command, **kwargs):
            partial = next((arg.split("=", 1)[1] for arg in command if arg.startswith("--result-file=")), "")
            return REAL_POPEN([sys.executable, script, partial, *extra], **kwargs)
        return mock.patch.object(subprocess, "Popen", fake_popen)

    def test_mysqldump_progress_and_stderr(self):
        writer = self.script("dump.py", """
            import sys, time
            with open(sys.argv[1], "wb") as out:
                for _ in range(4):
                    out.write(b"x" * 1000)
                    out.flush()
                    time.sleep(0.6)
            sys.stderr.write("aviso do dump")
        """)
        sizes = []
        with self.popen_running(writer):
            process = backup._run_mysqldump_cmd("mysqldump", Path("d.cnf"), CREDS, "db",
                                                self.folder / "db.part", [], "utf8", sizes.append)
        self.assertEqual(process.returncode, 0)
        self.assertIn("aviso do dump", process.stderr)
        self.assertTrue(sizes and sizes == sorted(sizes))

    def test_mysqldump_timeout_kills_process(self):
        sleeper = self.script("slow.py", "import time\ntime.sleep(30)\n")
        with self.popen_running(sleeper), mock.patch.object(backup, "MYSQLDUMP_TIMEOUT", 0.3):
            with self.assertRaises(subprocess.TimeoutExpired):
                backup._run_mysqldump_cmd("mysqldump", Path("d.cnf"), CREDS, "db", self.folder / "x.part", [])

    def test_import_reports_bytes_sent(self):
        received = self.folder / "received.txt"
        reader = self.script("client.py", """
            import sys
            data = sys.stdin.buffer.read()
            open(sys.argv[2], "w").write(str(len(data)))
        """)
        dump = self.folder / "dump.sql"
        dump.write_bytes(b"y" * (3 * 1024 * 1024 + 10))
        seen = []
        with self.popen_running(reader, str(received)):
            restore._import_dump("mysql", CREDS, "alvo", str(dump), seen.append)
        self.assertEqual(int(received.read_text()), dump.stat().st_size)
        self.assertEqual(len(seen), 4)
        self.assertAlmostEqual(seen[-1], 1.0)

    def test_import_failure_reports_stderr(self):
        failing = self.script("fail.py", """
            import sys
            sys.stderr.write("ERROR 1064: erro de sintaxe")
            sys.exit(1)
        """)
        dump = self.folder / "dump.sql"
        dump.write_bytes(b"z" * (4 * 1024 * 1024))
        with self.popen_running(failing):
            with self.assertRaises(restore.RestoreError) as caught:
                restore._import_dump("mysql", CREDS, "alvo", str(dump))
        self.assertIn("1064", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
