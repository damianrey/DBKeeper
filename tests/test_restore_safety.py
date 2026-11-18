"""Testes de segurança da restauração (sem banco de dados real).

    .venv38\Scripts\python -m unittest tests.test_restore_safety -v
"""

import unittest
from types import SimpleNamespace
from unittest import mock

from backup_app import restore
from backup_app.restore import RestoreError, RestoreRequest

CREDS = SimpleNamespace(host="localhost", port=3306, user="u", password="p")


def _replace_request():
    return RestoreRequest(engine=restore.ENGINE_MYSQL, path="dump.sql", target="db1", replace=True)


class MysqlReplaceRecoveryTests(unittest.TestCase):
    def _run(self, statement_effects, import_effects):
        statements = []

        def fake_statement(creds, statement):
            statements.append(statement)
            effect = statement_effects(statement)
            if effect:
                raise effect

        imports = []

        def fake_import(client, creds, target, path, on_fraction=None):
            imports.append(path)
            effect = import_effects(path)
            if effect:
                raise effect

        patches = [
            mock.patch.object(restore, "check_sql_dump"),
            mock.patch.object(restore, "find_mysql_client", return_value="mysql.exe"),
            mock.patch.object(restore, "get_mysql_databases_and_version", return_value=(["db1"], "8.0")),
            mock.patch.object(restore, "_safety_copy_mysql", return_value="safety.sql"),
            mock.patch.object(restore, "_mysql_statement", side_effect=fake_statement),
            mock.patch.object(restore, "_import_dump", side_effect=fake_import),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        with self.assertRaises(RestoreError) as caught:
            restore._restore_mysql(_replace_request(), SimpleNamespace(), CREDS)
        return str(caught.exception), statements, imports

    def test_failed_import_reimports_safety_copy(self):
        message, statements, imports = self._run(
            lambda s: None, lambda path: RuntimeError("boom") if path == "dump.sql" else None)
        self.assertEqual(imports, ["dump.sql", "safety.sql"])
        self.assertIn("recuperado", message)
        self.assertIn("boom", message)
        self.assertEqual(statements.count("DROP DATABASE `db1`"), 1)
        self.assertIn("CREATE DATABASE `db1`", statements)

    def test_failed_create_is_recovered(self):
        creates = []

        def effects(statement):
            if statement.startswith("CREATE"):
                creates.append(statement)
                if len(creates) == 1:
                    return RuntimeError("create falhou")

        message, _, imports = self._run(effects, lambda path: None)
        self.assertEqual(imports, ["safety.sql"])
        self.assertIn("recuperado", message)

    def test_recovery_failure_is_reported(self):
        message, _, imports = self._run(lambda s: None, lambda path: RuntimeError("falhou"))
        self.assertEqual(imports, ["dump.sql", "safety.sql"])
        self.assertIn("recuperação automática falhou", message)
        self.assertIn("safety.sql", message)


class RestoreRunningFlagTests(unittest.TestCase):
    def _request(self):
        return RestoreRequest(engine=restore.ENGINE_MYSQL, path="dump.sql", target="db1", replace=False)

    def _patch_environment(self):
        lock = mock.Mock()
        lock.acquire.return_value = True
        for patch in (
            mock.patch.object(restore, "InterProcessLock", return_value=lock),
            mock.patch.object(restore, "load_settings"),
            mock.patch.object(restore, "load_credentials"),
            mock.patch.object(restore, "load_key"),
            mock.patch.object(restore, "SecretBox"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        return lock

    def test_flag_is_set_during_restore_and_cleared_after(self):
        self._patch_environment()
        seen = []

        def fake_restore(*args):
            seen.append(restore.is_restore_running())
            return "ok"

        self.assertFalse(restore.is_restore_running())
        with mock.patch.object(restore, "_restore_mysql", side_effect=fake_restore):
            restore.restore_backup(self._request())
        self.assertEqual(seen, [True])
        self.assertFalse(restore.is_restore_running())

    def test_flag_is_cleared_after_failure(self):
        lock = self._patch_environment()
        with mock.patch.object(restore, "_restore_mysql", side_effect=RuntimeError("x")):
            with self.assertRaises(RestoreError):
                restore.restore_backup(self._request())
        self.assertFalse(restore.is_restore_running())
        lock.release.assert_called_once()

    def test_flag_not_set_when_lock_is_busy(self):
        lock = self._patch_environment()
        lock.acquire.return_value = False
        with self.assertRaises(restore.BackupAlreadyRunning):
            restore.restore_backup(self._request())
        self.assertFalse(restore.is_restore_running())


if __name__ == "__main__":
    unittest.main()
