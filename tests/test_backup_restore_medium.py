"""Testes: .bak.part, carimbo com segundos, check_sql_dump e arquivo .cnf do MySQL (sem banco real)."""

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backup_app import backup, restore


class PartCursor:
    """Simula o SQL Server gravando no disco local e permite falhar em um comando."""

    def __init__(self, fail_on=None):
        self.statements = []
        self.fail_on = fail_on

    def execute(self, statement):
        self.statements.append(statement)
        if statement.startswith("BACKUP"):
            path = statement.split("DISK = N'")[1] if "DISK = N'" in statement else statement.split("DISK = '")[1]
            Path(path.split("'")[0]).write_bytes(b"bak")
        if self.fail_on and statement.startswith(self.fail_on):
            raise RuntimeError("falhou")

    def nextset(self):
        return False


class SqlServerPartTests(unittest.TestCase):
    def test_success_renames_part_after_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            final = Path(tmp) / "db_2026-01-01_1200.bak"
            cursor = PartCursor()
            backup.backup_and_verify(cursor, "db", str(final))
            self.assertTrue(final.is_file())
            self.assertFalse(Path(str(final) + ".part").exists())
            self.assertIn(".bak.part", cursor.statements[0])
            self.assertIn(".bak.part", cursor.statements[1])

    def test_failed_verify_keeps_previous_backup_and_removes_part(self):
        with tempfile.TemporaryDirectory() as tmp:
            final = Path(tmp) / "db_2026-01-01_1200.bak"
            final.write_bytes(b"old")
            with self.assertRaises(RuntimeError):
                backup.backup_and_verify(PartCursor(fail_on="RESTORE VERIFYONLY"), "db", str(final))
            self.assertEqual(final.read_bytes(), b"old")
            self.assertFalse(Path(str(final) + ".part").exists())

    def test_part_is_ignored_by_list_backups(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "db_2026-01-01_1200.bak.part").write_bytes(b"x")
            self.assertEqual(backup.list_backups(Path(tmp), ".bak"), {})

    def test_inaccessible_folder_writes_directly(self):
        cursor = PartCursor()
        destination = r"Z:\pasta\inexistente\db_2026-01-01_1200.bak"
        cursor.execute = lambda statement: cursor.statements.append(statement)
        backup.backup_and_verify(cursor, "db", destination)
        self.assertNotIn(".part", cursor.statements[0])


class StampTests(unittest.TestCase):
    def test_list_backups_accepts_both_formats(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "db_2026-01-01_1200.sql").write_text("a")
            Path(tmp, "db_antes_da_restauracao_2026-01-01_120005.sql").write_text("b")
            found = backup.list_backups(Path(tmp), ".sql")
            self.assertEqual(found["db"][0][0], datetime(2026, 1, 1, 12, 0))
            self.assertEqual(found["db_antes_da_restauracao"][0][0], datetime(2026, 1, 1, 12, 0, 5))

    def test_mysql_safety_copy_refuses_existing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = SimpleNamespace(mysqldump_path="", backup_root=Path(tmp), compress_backups=False)
            now = datetime(2026, 1, 1, 12, 0, 5)
            existing = Path(tmp) / restore.MYSQL_FOLDER
            existing.mkdir()
            name = backup.backup_file_name("db" + restore.SAFETY_SUFFIX, now.strftime(backup.STAMP_FORMAT_SECONDS), ".sql")
            (existing / name).write_text("antiga")
            with mock.patch.object(restore, "find_mysqldump", return_value="x"), \
                    mock.patch.object(restore, "datetime") as fake_datetime:
                fake_datetime.now.return_value = now
                with self.assertRaises(restore.RestoreError):
                    restore._safety_copy_mysql(settings, None, "db", "8.0")
            self.assertEqual((existing / name).read_text(), "antiga")


class CheckSqlDumpTests(unittest.TestCase):
    def _check(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.sql"
            path.write_text(text + "\n-- Dump completed on 2026\n", encoding="utf-8")
            with mock.patch.object(restore, "dump_is_complete", return_value=True):
                restore.check_sql_dump(path)

    def test_use_inside_multiline_insert_is_data(self):
        self._check("CREATE TABLE t (a text);\nINSERT INTO t VALUES ('linha\nUSE outro;\nfim');")

    def test_top_level_use_is_refused(self):
        with self.assertRaises(restore.RestoreError):
            self._check("CREATE TABLE t (a int);\nUSE `outro`;")

    def test_create_database_is_refused(self):
        with self.assertRaises(restore.RestoreError):
            self._check("CREATE DATABASE x;")


class DefaultsFileTests(unittest.TestCase):
    def test_file_in_content_dir_with_escaped_host_and_no_env_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            creds = SimpleNamespace(host='ho"st', port=3306, user="u", password="p")
            with mock.patch.object(backup, "CONTENT_DIR", Path(tmp)):
                path = backup._write_mysql_defaults_file(creds)
            try:
                self.assertEqual(path.parent, Path(tmp) / "tmp")
                self.assertIn('host="ho\\"st"', path.read_text(encoding="utf-8"))
            finally:
                path.unlink()

    def test_mysql_pwd_not_in_environment(self):
        captured = {}

        class Proc:
            def wait(self, timeout=None):
                return 0

        def fake_popen(command, env=None, **kwargs):
            captured["env"] = env
            return Proc()

        creds = SimpleNamespace(host="h", port=3306, user="u", password="segredo")
        with mock.patch.dict(os.environ, {"MYSQL_PWD": "velha"}), \
                mock.patch.object(backup.subprocess, "Popen", fake_popen):
            backup._run_mysqldump_cmd("mysqldump", Path("x.cnf"), creds, "db", Path("o.sql"), [])
        self.assertNotIn("MYSQL_PWD", captured["env"])


if __name__ == "__main__":
    unittest.main()
