"""Testes de backup_app.paths (gravacao atomica), so em diretorios temporarios.

Rodar a partir da pasta do projeto:
    python -m unittest tests.test_paths -v
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backup_app import paths


class AtomicWriteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_creates_missing_parent_directories(self):
        target = self.dir / "a" / "b" / "file.txt"
        paths.atomic_write_text(target, "olá")
        self.assertEqual(target.read_text(encoding="utf-8"), "olá")

    def test_overwrites_and_leaves_no_tmp_file(self):
        target = self.dir / "f.txt"
        paths.atomic_write_text(target, "um")
        paths.atomic_write_text(target, "dois")
        self.assertEqual(target.read_text(encoding="utf-8"), "dois")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["f.txt"])

    def test_utf8_is_used_regardless_of_locale(self):
        target = self.dir / "u.txt"
        text = "ção ✓"
        paths.atomic_write_text(target, text)
        self.assertEqual(target.read_bytes(), text.encode("utf-8"))

    def test_failed_replace_keeps_original_content(self):
        target = self.dir / "f.txt"
        paths.atomic_write_text(target, "original")
        with mock.patch.object(paths.os, "replace", side_effect=OSError("bloqueado")):
            with self.assertRaises(OSError):
                paths.atomic_write_text(target, "novo")
        self.assertEqual(target.read_text(encoding="utf-8"), "original")

    def test_failed_write_keeps_original_content(self):
        target = self.dir / "f.txt"
        paths.atomic_write_text(target, "original")
        with mock.patch.object(paths.os, "fsync", side_effect=OSError("disco cheio")):
            with self.assertRaises(OSError):
                paths.atomic_write_text(target, "novo")
        self.assertEqual(target.read_text(encoding="utf-8"), "original")

    def test_bytes_roundtrip(self):
        target = self.dir / "sub" / "k.bin"
        paths.atomic_write_bytes(target, b"\x00\xff\x10")
        self.assertEqual(target.read_bytes(), b"\x00\xff\x10")

    def test_empty_text(self):
        target = self.dir / "e.txt"
        paths.atomic_write_text(target, "")
        self.assertEqual(target.read_text(encoding="utf-8"), "")

    def test_parent_is_a_file_raises(self):
        blocker = self.dir / "blocker"
        blocker.write_text("x")
        with self.assertRaises(OSError):
            paths.atomic_write_text(blocker / "child.txt", "x")

    def test_all_project_paths_are_absolute(self):
        for value in (paths.BASE_DIR, paths.CONFIG_DIR, paths.CONTENT_DIR, paths.LOGS_DIR,
                      paths.SETTINGS_FILE, paths.DB_CREDENTIALS_FILE, paths.USERS_FILE,
                      paths.KEY_FILE, paths.APP_LOCK_FILE, paths.BACKUP_LOCK_FILE):
            self.assertTrue(value.is_absolute(), value)

    def test_ensure_dirs_is_idempotent(self):
        with mock.patch.object(paths, "CONFIG_DIR", self.dir / "c"), \
                mock.patch.object(paths, "CONTENT_DIR", self.dir / "d"), \
                mock.patch.object(paths, "LOGS_DIR", self.dir / "l"):
            paths.ensure_dirs()
            paths.ensure_dirs()
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["c", "d", "l"])


if __name__ == "__main__":
    unittest.main()
