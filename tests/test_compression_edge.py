"""Casos de borda da compressão dos backups (sem banco de dados real).

Rodar a partir da pasta do projeto:
    python -W ignore -m unittest tests.test_compression_edge -v
"""

import gzip
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backup_app import backup, restore
from backup_app.settings import AppSettings

CREDS = SimpleNamespace(host="localhost", port=3306, user="u", password="p", configured=True)
GOOD_DUMP = b"CREATE TABLE t (a int);\nINSERT INTO t VALUES (1);\n-- Dump completed on 2026-11-17\n"


def write_gz(path: Path, data: bytes) -> None:
    with gzip.open(str(path), "wb") as file:
        file.write(data)


def read_gz(path) -> bytes:
    with gzip.open(str(path), "rb") as file:
        return file.read()


class _TempCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.mysql_dir = self.root / backup.MYSQL_FOLDER
        self.mysql_dir.mkdir()

    def settings(self, compress=True, retention=5):
        return AppSettings(backup_dir=str(self.root), compress_backups=compress, retention_days=retention)

    def names(self, folder=None):
        return sorted(p.name for p in (folder or self.mysql_dir).iterdir())


def fake_mysqldump(content=GOOD_DUMP):
    def fake_run(mysqldump, defaults_file, creds, database, partial, flags, charset="utf8", on_size=None):
        Path(partial).write_bytes(content)
        return SimpleNamespace(returncode=0, stderr="")
    return fake_run


def real_dump_mysql(test, content=GOOD_DUMP):
    """Patches que deixam _dump_mysql real rodar sem mysqldump."""
    defaults = test.root / "defaults.cnf"
    return (mock.patch.object(backup, "_run_mysqldump_cmd", fake_mysqldump(content)),
            mock.patch.object(backup, "_write_mysql_defaults_file", return_value=defaults))


