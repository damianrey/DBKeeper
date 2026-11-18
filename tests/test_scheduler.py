"""Testes de backup_app.scheduler (sem executar backups nem abrir janelas).

Usa a biblioteca `schedule` real e um QCoreApplication; run_backup nunca e chamado de verdade.

Rodar a partir da pasta do projeto:
    python -m unittest tests.test_scheduler -v
"""

import unittest
from datetime import datetime
from unittest import mock

from PyQt5.QtCore import QCoreApplication

from backup_app import scheduler as sched_mod
from backup_app.backup import BackupAlreadyRunning
from backup_app.settings import AppSettings, ScheduleRule, MODE_INTERVAL

_app = QCoreApplication.instance() or QCoreApplication([])


def make_settings(*rules):
    return AppSettings(rules=list(rules), use_mysql=True)


class ReloadTests(unittest.TestCase):
    def setUp(self):
        self.sch = sched_mod.BackupScheduler()
        self.addCleanup(self.sch.stop)

    def slots(self):
        jobs = self.sch._scheduler.jobs
        return sorted((j.start_day, j.at_time.strftime("%H:%M")) for j in jobs)

    def test_fixed_times_expand_to_one_job_per_day_and_time(self):
        self.sch.reload(make_settings(ScheduleRule(days=["Segunda", "Sexta"], times=["08:00", "20:30"])))
        self.assertEqual(self.slots(), [("friday", "08:00"), ("friday", "20:30"),
                                        ("monday", "08:00"), ("monday", "20:30")])

    def test_interval_rule(self):
        rule = ScheduleRule(days=["Terca"], mode=MODE_INTERVAL, every_minutes=60, start="09:00", end="11:00")
        self.sch.reload(make_settings(rule))
        self.assertEqual(self.slots(), [("tuesday", "09:00"), ("tuesday", "10:00"), ("tuesday", "11:00")])

    def test_overlapping_rules_do_not_duplicate_jobs(self):
        a = ScheduleRule(days=["Segunda"], times=["08:00", "12:00"])
        b = ScheduleRule(days=["Segunda"], mode=MODE_INTERVAL, every_minutes=240, start="08:00", end="16:00")
        self.sch.reload(make_settings(a, b))
        self.assertEqual(self.slots(), [("monday", "08:00"), ("monday", "12:00"), ("monday", "16:00")])

    def test_reload_replaces_previous_jobs(self):
        self.sch.reload(make_settings(ScheduleRule(days=["Segunda"], times=["08:00"])))
        self.sch.reload(make_settings(ScheduleRule(days=["Quarta"], times=["09:00"])))
        self.assertEqual(self.slots(), [("wednesday", "09:00")])

    def test_reload_twice_is_stable(self):
        s = make_settings(ScheduleRule(days=["Domingo"], times=["23:59", "00:00"]))
        self.sch.reload(s)
        self.sch.reload(s)
        self.assertEqual(self.slots(), [("sunday", "00:00"), ("sunday", "23:59")])

    def test_midnight_and_end_of_day_slots_are_accepted(self):
        self.sch.reload(make_settings(ScheduleRule(days=["Sabado"], times=["00:00", "23:59"])))
        self.assertEqual(len(self.slots()), 2)

    def test_disabled_and_empty_rules_make_no_jobs(self):
        descriptions = self.sch.reload(make_settings(
            ScheduleRule(days=["Segunda"], times=["08:00"], enabled=False)))
        self.assertEqual(self.slots(), [])
        self.assertEqual(descriptions, [])
        self.assertIsNone(self.sch.next_run())

    def test_descriptions_list_only_enabled_rules(self):
        descriptions = self.sch.reload(make_settings(
            ScheduleRule(days=["Segunda"], times=["08:00"]),
            ScheduleRule(days=["Terca"], times=["09:00"], enabled=False)))
        self.assertEqual(len(descriptions), 1)

    def test_invalid_time_is_logged_and_skipped(self):
        bad = ScheduleRule(days=["Segunda"], times=["99:99"])
        with mock.patch.object(sched_mod.error_log, "error") as err:
            self.sch.reload(make_settings(bad, ScheduleRule(days=["Terca"], times=["08:00"])))
        self.assertEqual(self.slots(), [("tuesday", "08:00")])
        self.assertTrue(err.called)

    def test_schedule_changed_signal_emitted(self):
        seen = []
        self.sch.schedule_changed.connect(lambda: seen.append(1))
        self.sch.reload(make_settings())
        self.assertEqual(seen, [1])

    def test_next_run_crossing_midnight(self):
        self.sch.reload(make_settings(ScheduleRule(days=["Segunda"], times=["00:05"])))
        # a proxima execucao e sempre no futuro e na segunda-feira as 00:05
        nxt = self.sch.next_run()
        self.assertIsNotNone(nxt)
        self.assertEqual((nxt.weekday(), nxt.hour, nxt.minute), (0, 0, 5))
        self.assertGreater(nxt, datetime.now())


