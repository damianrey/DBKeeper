"""Testes de nomes de arquivo e retencao de backup_app.backup (so diretorios temporarios).

Complementa tests/test_fixes.py (que ja cobre substituicao de caracteres invalidos e um caso de retencao).

Rodar a partir da pasta do projeto:
    python -m unittest tests.test_backup_retention -v
"""

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from backup_app import backup
from backup_app.settings import AppSettings

NOW = datetime(2026, 11, 17, 12, 0)


def stamp(moment):
    return moment.strftime(backup.STAMP_FORMAT)


class TempFolderCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def make(self, database, moment, ext=".sql", folder=None):
        path = (folder or self.dir) / backup.backup_file_name(database, stamp(moment), ext)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
        return path


class FileNameTests(unittest.TestCase):
    def test_every_invalid_char_is_replaced(self):
        for char in '\\/:*?"<>|\x00\x1f':
            with self.subTest(char=repr(char)):
                self.assertNotIn(char, backup.safe_file_part(f"a{char}b"))

    def test_accents_spaces_and_dots_are_kept(self):
        self.assertEqual(backup.safe_file_part("Vendas 2026.v2 ção"), "Vendas 2026.v2 ção")

    def test_sqlserver_style_names(self):
        self.assertEqual(backup.backup_file_name("[Meu/Banco]", "2026-01-01_1200", ".bak"),
                         "[Meu_Banco]_2026-01-01_1200.bak")

    def test_name_roundtrips_through_list_backups(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / backup.backup_file_name("a b", "2026-01-01_0930", ".sql")).write_text("x")
            listed = backup.list_backups(folder, ".sql")
            self.assertEqual(list(listed), ["a b"])
            self.assertEqual(listed["a b"][0][0], datetime(2026, 1, 1, 9, 30))


class ListBackupsTests(TempFolderCase):
    def test_missing_folder_returns_empty(self):
        self.assertEqual(backup.list_backups(self.dir / "nao_existe", ".sql"), {})

    def test_sorted_oldest_to_newest_per_database(self):
        self.make("a", NOW)
        self.make("a", NOW - timedelta(days=3))
        self.make("b", NOW - timedelta(days=1))
        listed = backup.list_backups(self.dir, ".sql")
        self.assertEqual([m for m, _ in listed["a"]], [NOW - timedelta(days=3), NOW])
        self.assertEqual(set(listed), {"a", "b"})

    def test_ignores_foreign_and_malformed_files(self):
        self.make("a", NOW)
        for name in ("a.sql", "a_2026-13-45_9999.sql", "a_2026-01-01_1200.bak", "notas.txt",
                     "a_2026-01-01_1200.sql.partial", "_2026-01-01_1200.sql"):
            (self.dir / name).write_text("x")
        listed = backup.list_backups(self.dir, ".sql")
        self.assertEqual(list(listed), ["a"])
        self.assertEqual(len(listed["a"]), 1)

    def test_subfolders_are_not_traversed(self):
        self.make("a", NOW, folder=self.dir / "sub")
        self.assertEqual(backup.list_backups(self.dir, ".sql"), {})

    def test_extension_is_case_insensitive(self):
        (self.dir / "a_2026-01-01_1200.SQL").write_text("x")
        self.assertIn("a", backup.list_backups(self.dir, ".sql") or backup.list_backups(self.dir, ".SQL"))

    def test_database_name_ending_like_a_stamp(self):
        self.make("x_2020-01-01_0000", NOW)
        listed = backup.list_backups(self.dir, ".sql")
        self.assertEqual(list(listed), ["x_2020-01-01_0000"])


