"""Chave Fernet perdida: nao recriar silenciosamente nem usar token cifrado como texto puro.

    python -m unittest tests.test_credentials_key -v
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet

from backup_app import security, settings


class KeyLossTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        self.key_file = d / "content" / "fernet.key"
        self.creds = d / "config" / "dbcredentials.ini"
        self.creds.parent.mkdir()
        for mod, name, value in (
            (security, "KEY_FILE", self.key_file),
            (security, "DB_CREDENTIALS_FILE", self.creds),
            (settings, "DB_CREDENTIALS_FILE", self.creds),
        ):
            p = mock.patch.object(mod, name, value)
            p.start()
            self.addCleanup(p.stop)

    def _save_encrypted(self, box):
        settings.save_credentials(settings.DbCredentials(
            mysql=settings.MySQLCredentials(host="h", user="root", password="pw")), box)

    def _first_token(self):
        for line in self.creds.read_text(encoding="utf-8").splitlines():
            if "gAAAA" in line:
                return line.split("=", 1)[1].strip()
        raise AssertionError("sem token")

    def test_first_use_without_ini_creates_key(self):
        key = security.load_key(create=True, path=self.key_file)
        self.assertTrue(self.key_file.exists())
        Fernet(key)

    def test_first_use_default_path_without_ini_creates_key(self):
        security.load_key(create=True)
        self.assertTrue(self.key_file.exists())

    def test_first_use_with_plain_ini_creates_key(self):
        self.creds.write_text("[MySQL]\nport = 3306\n", encoding="utf-8")
        security.load_key(create=True, path=self.key_file)
        self.assertTrue(self.key_file.exists())

    def test_missing_key_with_encrypted_ini_raises_and_does_not_create(self):
        self._save_encrypted(security.SecretBox(Fernet.generate_key()))
        with self.assertRaises(security.CryptoKeyError):
            security.load_key(create=True, path=self.key_file, credentials_path=self.creds)
        self.assertFalse(self.key_file.exists())

    def test_default_key_path_is_guarded_too(self):
        # Como o ui.py chama: load_key(create=True) sem argumentos.
        self._save_encrypted(security.SecretBox(Fernet.generate_key()))
        with self.assertRaises(security.CryptoKeyError):
            security.load_key(create=True)
        self.assertFalse(self.key_file.exists())

    def test_wrong_key_never_leaks_token_as_plain(self):
        self._save_encrypted(security.SecretBox(Fernet.generate_key()))
        other = security.SecretBox(Fernet.generate_key())
        with self.assertRaises(security.CryptoKeyError):
            other.decrypt_or_plain(self._first_token())
        creds = settings.load_credentials(other)
        for v in (creds.mysql.user, creds.mysql.password, creds.sqlserver.server):
            self.assertFalse(v.startswith("gAAAA"))
        self.assertEqual(creds.mysql.user, "")
        self.assertEqual(creds.mysql.host, "localhost")

    def test_plain_values_still_accepted(self):
        box = security.SecretBox(Fernet.generate_key())
        self.assertEqual(box.decrypt_or_plain("3306"), "3306")
        self.assertEqual(box.decrypt_or_plain(""), "")


if __name__ == "__main__":
    unittest.main()