class PauseTests(unittest.TestCase):
    def setUp(self):
        self.sch = sched_mod.BackupScheduler()
        self.addCleanup(self.sch.stop)
        self.settings = make_settings(ScheduleRule(days=["Segunda"], times=["08:00"]))

    def test_pause_hides_next_run_and_blocks_tick(self):
        self.sch.reload(self.settings)
        self.sch.set_paused(True)
        self.assertTrue(self.sch.paused)
        self.assertIsNone(self.sch.next_run())
        with mock.patch.object(self.sch._scheduler, "run_pending") as run:
            self.sch._tick()
        run.assert_not_called()

    def test_resume_reloads_schedule(self):
        with mock.patch.object(sched_mod, "load_settings", return_value=self.settings):
            self.sch.set_paused(True)
            self.sch.set_paused(False)
        self.assertEqual(len(self.sch._scheduler.jobs), 1)
        self.assertIsNotNone(self.sch.next_run())

    def test_setting_same_state_is_noop(self):
        with mock.patch.object(sched_mod, "load_settings") as load:
            self.sch.set_paused(False)
        load.assert_not_called()

    def test_tick_swallows_scheduler_errors(self):
        with mock.patch.object(self.sch._scheduler, "run_pending", side_effect=RuntimeError("x")), \
                mock.patch.object(sched_mod.exception_log, "exception") as log:
            self.sch._tick()
        log.assert_called_once()


class TriggerTests(unittest.TestCase):
    def setUp(self):
        self.sch = sched_mod.BackupScheduler()
        self.addCleanup(self.sch.stop)

    def test_trigger_refused_while_running(self):
        self.sch._current_task = object()
        with mock.patch.object(self.sch._pool, "start") as start:
            self.assertFalse(self.sch.trigger("agendado"))
        start.assert_not_called()

    def test_trigger_queues_one_task_and_blocks_second(self):
        started = []
        self.sch.backup_started.connect(started.append)
        with mock.patch.object(self.sch._pool, "start") as start:
            self.assertTrue(self.sch.trigger("manual"))
            self.assertFalse(self.sch.trigger("agendado"))
        self.assertEqual(start.call_count, 1)
        self.assertEqual(started, ["manual"])
        self.assertTrue(self.sch.is_running)

    def test_pool_is_single_threaded(self):
        self.assertEqual(self.sch._pool.maxThreadCount(), 1)

    def test_on_finished_clears_state(self):
        self.sch._current_task = object()
        report = object()
        got = []
        self.sch.backup_finished.connect(got.append)
        self.sch._on_finished(report)
        self.assertFalse(self.sch.is_running)
        self.assertIs(self.sch.last_report, report)
        self.assertEqual(got, [report])

    def test_task_converts_lock_conflict_to_failed_report(self):
        task = sched_mod._BackupTask("manual")  # o agendado e adiado (ver test_scheduler_app_medium)
        reports = []
        task.signals.finished.connect(reports.append)
        with mock.patch.object(sched_mod, "run_backup", side_effect=BackupAlreadyRunning("em uso")):
            task.run()
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0].error, "em uso")

    def test_task_converts_unexpected_exception_to_report(self):
        task = sched_mod._BackupTask("manual")
        reports = []
        task.signals.finished.connect(reports.append)
        with mock.patch.object(sched_mod, "run_backup", side_effect=RuntimeError("boom")), \
                mock.patch.object(sched_mod.exception_log, "exception"):
            task.run()
        self.assertIn("boom", reports[0].error)

    def test_progress_slot_stores_tuple(self):
        self.sch._on_progress("db", 1, 3, 0.5)
        self.assertEqual(self.sch.progress, ("db", 1, 3, 0.5))


if __name__ == "__main__":
    unittest.main()
