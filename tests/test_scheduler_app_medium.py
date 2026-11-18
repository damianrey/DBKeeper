"""Testes: backup agendado adiado durante restauracao e encerramento esperando o pool global.

    python -m unittest tests.test_scheduler_app_medium -v
"""

import unittest
from unittest import mock

from PyQt5.QtCore import QCoreApplication

from backup_app import app as app_mod
from backup_app import scheduler as sched_mod
from backup_app.backup import BackupAlreadyRunning

_app = QCoreApplication.instance() or QCoreApplication([])


class PostponeTests(unittest.TestCase):
    def setUp(self):
        self.sch = sched_mod.BackupScheduler()
        self.addCleanup(self.sch.stop)

    def run_task(self, origin):
        task = sched_mod._BackupTask(origin)
        finished, postponed = [], []
        task.signals.finished.connect(finished.append)
        task.signals.postponed.connect(postponed.append)
        with mock.patch.object(sched_mod, "run_backup", side_effect=BackupAlreadyRunning("restauracao")):
            task.run()
        return finished, postponed

    def test_scheduled_conflict_is_postponed_not_failed(self):
        finished, postponed = self.run_task("agendado")
        self.assertEqual(finished, [])
        self.assertEqual(postponed, ["restauracao"])

    def test_manual_conflict_still_reports_failure(self):
        finished, postponed = self.run_task("manual")
        self.assertEqual(postponed, [])
        self.assertEqual(finished[0].error, "restauracao")

    def test_postponed_schedules_retry_without_finishing(self):
        got = []
        self.sch.backup_finished.connect(got.append)
        self.sch._current_task = object()
        with mock.patch.object(self.sch, "_schedule_retry") as retry:
            self.sch._on_postponed("x")
        retry.assert_called_once()
        self.assertFalse(self.sch.is_running)
        self.assertEqual(got, [])

    def test_retry_triggers_scheduled_backup(self):
        with mock.patch.object(self.sch, "trigger") as trig:
            self.sch._retry()
        trig.assert_called_once_with("agendado")

    def test_retry_skipped_when_paused(self):
        self.sch._paused = True
        with mock.patch.object(self.sch, "trigger") as trig:
            self.sch._retry()
        trig.assert_not_called()

    def test_gives_up_after_max_retries_with_failure_report(self):
        got = []
        self.sch.backup_finished.connect(got.append)
        with mock.patch.object(self.sch, "_schedule_retry") as retry:
            for _ in range(sched_mod.POSTPONE_MAX_RETRIES):
                self.sch._on_postponed("x")
            self.assertEqual(retry.call_count, sched_mod.POSTPONE_MAX_RETRIES)
            self.assertEqual(got, [])
            self.sch._on_postponed("x")
        self.assertEqual(retry.call_count, sched_mod.POSTPONE_MAX_RETRIES)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].error, "x")
        self.assertEqual(self.sch._postponed, 0)


class QuitTests(unittest.TestCase):
    def test_quit_waits_for_global_pool(self):
        fake = mock.Mock()
        fake.tray = None
        with mock.patch.object(app_mod, "QThreadPool") as pool, \
                mock.patch.object(app_mod.QCoreApplication, "quit"):
            app_mod.BackupApplication._quit(fake)
        fake.scheduler.wait_for_done.assert_called_once_with(5000)
        pool.globalInstance.return_value.waitForDone.assert_called_once_with(5000)


if __name__ == "__main__":
    unittest.main()