class ExpiredBackupsTests(unittest.TestCase):
    def items(self, *days_ago):
        return [(NOW - timedelta(days=d), Path(f"f{d}.sql")) for d in sorted(days_ago, reverse=True)]

    def test_keep_zero_or_negative_keeps_everything(self):
        for keep in (0, -1):
            self.assertEqual(backup.expired_backups(self.items(100, 50), keep, NOW), [])

    def test_newest_never_listed_even_when_ancient(self):
        self.assertEqual(backup.expired_backups(self.items(400), 7, NOW), [])
        self.assertEqual(backup.expired_backups(self.items(400, 300), 7, NOW), [Path("f400.sql")])

    def test_boundary_exactly_at_limit_is_kept(self):
        items = [(NOW - timedelta(days=7), Path("edge.sql")), (NOW, Path("new.sql"))]
        self.assertEqual(backup.expired_backups(items, 7, NOW), [])
        items = [(NOW - timedelta(days=7, minutes=1), Path("old.sql")), (NOW, Path("new.sql"))]
        self.assertEqual(backup.expired_backups(items, 7, NOW), [Path("old.sql")])

    def test_empty_list(self):
        self.assertEqual(backup.expired_backups([], 7, NOW), [])

    def test_future_dated_newest_is_protected(self):
        items = [(NOW - timedelta(days=30), Path("old.sql")), (NOW + timedelta(days=5), Path("fut.sql"))]
        self.assertEqual(backup.expired_backups(items, 7, NOW), [Path("old.sql")])


class ApplyRetentionTests(TempFolderCase):
    def test_removes_only_expired_and_keeps_recent(self):
        old = self.make("a", NOW - timedelta(days=10))
        mid = self.make("a", NOW - timedelta(days=3))
        new = self.make("a", NOW)
        self.assertEqual(backup.apply_retention(self.dir, "a", ".sql", 7, NOW), 1)
        self.assertFalse(old.exists())
        self.assertTrue(mid.exists() and new.exists())

    def test_all_backups_old_keeps_the_most_recent(self):
        a = self.make("a", NOW - timedelta(days=60))
        b = self.make("a", NOW - timedelta(days=40))
        self.assertEqual(backup.apply_retention(self.dir, "a", ".sql", 7, NOW), 1)
        self.assertFalse(a.exists())
        self.assertTrue(b.exists())

    def test_single_ancient_backup_is_never_deleted(self):
        only = self.make("a", NOW - timedelta(days=999))
        self.assertEqual(backup.apply_retention(self.dir, "a", ".sql", 1, NOW), 0)
        self.assertTrue(only.exists())

    def test_keep_days_zero_deletes_nothing(self):
        files = [self.make("a", NOW - timedelta(days=d)) for d in (900, 500, 1)]
        self.assertEqual(backup.apply_retention(self.dir, "a", ".sql", 0, NOW), 0)
        self.assertTrue(all(f.exists() for f in files))

    def test_other_databases_are_untouched(self):
        self.make("a", NOW - timedelta(days=30))
        a_new = self.make("a", NOW)
        b_old = self.make("b", NOW - timedelta(days=30))
        b_new = self.make("b", NOW)
        backup.apply_retention(self.dir, "a", ".sql", 7, NOW)
        self.assertTrue(b_old.exists() and b_new.exists() and a_new.exists())

    def test_database_whose_name_is_prefix_of_another(self):
        self.make("vendas", NOW - timedelta(days=30))
        self.make("vendas", NOW)
        other_old = self.make("vendas_2024", NOW - timedelta(days=30))
        self.make("vendas_2024", NOW)
        backup.apply_retention(self.dir, "vendas", ".sql", 7, NOW)
        self.assertTrue(other_old.exists())

    def test_other_extension_and_foreign_files_untouched(self):
        bak = self.make("a", NOW - timedelta(days=30), ext=".bak")
        self.make("a", NOW - timedelta(days=30))
        self.make("a", NOW)
        manual = self.dir / "a_manual.sql"
        manual.write_text("x")
        backup.apply_retention(self.dir, "a", ".sql", 7, NOW)
        self.assertTrue(bak.exists() and manual.exists())

    def test_missing_folder_returns_zero(self):
        self.assertEqual(backup.apply_retention(self.dir / "nao_existe", "a", ".sql", 7, NOW), 0)

    def test_special_character_database_name(self):
        name = "cli/ente:2026 ç"
        old = self.make(name, NOW - timedelta(days=20))
        new = self.make(name, NOW)
        self.assertEqual(backup.apply_retention(self.dir, name, ".sql", 7, NOW), 1)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_name_matching_is_case_insensitive(self):
        old = self.make("Vendas", NOW - timedelta(days=20))
        self.make("Vendas", NOW)
        self.assertEqual(backup.apply_retention(self.dir, "vendas", ".sql", 7, NOW), 1)
        self.assertFalse(old.exists())

    def test_retention_crossing_midnight_uses_full_timestamps(self):
        now = datetime(2026, 11, 17, 0, 10)
        just_inside = self.make("a", datetime(2026, 11, 10, 0, 11))   # 6d23h59: dentro
        just_outside = self.make("a", datetime(2026, 11, 10, 0, 9))   # 7d0h01: fora
        self.make("a", now)
        self.assertEqual(backup.apply_retention(self.dir, "a", ".sql", 7, now), 1)
        self.assertTrue(just_inside.exists())
        self.assertFalse(just_outside.exists())

    def test_unlink_failure_is_logged_and_does_not_raise(self):
        self.make("a", NOW - timedelta(days=30))
        self.make("a", NOW)
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("em uso")), \
                mock.patch.object(backup.error_log, "error") as err:
            self.assertEqual(backup.apply_retention(self.dir, "a", ".sql", 7, NOW), 0)
        err.assert_called_once()

    def test_one_failure_does_not_stop_the_other_deletions(self):
        a = self.make("a", NOW - timedelta(days=40))
        b = self.make("a", NOW - timedelta(days=30))
        self.make("a", NOW)
        real_unlink = Path.unlink

        def flaky(path, *args, **kwargs):
            if path == a:
                raise PermissionError("em uso")
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", flaky), mock.patch.object(backup.error_log, "error"):
            self.assertEqual(backup.apply_retention(self.dir, "a", ".sql", 7, NOW), 1)
        self.assertTrue(a.exists())
        self.assertFalse(b.exists())

    def test_default_now_is_current_time(self):
        old = self.make("a", datetime.now() - timedelta(days=30))
        self.make("a", datetime.now())
        self.assertEqual(backup.apply_retention(self.dir, "a", ".sql", 7), 1)
        self.assertFalse(old.exists())


