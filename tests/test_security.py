"""Testes de backup_app.security (hash PBKDF2, Fernet, chave com DPAPI mockado).

Rodar a partir da pasta do projeto:
    python -m unittest tests.test_security -v
"""

import base64
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet

from backup_app import security


def fake_protect(data):
    return b"ENC" + data[::-1]


def fake_unprotect(data):
    if not data.startswith(b"ENC"):
        raise OSError(13, "dados invalidos")
    return data[3:][::-1]


class PasswordTests(unittest.TestCase):
    def test_roundtrip(self):
        stored = security.hash_password("segredo", iterations=1000)
        self.assertTrue(security.verify_password("segredo", stored))
        self.assertFalse(security.verify_password("Segredo", stored))
        self.assertFalse(security.verify_password("", stored))

    def test_salt_makes_hashes_differ(self):
        a = security.hash_password("x", iterations=1000)
        b = security.hash_password("x", iterations=1000)
        self.assertNotEqual(a, b)

    def test_unicode_password(self):
        stored = security.hash_password("sénha-ção-✓", iterations=1000)
        self.assertTrue(security.verify_password("sénha-ção-✓", stored))

    def test_password_containing_dollar(self):
        stored = security.hash_password("a$b$c", iterations=1000)
        self.assertTrue(security.verify_password("a$b$c", stored))

    def test_malformed_hashes_return_false_instead_of_raising(self):
        bad = ["", "abc", "pbkdf2_sha256$1$2", "md5$1$QQ==$QQ==",
               "pbkdf2_sha256$abc$QQ==$QQ==", "pbkdf2_sha256$0$QQ==$QQ==",
               "pbkdf2_sha256$-5$QQ==$QQ==", "pbkdf2_sha256$10$!!!$QQ==",
               "pbkdf2_sha256$10$QQ==$!!!", "a$b$c$d$e"]
        for stored in bad:
            with self.subTest(stored=stored):
                self.assertFalse(security.verify_password("x", stored))

    def test_tampered_digest_is_rejected(self):
        algo, it, salt, digest = security.hash_password("x", iterations=1000).split("$")
        raw = bytearray(base64.b64decode(digest))
        raw[0] ^= 1
        tampered = "$".join([algo, it, salt, base64.b64encode(bytes(raw)).decode()])
        self.assertFalse(security.verify_password("x", tampered))

    def test_is_password_hash(self):
        self.assertTrue(security.is_password_hash(security.hash_password("x", iterations=10)))
        self.assertFalse(security.is_password_hash("gAAAAAB-fernet-token"))
        self.assertFalse(security.is_password_hash(""))

    def test_needs_rehash(self):
        self.assertTrue(security.password_needs_rehash(security.hash_password("x", iterations=1000)))
        self.assertFalse(security.password_needs_rehash(security.hash_password("x")))
        for stored in ("", "lixo", "pbkdf2_sha256$abc$a$b"):
            self.assertTrue(security.password_needs_rehash(stored), stored)


class SecretBoxTests(unittest.TestCase):
    def setUp(self):
        self.box = security.SecretBox(Fernet.generate_key())

    def test_roundtrip_including_unicode(self):
        for text in ("senha", "p@ss'w\"ord;\\", "ção ✓ 日本"):
            with self.subTest(text=text):
                self.assertEqual(self.box.decrypt(self.box.encrypt(text)), text)

    def test_empty_stays_empty(self):
        self.assertEqual(self.box.encrypt(""), "")
        self.assertEqual(self.box.decrypt(""), "")

    def test_encrypt_is_not_plaintext(self):
        self.assertNotIn("segredo", self.box.encrypt("segredo"))

    def test_wrong_key_try_decrypt_returns_none(self):
        token = self.box.encrypt("x")
        other = security.SecretBox(Fernet.generate_key())
        self.assertIsNone(other.try_decrypt(token))

    def test_garbage_and_non_ascii_tokens(self):
        self.assertIsNone(self.box.try_decrypt("nao-e-token"))
        self.assertIsNone(self.box.try_decrypt("tokén-é"))  # UnicodeEncodeError

    def test_decrypt_or_plain(self):
        self.assertEqual(self.box.decrypt_or_plain("3306"), "3306")
        self.assertEqual(self.box.decrypt_or_plain(self.box.encrypt("abc")), "abc")
        self.assertEqual(self.box.decrypt_or_plain(""), "")

    def test_invalid_key_raises(self):
        with self.assertRaises(ValueError):
            security.SecretBox(b"curta")


class KeyFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "content" / "fernet.key"
        self.key = Fernet.generate_key()

    def test_dpapi_roundtrip_mocked(self):
        with mock.patch.object(security, "dpapi_available", return_value=True), \
                mock.patch.object(security, "dpapi_protect", fake_protect), \
                mock.patch.object(security, "dpapi_unprotect", fake_unprotect):
            raw = security.encode_key_file(self.key)
            self.assertTrue(raw.startswith(b"DPAPI:"))
            self.assertNotIn(self.key, raw)
            self.assertEqual(security.decode_key_file(raw + b"\r\n"), self.key)

    def test_without_dpapi_key_is_plain(self):
        with mock.patch.object(security, "dpapi_available", return_value=False):
            self.assertEqual(security.encode_key_file(self.key), self.key)
        self.assertEqual(security.encode_key_file(self.key, use_dpapi=False), self.key)

    def test_legacy_plain_key_is_accepted(self):
        self.assertEqual(security.decode_key_file(b"  " + self.key + b"\n"), self.key)

    def test_dpapi_failure_becomes_crypto_key_error(self):
        raw = b"DPAPI:" + base64.b64encode(b"qualquer")
        with mock.patch.object(security, "dpapi_unprotect", side_effect=OSError(13, "outro usuario")):
            with self.assertRaises(security.CryptoKeyError):
                security.decode_key_file(raw)

    def test_dpapi_bad_base64_becomes_crypto_key_error(self):
        with self.assertRaises(security.CryptoKeyError):
            security.decode_key_file(b"DPAPI:@@@")

    def test_invalid_key_content(self):
        for raw in (b"", b"lixo", b"DPAPI:"):
            with self.subTest(raw=raw):
                with mock.patch.object(security, "dpapi_unprotect", fake_unprotect):
                    with self.assertRaises(security.CryptoKeyError):
                        security.decode_key_file(raw)

    def test_load_key_creates_and_then_reuses(self):
        with mock.patch.object(security, "dpapi_available", return_value=False):
            first = security.load_key(path=self.path)
            self.assertTrue(self.path.exists())
            self.assertEqual(security.load_key(path=self.path), first)

    def test_load_key_without_create_raises_when_missing(self):
        with self.assertRaises(security.CryptoKeyError):
            security.load_key(create=False, path=self.path)
        self.assertFalse(self.path.exists())

    def test_load_key_corrupted_file_is_not_overwritten(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"corrompido")
        with self.assertRaises(security.CryptoKeyError):
            security.load_key(path=self.path)
        self.assertEqual(self.path.read_bytes(), b"corrompido")

    def test_load_key_path_is_directory(self):
        self.path.mkdir(parents=True)
        with self.assertRaises(security.CryptoKeyError):
            security.load_key(path=self.path)

    def test_write_key_then_load_with_dpapi_mock(self):
        with mock.patch.object(security, "dpapi_available", return_value=True), \
                mock.patch.object(security, "dpapi_protect", fake_protect), \
                mock.patch.object(security, "dpapi_unprotect", fake_unprotect):
            security.write_key(self.key, self.path)
            self.assertTrue(self.path.read_bytes().startswith(b"DPAPI:"))
            self.assertEqual(security.load_key(path=self.path), self.key)


if __name__ == "__main__":
    unittest.main()
