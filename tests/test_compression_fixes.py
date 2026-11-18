"""Correções da compressão: leitura corrompida na restauração, check_sql_dump, 1844, .part antigos.

Rodar a partir da pasta do projeto:
    python -W ignore -m unittest tests.test_compression_fixes -v
"""

import gzip
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backup_app import backup, restore

CREDS = SimpleNamespace(host="localhost", port=3306, user="u", password="p", configured=True)
GOOD_DUMP = b"CREATE TABLE t (a int);\nINSERT INTO t VALUES (1);\n-- Dump completed on 2026-11-17\n"
REAL_POPEN = subprocess.Popen
MSG_1844 = "[42000] [Microsoft][ODBC] (1844) BACKUP DATABASE WITH COMPRESSION is not supported on Express Edition"


def write_gz(path, data):
    with gzip.open(str(path), "wb") as file:
        file.write(data)


class _Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name)

    def fake_client(self):
        client = self.folder / "client.py"
        client.write_text("import sys\nsys.stdin.buffer.read()\n", encoding="utf-8")
        return lambda command, **kwargs: REAL_POPEN([sys.executable, str(client)], **kwargs)


class CorruptImportTests(_Tmp):
    def test_corrupt_gz_stream_raises_restore_error_without_waiting_for_watchdog(self):
        payload = b"".join(b"INSERT INTO t VALUES (%d,'%x');\n" % (i, i * 2654435761) for i in range(200000))
        dump = self.folder / "d.sql.gz"
        write_gz(dump, payload)
        data = bytearray(dump.read_bytes())
        middle = len(data) // 2
        for offset in range(middle, middle + 64):
            data[offset] ^= 0xFF
        dump.write_bytes(bytes(data))
        started = time.time()
        with mock.patch.object(subprocess, "Popen", self.fake_client()), \
                mock.patch.object(restore, "MYSQL_RESTORE_TIMEOUT", 300), \
                mock.patch.object(restore, "_write_mysql_defaults_file", return_value=self.folder / "d.cnf"):
            with self.assertRaises(restore.RestoreError) as ctx:
                restore._import_dump("mysql", CREDS, "alvo", str(dump))
        self.assertIn("corrompido", str(ctx.exception))
        self.assertLess(time.time() - started, 30)

    def test_truncated_gz_raises_restore_error(self):
        dump = self.folder / "t.sql.gz"
        write_gz(dump, GOOD_DUMP * 50000)
        dump.write_bytes(dump.read_bytes()[:-2000])
        with mock.patch.object(subprocess, "Popen", self.fake_client()), \
                mock.patch.object(restore, "_write_mysql_defaults_file", return_value=self.folder / "d.cnf"):
            with self.assertRaises(restore.RestoreError):
                restore._import_dump("mysql", CREDS, "alvo", str(dump))


class CheckSqlDumpTests(_Tmp):
    def test_gz_is_decompressed_only_once(self):
        path = self.folder / "a.sql.gz"
        write_gz(path, GOOD_DUMP)
        opened = []
        real_open = gzip.GzipFile

        def counting(*args, **kwargs):
            opened.append(1)
            return real_open(*args, **kwargs)

        with mock.patch.object(gzip, "GzipFile", counting), \
                mock.patch.object(gzip, "open", side_effect=AssertionError("segunda passada")):
            restore.check_sql_dump(path)
        self.assertEqual(len(opened), 1)

    def test_gz_without_end_marker_and_truncated_are_refused(self):
        path = self.folder / "a.sql.gz"
        write_gz(path, b"CREATE TABLE t (a int);\n")
        with self.assertRaises(restore.RestoreError) as ctx:
            restore.check_sql_dump(path)
        self.assertIn("dump completo", str(ctx.exception))
        write_gz(path, GOOD_DUMP * 50000)
        path.write_bytes(path.read_bytes()[:-2000])
        with self.assertRaises(restore.RestoreError) as ctx:
            restore.check_sql_dump(path)
        self.assertIn("dump completo", str(ctx.exception))

    def test_plain_sql_and_use_statement(self):
        path = self.folder / "a.sql"
        path.write_bytes(GOOD_DUMP)
        restore.check_sql_dump(path)
        path.write_bytes(b"USE other;\n" + GOOD_DUMP)
        with self.assertRaises(restore.RestoreError) as ctx:
            restore.check_sql_dump(path)
        self.assertIn("USE", str(ctx.exception))

    def test_use_inside_multiline_insert_is_data(self):
        path = self.folder / "a.sql.gz"
        write_gz(path, b"INSERT INTO t VALUES (1),\n(2),\nUSE x,\n(3);\n-- Dump completed\n")
        restore.check_sql_dump(path)

    def test_huge_line_without_newline_is_refused(self):
        for name in ("a.sql.gz", "a.sql"):
            path = self.folder / name
            data = b"INSERT INTO t VALUES ('" + b"x" * (5 * 1024 * 1024) + b"');\n-- Dump completed\n"
            if name.endswith(".gz"):
                write_gz(path, data)
            else:
                path.write_bytes(data)
            with mock.patch.object(restore, "MAX_DUMP_LINE", 2 * 1024 * 1024):
                with self.assertRaises(restore.RestoreError) as ctx:
                    restore.check_sql_dump(path)
            self.assertIn("linha grande", str(ctx.exception))
            # com o teto normal a mesma linha (5 MiB) é aceita, mesmo atravessando vários pedaços
            restore.check_sql_dump(path)

    def test_use_after_long_line_is_still_detected(self):
        path = self.folder / "a.sql"
        path.write_bytes(b"-- " + b"x" * (3 * 1024 * 1024) + b"\nUSE other;\n-- Dump completed\n")
        with self.assertRaises(restore.RestoreError):
            restore.check_sql_dump(path)