# ---------------------------------------------------------------------------
# Restauração ponta a ponta
# ---------------------------------------------------------------------------
class RestoreGzEndToEndTests(_TempCase):
    def setUp(self):
        super().setUp()
        self.source = self.root / "origem_2026-01-01_1200.sql.gz"
        write_gz(self.source, GOOD_DUMP)
        self.statements = []
        self.imports = []

    def run_restore(self, target="db", replace=False, compress=True, import_side_effect=None,
                    databases=("db",), dump_content=GOOD_DUMP):
        request = restore.RestoreRequest("MySQL", str(self.source), target, replace)

        def fake_import(client, creds, tgt, path, on_fraction=None):
            with backup.dump_reader(path) as (reader, _pos):
                self.imports.append((tgt, path, reader.read()))
            if import_side_effect:
                import_side_effect(len(self.imports))

        p1, p2 = real_dump_mysql(self, dump_content)
        with mock.patch.object(restore, "find_mysql_client", return_value="mysql"), \
                mock.patch.object(restore, "find_mysqldump", return_value="mysqldump"), \
                mock.patch.object(restore, "get_mysql_databases_and_version",
                                  return_value=(list(databases), "8.0.1")), \
                mock.patch.object(restore, "mysql_database_sizes", return_value={}), \
                mock.patch.object(restore, "_mysql_statement",
                                  side_effect=lambda creds, stmt: self.statements.append(stmt)), \
                mock.patch.object(restore, "_import_dump", fake_import), p1, p2:
            return restore._restore_mysql(request, self.settings(compress), CREDS)

    def test_new_database_from_gz_imports_decompressed_content(self):
        message = self.run_restore(target="novo", replace=False)
        self.assertIn("novo", message)
        self.assertEqual(self.statements, ["CREATE DATABASE `novo`"])
        self.assertEqual(self.imports, [("novo", str(self.source), GOOD_DUMP)])
        self.assertEqual(self.names(), [])  # sem cópia de segurança

    def test_replace_makes_compressed_safety_copy_before_dropping(self):
        message = self.run_restore(target="db", replace=True, compress=True)
        self.assertEqual(self.statements, ["DROP DATABASE `db`", "CREATE DATABASE `db`"])
        copies = self.names()
        self.assertEqual(len(copies), 1)
        self.assertTrue(copies[0].startswith("db" + restore.SAFETY_SUFFIX + "_"))
        self.assertTrue(copies[0].endswith(".sql.gz"))
        self.assertEqual(read_gz(self.mysql_dir / copies[0]), GOOD_DUMP)
        self.assertIn(copies[0], message)
        # a cópia de segurança aparece na listagem como backup do banco "db_antes_da_restauracao"
        listed = backup.list_backups(self.mysql_dir, ".sql")
        self.assertEqual(list(listed), ["db" + restore.SAFETY_SUFFIX])

    def test_replace_without_compression_keeps_plain_safety_copy(self):
        self.run_restore(target="db", replace=True, compress=False)
        copies = self.names()
        self.assertEqual(len(copies), 1)
        self.assertTrue(copies[0].endswith(".sql"))
        self.assertFalse(copies[0].endswith(".gz"))

    def test_failed_import_recovers_from_gz_safety_copy(self):
        def fail_first_import(count):
            if count == 1:
                raise restore.RestoreError("erro de SQL")

        with self.assertRaises(restore.RestoreError) as ctx:
            self.run_restore(target="db", replace=True, import_side_effect=fail_first_import)
        self.assertIn("recuperado", str(ctx.exception))
        self.assertIn(".sql.gz", str(ctx.exception))
        self.assertEqual(len(self.imports), 2)
        safety_path = self.imports[1][1]
        self.assertTrue(safety_path.endswith(".sql.gz"))
        self.assertEqual(self.imports[1][2], GOOD_DUMP)  # a recuperação lê o conteúdo descomprimido
        self.assertEqual(self.statements, ["DROP DATABASE `db`", "CREATE DATABASE `db`",
                                           "DROP DATABASE IF EXISTS `db`", "CREATE DATABASE `db`"])
        self.assertTrue(Path(safety_path).exists())  # a cópia nunca é apagada

    def test_recover_mysql_reads_gz_copy_and_reports_failure_when_import_fails(self):
        copy = self.mysql_dir / "db_antes_da_restauracao_2026-01-01_120000.sql.gz"
        write_gz(copy, GOOD_DUMP)
        seen = []
        with mock.patch.object(restore, "_mysql_statement",
                               side_effect=lambda creds, stmt: seen.append(stmt)), \
                mock.patch.object(restore, "_import_dump") as imp:
            self.assertTrue(restore._recover_mysql("mysql", CREDS, "db", "`db`", str(copy)))
            imp.assert_called_once_with("mysql", CREDS, "db", str(copy))
            imp.side_effect = restore.RestoreError("falhou")
            self.assertFalse(restore._recover_mysql("mysql", CREDS, "db", "`db`", str(copy)))
        self.assertEqual(seen[:2], ["DROP DATABASE IF EXISTS `db`", "CREATE DATABASE `db`"])

    def test_safety_copy_failure_aborts_before_touching_server(self):
        with self.assertRaises(restore.RestoreError) as ctx:
            self.run_restore(target="db", replace=True, dump_content=b"CREATE TABLE t (a int);\n")
        self.assertIn("cancelada", str(ctx.exception))
        self.assertEqual(self.statements, [])  # nenhum DROP
        self.assertEqual(self.imports, [])
        self.assertEqual(self.names(), [])  # sem .part sobrando

    def test_restore_backup_entry_point_with_gz_uses_lock_and_releases_it(self):
        lock = mock.MagicMock()
        lock.acquire.return_value = True
        request = restore.RestoreRequest("MySQL", str(self.source), "novo", False)
        with mock.patch.object(restore, "InterProcessLock", return_value=lock), \
                mock.patch.object(restore, "load_settings", return_value=self.settings()), \
                mock.patch.object(restore, "load_key", return_value=b"k"), \
                mock.patch.object(restore, "SecretBox"), \
                mock.patch.object(restore, "load_credentials",
                                  return_value=SimpleNamespace(mysql=CREDS, sqlserver=None)), \
                mock.patch.object(restore, "_restore_mysql", return_value="ok") as inner:
            self.assertEqual(restore.restore_backup(request), "ok")
        inner.assert_called_once()
        lock.release.assert_called_once()
        self.assertFalse(restore.is_restore_running())

    def test_restore_backup_with_lock_held_does_not_touch_anything(self):
        lock = mock.MagicMock()
        lock.acquire.return_value = False
        request = restore.RestoreRequest("MySQL", str(self.source), "novo", False)
        with mock.patch.object(restore, "InterProcessLock", return_value=lock), \
                mock.patch.object(restore, "_restore_mysql") as inner:
            with self.assertRaises(backup.BackupAlreadyRunning):
                restore.restore_backup(request)
        inner.assert_not_called()
        self.assertFalse(restore.is_restore_running())


