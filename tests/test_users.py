"""Testes de backup_app.users (cadastro e login), com arquivo temporario.

Rodar a partir da pasta do projeto:
    python -m unittest tests.test_users -v
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet

from backup_app import security, users


class UsersTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.file = Path(self._tmp.name) / "content" / "credentials.json"
        patcher = mock.patch.object(users, "USERS_FILE", self.file)
        patcher.start()
        self.addCleanup(patcher.stop)
        # hashes baratos para os testes ficarem rapidos
        orig = security.hash_password
        p2 = mock.patch.object(users, "hash_password", lambda pw: orig(pw, iterations=1000))
        p2.start()
        self.addCleanup(p2.stop)

    def stored(self):
        return json.loads(self.file.read_text(encoding="utf-8"))

    def write_users(self, entries):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(json.dumps({"users": entries}), encoding="utf-8")


class RegisterTests(UsersTestCase):
    def test_register_and_login(self):
        users.register_user("ana", "senha1", "senha1")
        self.assertTrue(users.check_login("ana", "senha1"))
        self.assertFalse(users.check_login("ana", "outra"))
        self.assertNotIn("senha1", self.file.read_text(encoding="utf-8"))

    def test_validation_errors(self):
        cases = [(" ", "senha1", "senha1"), ("ana", "abc", "abc"), ("ana", "senha1", "senha2")]
        for args in cases:
            with self.subTest(args=args):
                with self.assertRaises(users.UserError):
                    users.register_user(*args)
        self.assertFalse(self.file.exists())

    def test_duplicate_is_case_insensitive(self):
        users.register_user("Ana", "senha1", "senha1")
        with self.assertRaises(users.UserError):
            users.register_user("ANA", "senha1", "senha1")
        self.assertEqual(users.list_usernames(), ["Ana"])

    def test_username_is_trimmed_but_login_is_case_sensitive(self):
        users.register_user("  ana  ", "senha1", "senha1")
        self.assertEqual(users.list_usernames(), ["ana"])
        self.assertTrue(users.check_login("ana", "senha1"))
        self.assertFalse(users.check_login("ANA", "senha1"))

    def test_unicode_and_special_names(self):
        name, pw = "joão o'brien", "páss$1"
        users.register_user(name, pw, pw)
        self.assertTrue(users.check_login(name, pw))

    def test_min_length_boundary(self):
        ok = "x" * users.MIN_PASSWORD_LENGTH
        short = "x" * (users.MIN_PASSWORD_LENGTH - 1)
        users.register_user("a", ok, ok)
        with self.assertRaises(users.UserError):
            users.register_user("b", short, short)


class LoginTests(UsersTestCase):
    def test_empty_credentials_and_unknown_user(self):
        users.register_user("ana", "senha1", "senha1")
        self.assertFalse(users.check_login("", "senha1"))
        self.assertFalse(users.check_login("ana", ""))
        self.assertFalse(users.check_login("zeca", "senha1"))

    def test_login_without_file(self):
        self.assertFalse(users.check_login("ana", "x"))
        self.assertFalse(users.has_users())

    def test_old_iteration_count_is_rehashed(self):
        old = security.hash_password("senha1", iterations=1000)
        self.write_users([{"username": "ana", "password": old}])
        with mock.patch.object(users, "password_needs_rehash", return_value=True):
            self.assertTrue(users.check_login("ana", "senha1"))
        self.assertNotEqual(self.stored()["users"][0]["password"], old)
        self.assertTrue(users.check_login("ana", "senha1"))

    def test_wrong_password_does_not_rewrite_file(self):
        users.register_user("ana", "senha1", "senha1")
        before = self.file.read_text(encoding="utf-8")
        with mock.patch.object(users, "password_needs_rehash", return_value=True):
            self.assertFalse(users.check_login("ana", "errada"))
        self.assertEqual(self.file.read_text(encoding="utf-8"), before)

    def test_legacy_fernet_password_is_migrated(self):
        key = Fernet.generate_key()
        token = security.SecretBox(key).encrypt("antiga")
        self.write_users([{"username": "ana", "password": token}])
        with mock.patch.object(users, "load_key", return_value=key):
            self.assertFalse(users.check_login("ana", "errada"))
            self.assertEqual(self.stored()["users"][0]["password"], token)  # nao migra no erro
            self.assertTrue(users.check_login("ana", "antiga"))
        self.assertTrue(security.is_password_hash(self.stored()["users"][0]["password"]))
        self.assertTrue(users.check_login("ana", "antiga"))  # agora sem a chave

    def test_legacy_without_key_denies_login(self):
        key = Fernet.generate_key()
        token = security.SecretBox(key).encrypt("antiga")
        self.write_users([{"username": "ana", "password": token}])
        with mock.patch.object(users, "load_key", side_effect=security.CryptoKeyError("sem chave")):
            self.assertFalse(users.check_login("ana", "antiga"))

    def test_user_entry_without_password_field(self):
        self.write_users([{"username": "ana"}])
        with mock.patch.object(users, "load_key", return_value=Fernet.generate_key()):
            self.assertFalse(users.check_login("ana", "x"))


class FileStateTests(UsersTestCase):
    def test_corrupted_file_blocks_first_registration(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_text("{ nao e json")
        self.assertTrue(users.has_users())  # na duvida, exige login
        with self.assertRaises(ValueError):
            users.check_login("ana", "x")

    def test_users_key_not_a_list_is_treated_as_empty(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_text(json.dumps({"users": "x"}))
        self.assertFalse(users.has_users())
        self.assertEqual(users.list_usernames(), [])

    def test_invalid_utf8_bytes(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b"\xff\xfe\x00")
        self.assertTrue(users.has_users())

    def test_register_on_corrupted_file_does_not_overwrite_it(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_text("{ nao e json")
        with self.assertRaises(ValueError):
            users.register_user("ana", "senha1", "senha1")
        self.assertEqual(self.file.read_text(), "{ nao e json")


if __name__ == "__main__":
    unittest.main()
