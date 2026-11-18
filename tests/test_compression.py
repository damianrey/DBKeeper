"""Testes da compressão dos backups (sem banco de dados real).

Rodar a partir da pasta do projeto:
    python -W ignore -m unittest tests.test_compression -v
"""

import gzip
import subprocess
import sys
import tempfile
import textwrap
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backup_app import backup, restore, settings as settings_module

REAL_POPEN = subprocess.Popen
CREDS = SimpleNamespace(host="localhost", port=3306, user="u", password="p")
GOOD_DUMP = b"CREATE TABLE t (a int);\nINSERT INTO t VALUES (1);\n-- Dump completed on 2026-11-17\n"


def write_gz(path: Path, data: bytes) -> None:
    with gzip.open(str(path), "wb") as file:
        file.write(data)


class _TempFolderCase(unittest.TestCase):
    def setUp(self):
        self._folder = tempfile.TemporaryDirectory()
        self.addCleanup(self._folder.cleanup)
        self.folder = Path(self._folder.name)


class CompressedDumpTests(_TempFolderCase):
    def dump(self, destination, content=GOOD_DUMP, seen=None):
        def fake_run(mysqldump, defaults_file, creds, database, partial, flags, charset="utf8", on_size=None):
            Path(partial).write_bytes(content)
            return SimpleNamespace(returncode=0, stderr="")

        defaults = self.folder / "defaults.cnf"
        with mock.patch.object(backup, "_run_mysqldump_cmd", fake_run), \
                mock.patch.object(backup, "_write_mysql_defaults_file", return_value=defaults):
            return backup._dump_mysql("mysqldump", CREDS, "db", destination, "8.0.1", None,
                                      seen.append if seen is not None else None)

    def test_gz_destination_is_valid_and_parts_are_removed(self):
        destination = self.folder / "db_2026-11-17_1200.sql.gz"
        result = self.dump(destination)
        self.assertTrue(result.success, result.message)
        with gzip.open(str(destination), "rb") as file:
            self.assertEqual(file.read(), GOOD_DUMP)
        self.assertEqual([p.name for p in self.folder.iterdir()], [destination.name])  # sem .part sobrando

    def test_progress_is_monotonic_and_ends_at_one(self):
        seen = []
        self.dump(self.folder / "db_2026-11-17_1200.sql.gz", seen=seen)
        self.assertTrue(seen)
        self.assertEqual(seen, sorted(seen))
        self.assertAlmostEqual(seen[-1], 1.0)

    def test_plain_destination_still_writes_sql(self):
        destination = self.folder / "db_2026-11-17_1200.sql"
        result = self.dump(destination)
        self.assertTrue(result.success, result.message)
        self.assertEqual(destination.read_bytes(), GOOD_DUMP)

    def test_incomplete_dump_keeps_previous_backup(self):
        destination = self.folder / "db_2026-11-17_1200.sql.gz"
        write_gz(destination, b"anterior\n-- Dump completed\n")
        before = destination.read_bytes()
        result = self.dump(destination, content=b"CREATE TABLE t (a int);\n")  # sem o marcador final
        self.assertFalse(result.success)
        self.assertEqual(destination.read_bytes(), before)
        self.assertEqual([p.name for p in self.folder.iterdir()], [destination.name])

    def test_corrupt_compressed_file_is_rejected(self):
        destination = self.folder / "db_2026-11-17_1200.sql.gz"
        write_gz(destination, b"anterior\n-- Dump completed\n")
        before = destination.read_bytes()

        def truncated(source, target, on_fraction=None):
            write_gz(target, GOOD_DUMP)
            data = target.read_bytes()
            target.write_bytes(data[:-8])  # sem o CRC e o tamanho finais

        with mock.patch.object(backup, "_compress_file", truncated):
            result = self.dump(destination)
        self.assertFalse(result.success)
        self.assertEqual(destination.read_bytes(), before)
        self.assertEqual([p.name for p in self.folder.iterdir()], [destination.name])