# ---------------------------------------------------------------------------
# Arquivos .gz inválidos
# ---------------------------------------------------------------------------
class CorruptAndEmptyGzTests(_TempCase):
    def make_corrupt_middle(self) -> Path:
        path = self.root / "db_2026-01-01_1200.sql.gz"
        # dados pouco compressíveis: o miolo do arquivo é ocupado por blocos deflate reais
        payload = b"".join(b"INSERT INTO t VALUES (%d,'%x');\n" % (i, i * 2654435761) for i in range(60000))
        write_gz(path, payload + b"-- Dump completed on 2026-11-17\n")
        data = bytearray(path.read_bytes())
        middle = len(data) // 2
        for offset in range(middle, middle + 64):
            data[offset] ^= 0xFF
        path.write_bytes(bytes(data))
        self.assertEqual(bytes(data[:2]), b"\x1f\x8b")  # cabeçalho continua válido
        return path

    def test_valid_header_but_corrupt_middle_is_not_complete(self):
        self.assertFalse(backup.dump_is_complete(self.make_corrupt_middle()))

    def test_check_sql_dump_raises_restore_error_for_corrupt_middle(self):
        with self.assertRaises(restore.RestoreError):
            restore.check_sql_dump(self.make_corrupt_middle())

    def test_restore_of_corrupt_gz_never_reaches_the_server(self):
        path = self.make_corrupt_middle()
        request = restore.RestoreRequest("MySQL", str(path), "db", True)
        with mock.patch.object(restore, "_mysql_statement") as statement, \
                mock.patch.object(restore, "_import_dump") as imp, \
                mock.patch.object(restore, "find_mysql_client", return_value="mysql"), \
                mock.patch.object(restore, "get_mysql_databases_and_version", return_value=(["db"], "8")):
            with self.assertRaises(restore.RestoreError):
                restore._restore_mysql(request, self.settings_for(), CREDS)
        statement.assert_not_called()
        imp.assert_not_called()

    def settings_for(self):
        return AppSettings(backup_dir=str(self.root), compress_backups=True)

    def test_empty_compressed_dump_is_refused(self):
        path = self.root / "vazio_2026-01-01_1200.sql.gz"
        write_gz(path, b"")
        self.assertFalse(backup.dump_is_complete(path))
        with self.assertRaises(restore.RestoreError):
            restore.check_sql_dump(path)

    def test_zero_byte_gz_file_is_refused(self):
        path = self.root / "zero_2026-01-01_1200.sql.gz"
        path.write_bytes(b"")
        self.assertFalse(backup.dump_is_complete(path))
        with self.assertRaises(restore.RestoreError):
            restore.check_sql_dump(path)

    def test_empty_dump_from_mysqldump_fails_and_keeps_previous_gz(self):
        destination = self.mysql_dir / "db_2026-01-01_1200.sql.gz"
        write_gz(destination, GOOD_DUMP)
        before = destination.read_bytes()
        p1, p2 = real_dump_mysql(self, b"")
        with p1, p2:
            result = backup._dump_mysql("mysqldump", CREDS, "db", destination, "8.0.1")
        self.assertFalse(result.success)
        self.assertIn("vazio", result.message)
        self.assertEqual(destination.read_bytes(), before)
        self.assertEqual(self.names(), [destination.name])

    def test_dump_with_only_the_end_marker_compresses_and_verifies(self):
        destination = self.mysql_dir / "db_2026-01-01_1200.sql.gz"
        marker_only = b"-- Dump completed on 2026-11-17\n"
        p1, p2 = real_dump_mysql(self, marker_only)
        with p1, p2:
            result = backup._dump_mysql("mysqldump", CREDS, "db", destination, "8.0.1")
        self.assertTrue(result.success, result.message)
        self.assertEqual(read_gz(destination), marker_only)


