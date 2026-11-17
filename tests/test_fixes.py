"""Testes isolados das correções (sem banco de dados real, sem Qt).

Rodar a partir da pasta do projeto:
    .venv38\\Scripts\\python -m unittest tests.test_fixes -v
"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backup_app import backup, history, restore, settings


class FileNameTests(unittest.TestCase):
    def test_invalid_characters_are_replaced(self):
        self.assertEqual(backup.backup_file_name("a/b\\c:d", "2026-01-01_1200", ".bak"),
                         "a_b_c_d_2026-01-01_1200.bak")

    def test_plain_name_is_unchanged(self):
        self.assertEqual(backup.backup_file_name("vendas", "2026-01-01_1200", ".sql"),
                         "vendas_2026-01-01_1200.sql")

    def test_retention_finds_sanitized_files(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            old = folder / backup.backup_file_name("a/b", "2020-01-01_1200", ".bak")
            new = folder / backup.backup_file_name("a/b", "2026-01-01_1200", ".bak")
            old.write_text("x")
            new.write_text("x")
            removed = backup.apply_retention(folder, "a/b", ".bak", 7)
            self.assertEqual(removed, 1)
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())


class CharsetTests(unittest.TestCase):
    def test_versions(self):
        self.assertEqual(backup.mysql_charset("5.1.73-community"), "utf8")
        self.assertEqual(backup.mysql_charset("5.5.2"), "utf8")
        self.assertEqual(backup.mysql_charset("5.5.3"), "utf8mb4")
        self.assertEqual(backup.mysql_charset("8.0.36"), "utf8mb4")
        self.assertEqual(backup.mysql_charset(""), "utf8")


class DumpFallbackTests(unittest.TestCase):
    """_dump_mysql com o mysqldump simulado: confere as flags de cada tentativa."""

    def run_dump(self, outcomes):
        calls = []
        creds = SimpleNamespace(host="h", port=3306, user="u", password="p")

        def fake_run(mysqldump, defaults_file, creds_, database, partial, flags, charset="utf8", on_size=None):
            calls.append((list(flags), charset))
            returncode, stderr = outcomes[len(calls) - 1]
            if returncode == 0:
                Path(partial).write_bytes(b"data\n-- Dump completed on 2026\n")
            return SimpleNamespace(returncode=returncode, stderr=stderr)

        with tempfile.TemporaryDirectory() as folder:
            defaults = Path(folder) / "d.cnf"
            defaults.write_text("x")
            destination = Path(folder) / "db_2026-01-01_1200.sql"
            with mock.patch.object(backup, "_run_mysqldump_cmd", fake_run), \
                    mock.patch.object(backup, "_write_mysql_defaults_file", return_value=defaults):
                result = backup._dump_mysql("mysqldump", creds, "db", destination, "8.0.36")
        return result, calls

    def test_routines_fallback_keeps_column_statistics_and_warns(self):
        result, calls = self.run_dump([
            (2, "unknown column COLUMN_STATISTICS"),
            (2, "cannot load from mysql.proc"),
            (0, ""),
        ])
        self.assertTrue(result.success)
        self.assertIn("--routines", calls[1][0])
        self.assertIn("--column-statistics=0", calls[2][0])
        self.assertNotIn("--routines", calls[2][0])
        self.assertIn("sem procedures", result.message)

    def test_generic_routines_word_does_not_trigger_fallback(self):
        result, calls = self.run_dump([(2, "Access denied; routines are cool")])
        self.assertFalse(result.success)
        self.assertEqual(len(calls), 1)

    def test_old_mysqldump_falls_back_to_utf8(self):
        result, calls = self.run_dump([(2, "Character set 'utf8mb4' is not a supported character set"), (0, "")])
        self.assertTrue(result.success)
        self.assertEqual([charset for _flags, charset in calls], ["utf8mb4", "utf8"])

    def test_single_transaction_is_used(self):
        _result, calls = self.run_dump([(0, "")])
        self.assertIn("--single-transaction", calls[0][0])


class RunBackupTests(unittest.TestCase):
    def run_backup(self, mysql, sqlserver, history_record=None):
        with tempfile.TemporaryDirectory() as folder:
            lock_file = Path(folder) / "backup.lock"
            fake_settings = SimpleNamespace(use_mysql=True, use_sql_server=True)
            recorded = []
            patches = [
                mock.patch.object(backup, "BACKUP_LOCK_FILE", lock_file),
                mock.patch.object(backup, "load_settings", return_value=fake_settings),
                mock.patch.object(backup, "load_key", return_value=b"k"),
                mock.patch.object(backup, "SecretBox", lambda key: None),
                mock.patch.object(backup, "load_credentials",
                                  return_value=SimpleNamespace(mysql=None, sqlserver=None)),
                mock.patch.object(backup, "backup_mysql", mysql),
                mock.patch.object(backup, "backup_sqlserver", sqlserver),
                mock.patch.object(backup.history, "record", history_record or recorded.append),
            ]
            for patch in patches:
                patch.start()
            try:
                report = backup.run_backup("teste")
            finally:
                for patch in patches:
                    patch.stop()
            return report, recorded

    def test_mysql_crash_does_not_skip_sql_server(self):
        def broken_mysql(*_args):
            raise OSError("disco cheio")

        ok = backup.BackupResult("SQL Server", "vendas", True, "ok", "x.bak", True)
        report, recorded = self.run_backup(broken_mysql, lambda *_args: [ok])
        self.assertEqual([r.engine for r in report.results], ["MySQL", "SQL Server"])
        self.assertFalse(report.results[0].success)
        self.assertTrue(report.results[1].success)
        self.assertIsNone(report.error)
        self.assertEqual(len(recorded), 1)

    def test_history_is_written_while_lock_is_held(self):
        seen = {}

        def record(_report):
            lock = backup.InterProcessLock(backup.BACKUP_LOCK_FILE)
            seen["acquired_by_other"] = lock.acquire()
            lock.release()

        ok = backup.BackupResult("MySQL", "a", True, "ok", "a.sql", True)
        self.run_backup(lambda *_args: [ok], lambda *_args: [ok], record)
        self.assertFalse(seen["acquired_by_other"])


class HistoryTests(unittest.TestCase):
    def test_unknown_database_keys_are_ignored(self):
        item = {"engine": "MySQL", "database": "a", "success": True, "message": "ok", "novo": 1}
        entry = history._parse_database(item)
        self.assertEqual(entry.database, "a")

    def test_load_survives_unknown_keys_and_invalid_bytes(self):
        line = json.dumps({
            "started": "2026-01-01T10:00:00", "finished": "2026-01-01T10:01:00", "origin": "manual",
            "success": True, "summary": "ok",
            "databases": [{"engine": "MySQL", "database": "a", "success": True, "message": "ok", "extra": 1}],
        })
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "history.jsonl"
            path.write_bytes(line.encode() + b"\n\xff\xfe invalido\n")
            with mock.patch.object(history, "HISTORY_FILE", path):
                entries = history.load()
                history._trim()  # não pode lançar com bytes inválidos
        self.assertEqual(len(entries), 1)

    def test_record_never_raises(self):
        report = SimpleNamespace(started=history.datetime.now(), finished=None, origin="x", success=True,
                                 results=[], summary=lambda: "s")
        with mock.patch.object(history, "_trim", side_effect=UnicodeDecodeError("utf-8", b"", 0, 1, "x")), \
                tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(history, "HISTORY_FILE", Path(folder) / "h.jsonl"):
            history.record(report)


class RestoreNameTests(unittest.TestCase):
    def test_trailing_newline_is_rejected(self):
        self.assertIsNotNone(restore.target_problem("banco\n"))

    def test_valid_name(self):
        self.assertIsNone(restore.target_problem("banco_novo"))


class SettingsTests(unittest.TestCase):
    def test_rules_load_without_schedule_section(self):
        content = "[Rule1]\nenabled = True\ndays = Segunda\nmode = times\ntimes = 08:00\n"
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.ini"
            path.write_text(content, encoding="utf-8")
            with mock.patch.object(settings, "SETTINGS_FILE", path):
                loaded = settings.load_settings()
        self.assertEqual(len(loaded.rules), 1)

    def test_invalid_bytes_do_not_raise(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.ini"
            path.write_bytes(b"[Schedule]\nretention_days = \xff\xfe\n")
            with mock.patch.object(settings, "SETTINGS_FILE", path):
                loaded = settings.load_settings()
        self.assertEqual(loaded.rules, [])


if __name__ == "__main__":
    unittest.main()