class DumpHelperTests(_TempFolderCase):
    def test_dump_is_complete_for_gz(self):
        good, no_marker = self.folder / "a.sql.gz", self.folder / "b.sql.gz"
        write_gz(good, GOOD_DUMP)
        write_gz(no_marker, b"CREATE TABLE t (a int);\n")
        self.assertTrue(backup.dump_is_complete(good))
        self.assertFalse(backup.dump_is_complete(no_marker))

    def test_truncated_or_garbage_gz_is_not_complete(self):
        truncated, garbage = self.folder / "a.sql.gz", self.folder / "b.sql.gz"
        write_gz(truncated, GOOD_DUMP * 2000)
        truncated.write_bytes(truncated.read_bytes()[:-20])
        garbage.write_bytes(b"isto nao e gzip")
        self.assertFalse(backup.dump_is_complete(truncated))
        self.assertFalse(backup.dump_is_complete(garbage))

    def test_check_sql_dump_accepts_gz_and_refuses_own_database(self):
        good, own = self.folder / "a.sql.gz", self.folder / "b.sql.gz"
        write_gz(good, GOOD_DUMP)
        write_gz(own, b"USE `outro`;\n-- Dump completed\n")
        restore.check_sql_dump(good)
        with self.assertRaises(restore.RestoreError):
            restore.check_sql_dump(own)

    def test_compress_file_roundtrip_and_progress(self):
        source, target = self.folder / "a.sql", self.folder / "a.sql.gz"
        source.write_bytes(GOOD_DUMP * 50000)  # mais de um bloco de 1 MiB
        seen = []
        backup._compress_file(source, target, seen.append)
        with gzip.open(str(target), "rb") as file:
            self.assertEqual(file.read(), source.read_bytes())
        self.assertEqual(seen, sorted(seen))
        self.assertAlmostEqual(seen[-1], 1.0)
        self.assertLess(target.stat().st_size, source.stat().st_size)


class ListBackupsTests(_TempFolderCase):
    def touch(self, name):
        (self.folder / name).write_bytes(b"x")

    def test_mixed_sql_and_gz_are_one_series_and_parts_are_ignored(self):
        for name in ("db_2026-01-01_1200.sql", "db_2026-01-02_1200.sql.gz",
                     "db_2026-01-03_1200.sql.part", "db_2026-01-03_1200.sql.gz.part",
                     "db_2026-01-04_120000.sql.gz", "outro.txt"):
            self.touch(name)
        found = backup.list_backups(self.folder, ".sql")
        self.assertEqual(list(found), ["db"])
        self.assertEqual([path.name for _moment, path in found["db"]],
                         ["db_2026-01-01_1200.sql", "db_2026-01-02_1200.sql.gz", "db_2026-01-04_120000.sql.gz"])

    def test_gz_is_only_accepted_for_sql(self):
        self.touch("db_2026-01-01_1200.bak.gz")
        self.touch("db_2026-01-01_1200.bak")
        found = backup.list_backups(self.folder, ".bak")
        self.assertEqual([path.name for _moment, path in found["db"]], ["db_2026-01-01_1200.bak"])

    def test_retention_treats_both_formats_as_one_series_and_keeps_the_newest(self):
        for name in ("db_2026-01-01_1200.sql", "db_2026-01-02_1200.sql.gz", "db_2026-01-03_1200.sql.gz"):
            self.touch(name)
        removed = backup.apply_retention(self.folder, "db", ".sql", 5, now=datetime(2026, 6, 1))
        self.assertEqual(removed, 2)
        self.assertEqual([p.name for p in self.folder.iterdir()], ["db_2026-01-03_1200.sql.gz"])

    def test_retention_never_removes_the_only_old_backup(self):
        self.touch("db_2026-01-01_1200.sql.gz")
        self.assertEqual(backup.apply_retention(self.folder, "db", ".sql", 5, now=datetime(2026, 6, 1)), 0)
        self.assertTrue((self.folder / "db_2026-01-01_1200.sql.gz").exists())