# ---------------------------------------------------------------------------
# Listagem, carimbos e nomes especiais
# ---------------------------------------------------------------------------
class ListingEdgeTests(_TempCase):
    def touch(self, name, folder=None):
        ((folder or self.mysql_dir) / name).write_bytes(b"x")

    def test_available_backups_mixed_order_and_engine(self):
        sql_dir = self.root / backup.SQL_FOLDER
        sql_dir.mkdir()
        self.touch("a_2026-01-01_1200.sql")
        self.touch("a_2026-01-03_1200.sql.gz")
        self.touch("b_2026-01-02_0930.sql.gz")
        self.touch("a_2026-01-04_1200.sql.gz.part")  # temporário: ignorado
        self.touch("c_2026-01-02_1200.bak", sql_dir)
        self.touch("c_2026-01-05_1200.bak.gz", sql_dir)  # .gz não vale para SQL Server
        found = restore.available_backups(self.settings_obj())
        self.assertEqual([(f.engine, f.database, f.path.name) for f in found], [
            ("MySQL", "a", "a_2026-01-03_1200.sql.gz"),
            ("SQL Server", "c", "c_2026-01-02_1200.bak"),
            ("MySQL", "b", "b_2026-01-02_0930.sql.gz"),
            ("MySQL", "a", "a_2026-01-01_1200.sql"),
        ])
        self.assertTrue(all(f.size == 1 for f in found))

    def settings_obj(self):
        return AppSettings(backup_dir=str(self.root))

    def test_stamps_with_and_without_seconds_coexist_in_order(self):
        for name in ("db_2026-01-01_1200.sql.gz",       # 12:00:00
                     "db_2026-01-01_120030.sql",        # 12:00:30
                     "db_2026-01-01_115959.sql.gz",     # 11:59:59
                     "db_2026-01-01_1201.sql"):         # 12:01:00
            self.touch(name)
        found = backup.list_backups(self.mysql_dir, ".sql")["db"]
        self.assertEqual([p.name for _m, p in found], [
            "db_2026-01-01_115959.sql.gz", "db_2026-01-01_1200.sql.gz",
            "db_2026-01-01_120030.sql", "db_2026-01-01_1201.sql"])
        self.assertEqual(found[2][0], datetime(2026, 1, 1, 12, 0, 30))

    def test_invalid_stamp_is_ignored_not_crashing(self):
        self.touch("db_2026-13-45_2599.sql.gz")
        self.touch("db_2026-01-01_1200.sql.gz")
        found = backup.list_backups(self.mysql_dir, ".sql")
        self.assertEqual([p.name for _m, p in found["db"]], ["db_2026-01-01_1200.sql.gz"])

    def test_retention_with_mixed_stamps_keeps_newest_and_recent(self):
        for name in ("db_2026-01-01_1200.sql.gz", "db_2026-01-02_120000.sql",
                     "db_2026-05-30_2359.sql.gz", "db_2026-05-31_000001.sql"):
            self.touch(name)
        removed = backup.apply_retention(self.mysql_dir, "db", ".sql", 5, now=datetime(2026, 6, 1))
        self.assertEqual(removed, 2)
        self.assertEqual(self.names(), ["db_2026-05-30_2359.sql.gz", "db_2026-05-31_000001.sql"])

    def test_retention_across_midnight_boundary(self):
        # limite = 2026-05-27 00:00; um backup às 23:59 do dia anterior expira, às 00:00 não
        for name in ("db_2026-05-26_2359.sql.gz", "db_2026-05-27_0000.sql.gz", "db_2026-05-31_0001.sql.gz"):
            self.touch(name)
        removed = backup.apply_retention(self.mysql_dir, "db", ".sql", 5, now=datetime(2026, 6, 1))
        self.assertEqual(removed, 1)
        self.assertEqual(self.names(), ["db_2026-05-27_0000.sql.gz", "db_2026-05-31_0001.sql.gz"])

    def test_special_characters_in_database_name_for_gz(self):
        database = 'a/b:c*d?e"f<g>h|i\\j'
        destination = self.mysql_dir / backup.backup_file_name(database, "2026-01-01_1200", ".sql.gz")
        self.assertEqual(destination.name, "a_b_c_d_e_f_g_h_i_j_2026-01-01_1200.sql.gz")
        p1, p2 = real_dump_mysql(self)
        with p1, p2:
            result = backup._dump_mysql("mysqldump", CREDS, database, destination, "8.0.1")
        self.assertTrue(result.success, result.message)
        self.assertEqual(self.names(), [destination.name])
        self.assertEqual(read_gz(destination), GOOD_DUMP)
        found = backup.list_backups(self.mysql_dir, ".sql")
        self.assertEqual(list(found), ["a_b_c_d_e_f_g_h_i_j"])

    def test_retention_finds_gz_files_of_database_with_special_characters(self):
        database = "cli/ente:1"
        self.touch(backup.backup_file_name(database, "2026-01-01_1200", ".sql.gz"))
        self.touch(backup.backup_file_name(database, "2026-05-31_1200", ".sql.gz"))
        removed = backup.apply_retention(self.mysql_dir, database, ".sql", 5, now=datetime(2026, 6, 1))
        self.assertEqual(removed, 1)
        self.assertEqual(self.names(), ["cli_ente_1_2026-05-31_1200.sql.gz"])

    def test_database_name_with_spaces_dots_and_accents_in_gz(self):
        for database in ("meu banco", "v1.2", "açaí", "nome_com_2026-01-01_1200"):
            name = backup.backup_file_name(database, "2026-02-02_1010", ".sql.gz")
            (self.mysql_dir / name).write_bytes(b"x")
        found = backup.list_backups(self.mysql_dir, ".sql")
        self.assertEqual(sorted(found), sorted(["meu banco", "v1.2", "açaí", "nome_com_2026-01-01_1200"]))


