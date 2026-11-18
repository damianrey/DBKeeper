"""Testes da limpeza de .cnf temporários órfãos (sem tocar em content/ real)."""

import os
import tempfile
import time
import unittest
from pathlib import Path

from backup_app import paths


def _touch(path: Path, age_seconds: int) -> None:
    path.write_text("[client]\npassword=x\n", encoding="utf-8")
    old = time.time() - age_seconds
    os.utime(str(path), (old, old))


class CleanupStaleSecretsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name)

    def test_removes_old_keeps_recent_and_unrelated(self):
        old = self.folder / "bp_mysql_old.cnf"
        recent = self.folder / "bp_mysql_recent.cnf"
        other = self.folder / "outro.txt"
        _touch(old, 7200)
        _touch(recent, 10)
        _touch(other, 7200)

        removed = paths.cleanup_stale_secrets(3600, folder=self.folder)

        self.assertEqual(removed, 1)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(other.exists())

    def test_missing_folder_returns_zero(self):
        missing = self.folder / "nao_existe"
        self.assertEqual(paths.cleanup_stale_secrets(3600, folder=missing), 0)


if __name__ == "__main__":
    unittest.main()