class ImportGzTests(_TempFolderCase):
    def test_import_streams_decompressed_data_and_reports_progress(self):
        received = self.folder / "received.bin"
        client = self.folder / "client.py"
        client.write_text(textwrap.dedent("""
            import sys
            data = sys.stdin.buffer.read()
            open(sys.argv[1], "wb").write(data)
        """), encoding="utf-8")
        original = (GOOD_DUMP * 120000)  # ~10 MB: vários blocos de leitura
        dump = self.folder / "dump.sql.gz"
        write_gz(dump, original)

        def fake_popen(command, **kwargs):
            return REAL_POPEN([sys.executable, str(client), str(received)], **kwargs)

        seen = []
        with mock.patch.object(subprocess, "Popen", fake_popen), \
                mock.patch.object(restore, "_write_mysql_defaults_file", return_value=self.folder / "d.cnf"):
            restore._import_dump("mysql", CREDS, "alvo", str(dump), seen.append)
        self.assertEqual(received.read_bytes(), original)
        self.assertTrue(seen)
        self.assertTrue(all(0.0 <= fraction <= 1.0 for fraction in seen))
        self.assertGreater(seen[-1], 0.9)


class _Cursor:
    def __init__(self, fail_message=None):
        self.statements = []
        self.fail_message = fail_message

    def execute(self, statement):
        self.statements.append(statement)
        if self.fail_message and "COMPRESSION" in statement:
            raise Exception(self.fail_message)

    def nextset(self):
        return False


class SqlServerCompressionTests(unittest.TestCase):
    DESTINATION = r"C:\pasta_que_nao_existe_xyz\db.bak"  # pasta inacessível: grava direto, sem arquivos

    def setUp(self):
        backup._compression_fallback_logged = False

    def test_compression_is_added_only_when_requested(self):
        on, off = _Cursor(), _Cursor()
        backup.backup_and_verify(on, "db", self.DESTINATION, compress=True)
        backup.backup_and_verify(off, "db", self.DESTINATION, compress=False)
        self.assertIn(", COMPRESSION", on.statements[0])
        self.assertNotIn("COMPRESSION", off.statements[0])
        self.assertIn("VERIFYONLY", on.statements[1])

    def test_unsupported_edition_falls_back_without_compression(self):
        cursor = _Cursor("[42000] (1844) BACKUP DATABASE WITH COMPRESSION is not supported on Express Edition")
        with mock.patch.object(backup.main_log, "info") as log:
            backup.backup_and_verify(cursor, "db", self.DESTINATION, compress=True)
            backup.backup_and_verify(_Cursor(cursor.fail_message), "db", self.DESTINATION, compress=True)
        self.assertEqual(len(cursor.statements), 3)  # tentativa, repetição sem compressão, VERIFYONLY
        self.assertIn("COMPRESSION", cursor.statements[0])
        self.assertNotIn("COMPRESSION", cursor.statements[1])
        self.assertIn("VERIFYONLY", cursor.statements[2])
        fallback_logs = [call for call in log.call_args_list if "COMPRESSION" in str(call)]
        self.assertEqual(len(fallback_logs), 1)  # avisa uma vez só

    def test_other_errors_are_not_swallowed(self):
        cursor = _Cursor("(3201) Cannot open backup device")
        with self.assertRaises(Exception):
            backup.backup_and_verify(cursor, "db", self.DESTINATION, compress=True)
        self.assertEqual(len(cursor.statements), 1)


class SettingsTests(_TempFolderCase):
    def patched(self):
        return mock.patch.object(settings_module, "SETTINGS_FILE", self.folder / "settings.ini")

    def test_default_is_off_and_roundtrip_works(self):
        with self.patched():
            self.assertFalse(settings_module.load_settings().compress_backups)
            current = settings_module.load_settings()
            current.compress_backups = True
            settings_module.save_settings(current)
            self.assertTrue(settings_module.load_settings().compress_backups)
            current.compress_backups = False
            settings_module.save_settings(current)
            self.assertFalse(settings_module.load_settings().compress_backups)


if __name__ == "__main__":
    unittest.main()