# ---------------------------------------------------------------------------
# backup_mysql: extensão conforme a configuração, e retenção depois
# ---------------------------------------------------------------------------
class BackupMysqlExtensionTests(_TempCase):
    def run_backup(self, compress, databases=("alpha", "mysql", "we/ird:db"), retention=5,
                   dump_success=True, stamp="2026-06-01_1200"):
        calls = []

        def fake_dump(mysqldump, creds, database, destination, version="", estimate=None, on_fraction=None):
            calls.append((database, Path(destination)))
            if dump_success:
                Path(destination).write_bytes(b"novo")
            return backup.BackupResult("MySQL", database, dump_success, "msg", str(destination))

        with mock.patch.object(backup, "find_mysqldump", return_value="mysqldump"), \
                mock.patch.object(backup, "get_mysql_databases_and_version",
                                  return_value=(list(databases), "8.0.1")), \
                mock.patch.object(backup, "_dump_mysql", fake_dump):
            results = backup.backup_mysql(self.settings(compress, retention), CREDS, stamp)
        return results, calls

    def test_compress_on_uses_sql_gz_and_skips_system_databases(self):
        results, calls = self.run_backup(compress=True)
        self.assertEqual([c[0] for c in calls], ["alpha", "we/ird:db"])
        self.assertEqual([c[1].name for c in calls],
                         ["alpha_2026-06-01_1200.sql.gz", "we_ird_db_2026-06-01_1200.sql.gz"])
        self.assertTrue(all(c[1].parent == self.mysql_dir for c in calls))
        self.assertTrue(all(r.success for r in results))

    def test_compress_off_uses_plain_sql(self):
        _results, calls = self.run_backup(compress=False)
        self.assertEqual([c[1].name for c in calls],
                         ["alpha_2026-06-01_1200.sql", "we_ird_db_2026-06-01_1200.sql"])

    def test_retention_runs_after_success_over_both_formats(self):
        old_plain = self.mysql_dir / "alpha_2000-01-01_1200.sql"
        old_gz = self.mysql_dir / "alpha_2000-01-02_1200.sql.gz"
        other_db = self.mysql_dir / "beta_2000-01-01_1200.sql.gz"
        for p in (old_plain, old_gz, other_db):
            p.write_bytes(b"x")
        now = datetime.now()
        stamp = now.strftime(backup.STAMP_FORMAT)
        self.run_backup(compress=True, databases=("alpha",), retention=5, stamp=stamp)
        self.assertEqual(self.names(), sorted(["alpha_%s.sql.gz" % stamp, other_db.name]))

    def test_failed_dump_does_not_apply_retention(self):
        old = self.mysql_dir / "alpha_2000-01-01_1200.sql.gz"
        old.write_bytes(b"x")
        results, _calls = self.run_backup(compress=True, databases=("alpha",), dump_success=False)
        self.assertFalse(results[0].success)
        self.assertTrue(old.exists())

    def test_retention_never_deletes_the_new_backup_even_with_old_stamp(self):
        # carimbo antigo (relógio atrasado): o mais recente da série continua protegido
        self.run_backup(compress=True, databases=("alpha",), retention=1, stamp="2000-01-01_1200")
        self.assertEqual(self.names(), ["alpha_2000-01-01_1200.sql.gz"])

    def test_switching_compression_off_keeps_older_gz_in_same_series(self):
        old = self.mysql_dir / "alpha_2026-05-31_1200.sql.gz"
        old.write_bytes(b"x")
        self.run_backup(compress=False, databases=("alpha",), stamp="2026-06-01_1200", retention=36500)
        self.assertEqual(self.names(), ["alpha_2026-05-31_1200.sql.gz", "alpha_2026-06-01_1200.sql"])


