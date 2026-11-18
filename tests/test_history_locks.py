"""Testes de backup_app.history e backup_app.locks (sem banco real, só diretórios temporários).

Rodar a partir da pasta do projeto:
    .venv38\\Scripts\\python -m unittest tests.test_history_locks -v
"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backup_app import history
from backup_app.locks import InterProcessLock


def make_report(path=None, success=True, database="db", started=None):
    started = started or datetime(2024, 1, 1, 10, 0, 0)
    result = SimpleNamespace(engine="mysql", database=database, success=success,
                             message="ok", path=path, verified=True)
    return SimpleNamespace(started=started, finished=started + timedelta(seconds=5),
                           origin="manual", success=success,
                           summary=lambda: f"resumo {database}", results=[result])


def make_entry(success=True, finished=None, summary="s"):
    finished = finished or datetime(2024, 1, 1, 10, 0, 0)
    return history.HistoryEntry(finished, finished, "manual", success, summary)


class HistoryTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.file = Path(self._tmp.name) / "sub" / "history.jsonl"
        patcher = mock.patch.object(history, "HISTORY_FILE", self.file)
        patcher.start()
        self.addCleanup(patcher.stop)


class RecordTests(HistoryTestBase):
    def test_record_creates_dir_and_roundtrips(self):
        data_file = Path(self._tmp.name) / "x.bak"
        data_file.write_bytes(b"12345")
        history.record(make_report(path=str(data_file), database="Meu BD; DROP 'é'"))
        entries = history.load()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].databases[0].database, "Meu BD; DROP 'é'")
        self.assertEqual(entries[0].databases[0].size, 5)
        self.assertTrue(entries[0].success)

    def test_record_missing_file_gives_none_size(self):
        history.record(make_report(path=str(Path(self._tmp.name) / "nao_existe.bak")))
        self.assertIsNone(history.load()[0].databases[0].size)

    def test_record_failure_is_swallowed(self):
        with mock.patch("builtins.open", side_effect=OSError("disco cheio")), \
                mock.patch.object(history, "error_log") as log:
            history.record(make_report())
        log.error.assert_called_once()

    def test_load_newest_first(self):
        base = datetime(2024, 1, 1)
        for i in range(3):
            history.record(make_report(database=f"db{i}", started=base + timedelta(days=i)))
        self.assertEqual([e.databases[0].database for e in history.load()], ["db2", "db1", "db0"])


class TrimTests(HistoryTestBase):
    def test_trim_keeps_latest_when_over_limit(self):
        with mock.patch.object(history, "MAX_ENTRIES", 4):  # limite de folga: 6
            for i in range(7):
                history.record(make_report(database=f"db{i}"))
        names = [e.databases[0].database for e in history.load()]
        self.assertEqual(names, ["db6", "db5", "db4", "db3"])
        self.assertEqual(len(self.file.read_text(encoding="utf-8").splitlines()), 4)

    def test_trim_not_applied_within_slack(self):
        with mock.patch.object(history, "MAX_ENTRIES", 4):
            for i in range(6):
                history.record(make_report(database=f"db{i}"))
        self.assertEqual(len(self.file.read_text(encoding="utf-8").splitlines()), 6)

    def test_load_caps_at_max_entries(self):
        for i in range(5):
            history.record(make_report(database=f"db{i}"))
        with mock.patch.object(history, "MAX_ENTRIES", 2):
            self.assertEqual([e.databases[0].database for e in history.load()], ["db4", "db3"])


class LoadRobustnessTests(HistoryTestBase):
    def test_load_missing_file(self):
        self.assertEqual(history.load(), [])

    def test_load_skips_corrupt_lines(self):
        history.record(make_report(database="bom1"))
        with open(self.file, "a", encoding="utf-8") as f:
            f.write("isto nao e json\n")
            f.write('{"started": "2024-01-01T10:00:00"}\n')  # KeyError
            f.write("[1, 2]\n")  # TypeError ao indexar
            f.write('{"started": "ontem", "finished": "x", "origin": "m", "success": 1, "summary": ""}\n')
        history.record(make_report(database="bom2"))
        self.assertEqual([e.databases[0].database for e in history.load()], ["bom2", "bom1"])

    def test_load_ignores_unknown_database_fields(self):
        entry = {"started": "2024-01-01T10:00:00", "finished": "2024-01-01T10:00:05", "origin": "m",
                 "success": True, "summary": "s",
                 "databases": [{"engine": "mysql", "database": "d", "success": True,
                                "message": "", "campo_novo": 1}]}
        self.file.parent.mkdir(parents=True)
        self.file.write_text(json.dumps(entry) + "\n", encoding="utf-8")
        self.assertEqual(history.load()[0].databases[0].database, "d")

    def test_load_invalid_utf8_does_not_raise(self):
        history.record(make_report(database="bom"))
        with open(self.file, "ab") as f:
            f.write(b"\xff\xfe\x00lixo\n")
        self.assertEqual(len(history.load()), 1)

    def test_truncated_line_without_newline_then_new_record(self):
        """Queda no meio da gravação deixa linha sem \\n; o próximo record não pode ser perdido."""
        history.record(make_report(database="antigo"))
        with open(self.file, "a", encoding="utf-8") as f:
            f.write('{"started": "2024-01-01T10:00:00", "fini')  # truncada, sem \n
        history.record(make_report(database="novo"))
        names = [e.databases[0].database for e in history.load()]
        self.assertIn("novo", names)
        self.assertIn("antigo", names)


class EvaluateTests(unittest.TestCase):
    NOW = datetime(2024, 6, 10, 12, 0, 0)

    def ev(self, entries, **kw):
        args = dict(has_schedule=True, has_engine=True, running=False, now=self.NOW)
        args.update(kw)
        return history.evaluate(entries, **args)

    def test_running_has_priority(self):
        self.assertEqual(self.ev([make_entry(False)], running=True).level, history.LEVEL_RUNNING)

    def test_no_engine(self):
        self.assertEqual(self.ev([], has_engine=False).level, history.LEVEL_WARNING)

    def test_latest_failed_is_error(self):
        health = self.ev([make_entry(False, self.NOW, "falhou"), make_entry(True, self.NOW)])
        self.assertEqual((health.level, health.detail), (history.LEVEL_ERROR, "falhou"))

    def test_paused(self):
        self.assertEqual(self.ev([make_entry(True, self.NOW)], paused=True).title, "Agendamento pausado")

    def test_no_history_with_and_without_schedule(self):
        self.assertEqual(self.ev([]).level, history.LEVEL_INFO)
        self.assertEqual(self.ev([], has_schedule=False).level, history.LEVEL_WARNING)

    def test_stale_boundary(self):
        exactly = make_entry(True, self.NOW - history.STALE_AFTER)
        self.assertEqual(self.ev([exactly]).level, history.LEVEL_OK)  # > e não >=
        older = make_entry(True, self.NOW - history.STALE_AFTER - timedelta(seconds=1))
        health = self.ev([older])
        self.assertEqual(health.level, history.LEVEL_WARNING)
        self.assertIn("7 dias", health.title)

    def test_ok_and_no_schedule(self):
        entries = [make_entry(True, self.NOW - timedelta(hours=1), "tudo certo")]
        self.assertEqual(self.ev(entries).level, history.LEVEL_OK)
        self.assertEqual(self.ev(entries, has_schedule=False).level, history.LEVEL_WARNING)

    def test_past_midnight_success_still_ok(self):
        finished = datetime(2024, 6, 9, 23, 59, 0)
        health = self.ev([make_entry(True, finished)], now=datetime(2024, 6, 10, 0, 1, 0))
        self.assertEqual(health.level, history.LEVEL_OK)


class LockTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "novo_dir" / "backup.lock"
        self.locks = []

    def make(self):
        lock = InterProcessLock(self.path)
        self.locks.append(lock)
        return lock

    def tearDown(self):
        for lock in self.locks:
            lock.release()

    def test_acquire_creates_parent_and_locks(self):
        lock = self.make()
        self.assertTrue(lock.acquire())
        self.assertTrue(lock.locked)
        self.assertTrue(self.path.exists())

    def test_acquire_is_idempotent_for_same_instance(self):
        lock = self.make()
        self.assertTrue(lock.acquire())
        self.assertTrue(lock.acquire())

    def test_second_acquire_fails(self):
        first, second = self.make(), self.make()
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        self.assertFalse(second.locked)

    def test_release_then_reacquire(self):
        first, second = self.make(), self.make()
        self.assertTrue(first.acquire())
        first.release()
        self.assertFalse(first.locked)
        self.assertTrue(second.acquire())
        second.release()
        self.assertTrue(first.acquire())

    def test_release_without_acquire_is_noop(self):
        self.make().release()

    def test_context_manager_releases(self):
        with self.make() as lock:
            self.assertTrue(lock.acquire())
        self.assertFalse(lock.locked)
        self.assertTrue(self.make().acquire())

    def test_failed_acquire_does_not_leak_handle(self):
        first, second = self.make(), self.make()
        first.acquire()
        with mock.patch("builtins.open", wraps=open) as opened:
            second.acquire()
        handle = opened.mock_calls  # abriu o arquivo, mas não manteve o handle
        self.assertTrue(handle)
        self.assertIsNone(second._handle)


if __name__ == "__main__":
    unittest.main()