class CompressionUnsupportedTests(unittest.TestCase):
    def test_real_1844_message_triggers_fallback(self):
        self.assertTrue(backup._compression_unsupported(Exception(MSG_1844)))

    def test_loose_1844_does_not(self):
        for msg in (r"Cannot open backup device C:\bk1844\x.bak", "wrote 18441 bytes", "error 1844 compress",
                    "(18441) compress failed"):
            self.assertFalse(backup._compression_unsupported(Exception(msg)), msg)

    def test_unrelated_error_propagates_without_fallback(self):
        statements = []

        class Cursor:
            def execute(self, statement):
                statements.append(statement)
                raise Exception(r"Cannot open backup device C:\bk1844\x.bak")

            def nextset(self):
                return False

        backup._compression_fallback_logged = False
        with self.assertRaises(Exception) as ctx:
            backup.backup_and_verify(Cursor(), "db", r"C:\pasta_que_nao_existe_xyz\db.bak", compress=True)
        self.assertIn("bk1844", str(ctx.exception))
        self.assertEqual(len(statements), 1)


class StalePartTests(_Tmp):
    def test_old_parts_removed_recent_and_others_kept(self):
        old_names = ["a_2026-01-01_1200.sql.part", "a_2026-01-01_1200.sql.gz.part", "b_2026-01-01_1200.bak.part"]
        keep_names = ["new_2026-01-01_1200.sql.part", "a_2026-01-01_1200.sql", "a_2026-01-01_1200.sql.gz",
                      "b_2026-01-01_1200.bak", "notes.part", "x.txt"]
        past = time.time() - 7200
        for name in old_names + keep_names:
            (self.folder / name).write_bytes(b"x")
        for name in old_names + ["a_2026-01-01_1200.sql", "notes.part"]:
            os.utime(str(self.folder / name), (past, past))
        self.assertEqual(backup.cleanup_stale_parts(self.folder), 3)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), sorted(keep_names))

    def test_missing_folder_returns_zero(self):
        self.assertEqual(backup.cleanup_stale_parts(self.folder / "nao_existe"), 0)

    def test_backup_mysql_cleans_old_parts_first(self):
        from backup_app.settings import AppSettings
        mysql_dir = self.folder / backup.MYSQL_FOLDER
        mysql_dir.mkdir()
        old = mysql_dir / "a_2026-01-01_1200.sql.part"
        old.write_bytes(b"x")
        past = time.time() - 7200
        os.utime(str(old), (past, past))
        settings = AppSettings(backup_dir=str(self.folder))
        with mock.patch.object(backup, "find_mysqldump", return_value="mysqldump"), \
                mock.patch.object(backup, "get_mysql_databases_and_version", return_value=([], "8")):
            backup.backup_mysql(settings, CREDS, "2026-06-01_1200")
        self.assertFalse(old.exists())


class UnlinkFailureTests(unittest.TestCase):
    def test_unlink_oserror_after_1844_still_retries_without_compression(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = os.path.join(tmp, "db.bak")
            statements = []

            class Cursor:
                def execute(self, statement):
                    statements.append(statement)
                    if "COMPRESSION" in statement:
                        Path(destination + ".part").write_bytes(b"")
                        raise Exception(MSG_1844)

                def nextset(self):
                    return False

            real_unlink = Path.unlink
            calls = []

            def flaky(self_path, *args, **kwargs):
                if self_path.name.endswith(".bak.part") and not calls:
                    calls.append(1)
                    raise PermissionError("travado")
                return real_unlink(self_path, *args, **kwargs)

            backup._compression_fallback_logged = False
            with mock.patch.object(Path, "unlink", flaky):
                backup.backup_and_verify(Cursor(), "db", destination, compress=True)
            self.assertEqual(len(statements), 3)  # com compressão, sem compressão, VERIFYONLY
            self.assertNotIn("COMPRESSION", statements[1])
            self.assertTrue(os.path.isfile(destination))


if __name__ == "__main__":
    unittest.main()