# ---------------------------------------------------------------------------
# Atomicidade
# ---------------------------------------------------------------------------
class AtomicityTests(_TempCase):
    def test_os_replace_failure_leaves_previous_backup_and_no_part_files(self):
        destination = self.mysql_dir / "db_2026-01-01_1200.sql.gz"
        write_gz(destination, b"anterior\n-- Dump completed\n")
        before = destination.read_bytes()
        p1, p2 = real_dump_mysql(self)
        with p1, p2, mock.patch.object(backup.os, "replace", side_effect=PermissionError("em uso")):
            result = backup._dump_mysql("mysqldump", CREDS, "db", destination, "8.0.1")
        self.assertFalse(result.success)
        self.assertIn("em uso", result.message)
        self.assertEqual(destination.read_bytes(), before)
        self.assertEqual(self.names(), [destination.name])

    def test_os_replace_failure_for_plain_sql_leaves_previous_and_no_part(self):
        destination = self.mysql_dir / "db_2026-01-01_1200.sql"
        destination.write_bytes(b"anterior\n-- Dump completed\n")
        p1, p2 = real_dump_mysql(self)
        with p1, p2, mock.patch.object(backup.os, "replace", side_effect=PermissionError("em uso")):
            result = backup._dump_mysql("mysqldump", CREDS, "db", destination, "8.0.1")
        self.assertFalse(result.success)
        self.assertEqual(destination.read_bytes(), b"anterior\n-- Dump completed\n")
        self.assertEqual(self.names(), [destination.name])

    def test_os_replace_failure_with_no_previous_backup_leaves_folder_empty(self):
        destination = self.mysql_dir / "db_2026-01-01_1200.sql.gz"
        p1, p2 = real_dump_mysql(self)
        with p1, p2, mock.patch.object(backup.os, "replace", side_effect=OSError("disco cheio")):
            result = backup._dump_mysql("mysqldump", CREDS, "db", destination, "8.0.1")
        self.assertFalse(result.success)
        self.assertEqual(self.names(), [])

    def test_compress_failure_midway_leaves_no_part_and_keeps_previous(self):
        destination = self.mysql_dir / "db_2026-01-01_1200.sql.gz"
        write_gz(destination, b"anterior\n-- Dump completed\n")
        before = destination.read_bytes()

        def broken_compress(source, target, on_fraction=None):
            Path(target).write_bytes(b"\x1f\x8b parcial")
            raise OSError("sem espaço em disco")

        p1, p2 = real_dump_mysql(self)
        with p1, p2, mock.patch.object(backup, "_compress_file", broken_compress):
            result = backup._dump_mysql("mysqldump", CREDS, "db", destination, "8.0.1")
        self.assertFalse(result.success)
        self.assertEqual(destination.read_bytes(), before)
        self.assertEqual(self.names(), [destination.name])

    def test_unreadable_temp_dump_cleanup_failure_after_replace_still_succeeds(self):
        destination = self.mysql_dir / "db_2026-01-01_1200.sql.gz"
        p1, p2 = real_dump_mysql(self)
        real_unlink = Path.unlink

        def flaky_unlink(self_path, *args, **kwargs):
            if self_path.name.endswith(".sql.part"):
                raise PermissionError("travado")
            return real_unlink(self_path, *args, **kwargs)

        with p1, p2, mock.patch.object(Path, "unlink", flaky_unlink):
            result = backup._dump_mysql("mysqldump", CREDS, "db", destination, "8.0.1")
        self.assertTrue(result.success, result.message)
        self.assertEqual(read_gz(destination), GOOD_DUMP)


if __name__ == "__main__":
    unittest.main()