class RetentionPreviewTests(TempFolderCase):
    def settings(self, **kwargs):
        return AppSettings(backup_dir=str(self.dir), **kwargs)

    def test_preview_matches_what_would_be_deleted_in_both_engines(self):
        my_dir = self.dir / backup.MYSQL_FOLDER
        sql_dir = self.dir / backup.SQL_FOLDER
        my_old = self.make("a", NOW - timedelta(days=30), ".sql", my_dir)
        self.make("a", NOW, ".sql", my_dir)
        ms_old = self.make("b", NOW - timedelta(days=30), ".bak", sql_dir)
        self.make("b", NOW, ".bak", sql_dir)
        with mock.patch.object(backup, "datetime", wraps=datetime) as dt:
            dt.now.return_value = NOW
            preview = backup.retention_preview(self.settings(), 7)
        self.assertEqual(sorted(preview), sorted([my_old, ms_old]))

    def test_safety_copies_are_excluded(self):
        sql_dir = self.dir / backup.SQL_FOLDER
        self.make("b" + backup.SAFETY_SUFFIX, datetime(2020, 1, 1), ".bak", sql_dir)
        self.make("b" + backup.SAFETY_SUFFIX, datetime(2021, 1, 1), ".bak", sql_dir)
        self.assertEqual(backup.retention_preview(self.settings(), 7), [])

    def test_custom_sqlserver_dir_and_missing_dirs(self):
        self.assertEqual(backup.retention_preview(self.settings(), 7), [])  # nada existe
        custom = self.dir / "outro"
        old = self.make("c", datetime(2020, 1, 1), ".bak", custom)
        self.make("c", datetime(2021, 1, 1), ".bak", custom)
        s = self.settings(sqlserver_backup_dir=str(custom))
        self.assertEqual(backup.retention_preview(s, 7), [old])

    def test_keep_zero_previews_nothing(self):
        my_dir = self.dir / backup.MYSQL_FOLDER
        self.make("a", datetime(2020, 1, 1), ".sql", my_dir)
        self.make("a", datetime(2021, 1, 1), ".sql", my_dir)
        self.assertEqual(backup.retention_preview(self.settings(), 0), [])

    def test_backup_locations(self):
        locs = backup.backup_locations(self.settings())
        self.assertEqual([(n, e) for n, _, e in locs], [("MySQL", ".sql"), ("SQL Server", ".bak")])
        self.assertEqual(locs[0][1], self.dir / backup.MYSQL_FOLDER)
        self.assertEqual(locs[1][1], self.dir / backup.SQL_FOLDER)


if __name__ == "__main__":
    unittest.main()
