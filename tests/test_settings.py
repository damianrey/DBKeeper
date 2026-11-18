"""Testes de backup_app.settings (regras, migracao legada, ini/credenciais), em diretorio temporario.

Rodar a partir da pasta do projeto:
    python -m unittest tests.test_settings -v
"""

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet

from backup_app import security, settings
from backup_app.settings import ScheduleRule, MODE_INTERVAL


class TempConfigCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.ini = self.dir / "config" / "settings.ini"
        self.creds = self.dir / "config" / "dbcredentials.ini"
        for name, value in (("SETTINGS_FILE", self.ini), ("DB_CREDENTIALS_FILE", self.creds)):
            patcher = mock.patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_ini(self, text):
        self.ini.parent.mkdir(parents=True, exist_ok=True)
        self.ini.write_text(text, encoding="utf-8")


class ParseTests(unittest.TestCase):
    def test_parse_time(self):
        self.assertEqual(settings.parse_time("8:05"), "08:05")
        self.assertEqual(settings.parse_time(" 23:59 "), "23:59")
        self.assertEqual(settings.parse_time("00:00"), "00:00")
        for bad in ("24:00", "12:60", "", "abc", "12", "12:3:4", None):
            with self.subTest(bad=bad):
                self.assertIsNone(settings.parse_time(bad))

    def test_parse_port(self):
        self.assertEqual(settings.parse_port("3306"), 3306)
        self.assertEqual(settings.parse_port(" 65535 "), 65535)
        self.assertEqual(settings.parse_port("", 3306), 3306)
        self.assertIsNone(settings.parse_port(None))
        for bad in ("0", "65536", "-1", "abc", "33.06"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    settings.parse_port(bad)

    def test_format_interval_and_describe_days(self):
        self.assertEqual(settings.format_interval(45), "45 min")
        self.assertEqual(settings.format_interval(60), "1h")
        self.assertEqual(settings.format_interval(90), "1h30")
        self.assertEqual(settings.describe_days(settings.DAYS), "Todos os dias")
        self.assertEqual(settings.describe_days(["Segunda", "Terca", "Quarta", "Quinta", "Sexta"]),
                         "Seg\u2013Sex")
        self.assertEqual(settings.describe_days(["Sabado", "Domingo"]), "S\u00e1b, Dom")
        self.assertEqual(settings.describe_days(["Domingo", "Segunda"]), "Seg, Dom")

    def test_day_of_is_locale_independent(self):
        self.assertEqual(settings.day_of(datetime(2026, 11, 16)), "Segunda")  # 2026-11-16 e segunda
        self.assertEqual(settings.day_of(datetime(2026, 11, 22)), "Domingo")


class RuleTests(unittest.TestCase):
    def test_times_are_sorted_and_deduplicated(self):
        rule = ScheduleRule(days=["Segunda"], times=["12:00", "08:00", "12:00"])
        self.assertEqual(rule.times_of_day(), ["08:00", "12:00"])

    def test_interval_includes_both_ends(self):
        rule = ScheduleRule(days=["Segunda"], mode=MODE_INTERVAL, every_minutes=60,
                            start="08:00", end="10:00")
        self.assertEqual(rule.times_of_day(), ["08:00", "09:00", "10:00"])

    def test_interval_end_not_aligned_with_step(self):
        rule = ScheduleRule(days=["Segunda"], mode=MODE_INTERVAL, every_minutes=45,
                            start="08:00", end="10:00")
        self.assertEqual(rule.times_of_day(), ["08:00", "08:45", "09:30"])

    def test_interval_below_minimum_is_clamped_in_times_but_invalid(self):
        rule = ScheduleRule(days=["Segunda"], mode=MODE_INTERVAL, every_minutes=5,
                            start="08:00", end="09:00")
        self.assertEqual(rule.times_of_day(), ["08:00", "08:30", "09:00"])
        self.assertIn("m\u00ednimo", rule.validate())

    def test_interval_ending_at_end_of_day(self):
        rule = ScheduleRule(days=["Segunda"], mode=MODE_INTERVAL, every_minutes=30,
                            start="23:00", end="23:59")
        self.assertEqual(rule.times_of_day(), ["23:00", "23:30"])

    def test_interval_single_point_when_start_equals_end(self):
        rule = ScheduleRule(days=["Segunda"], mode=MODE_INTERVAL, every_minutes=60,
                            start="10:00", end="10:00")
        self.assertEqual(rule.times_of_day(), ["10:00"])
        self.assertIsNone(rule.validate())

    def test_interval_crossing_midnight_is_rejected(self):
        rule = ScheduleRule(days=["Segunda"], mode=MODE_INTERVAL, every_minutes=60,
                            start="22:00", end="02:00")
        self.assertIsNotNone(rule.validate())

    def test_validate_requires_days_and_times(self):
        self.assertIsNotNone(ScheduleRule(days=[], times=["08:00"]).validate())
        self.assertIsNotNone(ScheduleRule(days=["Segunda"], times=[]).validate())
        self.assertIsNone(ScheduleRule(days=["Segunda"], times=["08:00"]).validate())

    def test_disabled_rule_has_no_slots(self):
        self.assertEqual(ScheduleRule(days=["Segunda"], times=["08:00"], enabled=False).slots(), set())

    def test_overlapping_rules_do_not_duplicate_slots(self):
        a = ScheduleRule(days=["Segunda", "Terca"], times=["08:00", "12:00"])
        b = ScheduleRule(days=["Segunda"], mode=MODE_INTERVAL, every_minutes=240, start="08:00", end="16:00")
        slots = settings.all_slots([a, b])
        self.assertEqual(len(slots), len(set(slots)))
        self.assertEqual(slots.count(("Segunda", "08:00")), 1)
        self.assertEqual(slots.count(("Segunda", "12:00")), 1)

    def test_all_slots_chronological_order(self):
        rule = ScheduleRule(days=["Domingo", "Segunda"], times=["23:00", "01:00"])
        self.assertEqual(settings.all_slots([rule]), [
            ("Segunda", "01:00"), ("Segunda", "23:00"), ("Domingo", "01:00"), ("Domingo", "23:00")])

    def test_describe(self):
        self.assertEqual(ScheduleRule(days=["Sabado", "Domingo"], times=["10:00", "09:00"]).describe(),
                         "S\u00e1b, Dom: \u00e0s 09:00, 10:00")


class UpcomingRunsTests(unittest.TestCase):
    def test_crosses_midnight_into_next_day_and_week(self):
        rule = ScheduleRule(days=["Segunda"], times=["00:00", "00:30"])
        sunday_night = datetime(2026, 11, 22, 23, 50)  # domingo
        runs = settings.upcoming_runs([rule], count=3, now=sunday_night)
        self.assertEqual(runs, [datetime(2026, 11, 23, 0, 0), datetime(2026, 11, 23, 0, 30),
                                datetime(2026, 11, 30, 0, 0)])

    def test_slot_equal_to_now_is_not_upcoming(self):
        rule = ScheduleRule(days=["Segunda"], times=["10:00"])
        now = datetime(2026, 11, 16, 10, 0, 30)  # segunda 10:00:30 -> trunca para 10:00
        self.assertEqual(settings.upcoming_runs([rule], count=1, now=now), [datetime(2026, 11, 23, 10, 0)])

    def test_single_weekly_slot_after_slot_today(self):
        rule = ScheduleRule(days=["Segunda"], times=["10:00"])
        now = datetime(2026, 11, 16, 10, 1)
        self.assertEqual(settings.upcoming_runs([rule], count=5, now=now),
                         [datetime(2026, 11, 23, 10, 0) + timedelta(weeks=n) for n in range(5)])

    def test_no_rules(self):
        self.assertEqual(settings.upcoming_runs([], now=datetime(2026, 1, 1)), [])

    def test_month_and_year_rollover(self):
        rule = ScheduleRule(days=["Quinta"], times=["00:00"])
        runs = settings.upcoming_runs([rule], count=1, now=datetime(2026, 12, 31, 23, 59))  # quinta
        self.assertEqual(runs, [datetime(2027, 1, 7, 0, 0)])


class LoadSettingsTests(TempConfigCase):
    def test_missing_file_gives_defaults(self):
        loaded = settings.load_settings()
        self.assertEqual(loaded.rules, [])
        self.assertEqual(loaded.retention_days, settings.DEFAULT_RETENTION_DAYS)
        self.assertTrue(settings.needs_setup(loaded))

    def test_save_and_load_roundtrip(self):
        original = settings.AppSettings(
            rules=[ScheduleRule(days=["Segunda", "Sexta"], times=["22:30", "06:00"]),
                   ScheduleRule(days=["Sabado"], mode=MODE_INTERVAL, every_minutes=120,
                                start="08:00", end="20:00", enabled=False)],
            retention_days=14, use_mysql=True, use_sql_server=True,
            backup_dir=str(self.dir / "bk\u00e7"), mysqldump_path="C:\\x y\\mysqldump.exe",
            sqlserver_backup_dir="\\\\srv\\share", notify_start=True, notify_success=True, setup_done=True)
        settings.save_settings(original)
        loaded = settings.load_settings()
        self.assertEqual(loaded, settings.AppSettings(**{**original.__dict__,
                         "rules": [ScheduleRule(days=["Segunda", "Sexta"], times=["06:00", "22:30"]),
                                   original.rules[1]]}))

    def test_paths_with_percent_are_not_interpolated(self):
        settings.save_settings(settings.AppSettings(backup_dir="D:\\100%\\bk", setup_done=True))
        self.assertEqual(settings.load_settings().backup_dir, "D:\\100%\\bk")

    def test_retention_zero_negative_and_invalid(self):
        for raw, expected in (("0", 0), ("-3", 0), ("abc", settings.DEFAULT_RETENTION_DAYS)):
            with self.subTest(raw=raw):
                self.write_ini(f"[Schedule]\nretention_days = {raw}\n")
                self.assertEqual(settings.load_settings().retention_days, expected)

    def test_invalid_rules_are_dropped_and_valid_kept(self):
        self.write_ini(
            "[Schedule]\nretention_days = 5\n"
            "[Rule1]\ndays = Segunda\nmode = times\ntimes = 25:00\n"            # horario invalido
            "[Rule2]\ndays = Terca,Foo,terca\nmode = times\ntimes = 8:00, 08:00\n"  # dia ruim e repetido
            "[Rule3]\ndays = \nmode = times\ntimes = 10:00\n"                    # sem dias
            "[Rule4]\ndays = Quarta\nmode = interval\nevery_minutes = abc\n"     # intervalo invalido
            "[Rule5]\ndays = Quinta\nmode = interval\nevery_minutes = 10\n"      # abaixo do minimo
            "[Rule6]\ndays = Sexta\nmode = interval\nstart = 20:00\nend = 08:00\n"  # cruza meia-noite
        )
        rules = settings.load_settings().rules
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].days, ["Terca"])
        self.assertEqual(rules[0].times, ["08:00"])

    def test_rule_ordering_is_numeric(self):
        self.write_ini("[Schedule]\n"
                       "[Rule10]\ndays = Segunda\ntimes = 10:00\n"
                       "[Rule2]\ndays = Terca\ntimes = 02:00\n"
                       "[RuleX]\ndays = Sexta\ntimes = 05:00\n")
        self.assertEqual([r.days for r in settings.load_settings().rules], [["Terca"], ["Segunda"]])

    def test_unknown_mode_falls_back_to_times(self):
        self.write_ini("[Schedule]\n[Rule1]\ndays = Segunda\nmode = banana\ntimes = 07:00\n")
        rule = settings.load_settings().rules[0]
        self.assertEqual((rule.mode, rule.times), (settings.MODE_TIMES, ["07:00"]))

    def test_invalid_bool_uses_default(self):
        self.write_ini("[Schedule]\n[Backup]\nuse_mysql = talvez\nuse_sql_server = yes\n")
        loaded = settings.load_settings()
        self.assertFalse(loaded.use_mysql)
        self.assertTrue(loaded.use_sql_server)

    def test_garbage_file_does_not_raise(self):
        self.write_ini("isto nao e ini\n[ quebrado\n")
        self.assertEqual(settings.load_settings().rules, [])

    def test_needs_setup(self):
        self.assertFalse(settings.needs_setup(settings.AppSettings(setup_done=True)))
        self.assertFalse(settings.needs_setup(settings.AppSettings(use_mysql=True)))
        self.assertFalse(settings.needs_setup(settings.AppSettings(rules=[ScheduleRule(days=["Segunda"])])))

    def test_backup_root(self):
        self.assertEqual(settings.AppSettings(backup_dir="  ").backup_root, settings.BASE_DIR)
        self.assertEqual(settings.AppSettings(backup_dir="D:\\x").backup_root, Path("D:\\x"))


class LegacyMigrationTests(TempConfigCase):
    def test_days_with_same_time_are_grouped(self):
        self.write_ini("[Days]\nSegunda = True\nTerca = True\nQuarta = False\nSexta = True\n"
                       "[Time]\nSegunda = 08:00\nTerca = 8:00\nQuarta = 09:00\nSexta = 18:30\n")
        rules = settings.load_settings().rules
        by_time = {r.times[0]: r.days for r in rules}
        self.assertEqual(by_time, {"08:00": ["Segunda", "Terca"], "18:30": ["Sexta"]})

    def test_missing_time_defaults_to_midnight(self):
        self.write_ini("[Days]\nDomingo = True\n")
        rules = settings.load_settings().rules
        self.assertEqual([(r.days, r.times) for r in rules], [(["Domingo"], ["00:00"])])

    def test_invalid_time_disables_only_that_day(self):
        self.write_ini("[Days]\nSegunda = True\nTerca = True\n[Time]\nSegunda = 99:99\nTerca = 07:00\n")
        rules = settings.load_settings().rules
        self.assertEqual([(r.days, r.times) for r in rules], [(["Terca"], ["07:00"])])

    def test_legacy_invalid_bool_is_skipped(self):
        self.write_ini("[Days]\nSegunda = talvez\n[Time]\nSegunda = 08:00\n")
        self.assertEqual(settings.load_settings().rules, [])

    def test_schedule_section_blocks_legacy_migration(self):
        self.write_ini("[Schedule]\nretention_days = 3\n[Days]\nSegunda = True\n")
        self.assertEqual(settings.load_settings().rules, [])

    def test_migrated_rules_survive_save(self):
        self.write_ini("[Days]\nSegunda = True\n[Time]\nSegunda = 08:00\n")
        loaded = settings.load_settings()
        settings.save_settings(loaded)
        again = settings.load_settings()
        self.assertEqual([(r.days, r.times) for r in again.rules], [(["Segunda"], ["08:00"])])


class CredentialsTests(TempConfigCase):
    def setUp(self):
        super().setUp()
        self.box = security.SecretBox(Fernet.generate_key())

    def test_roundtrip_with_special_characters(self):
        creds = settings.DbCredentials(
            mysql=settings.MySQLCredentials(host="h", user="r\u00f3ot", password="p%$;'\"\\\u00e7", port=3307),
            sqlserver=settings.SQLServerCredentials(server="SRV\\SQLEXPRESS", user="sa",
                                                    password="x=y#z", database="", port=1433))
        settings.save_credentials(creds, self.box)
        self.assertNotIn("p%$", self.creds.read_text(encoding="utf-8"))
        self.assertEqual(settings.load_credentials(self.box), creds)

    def test_missing_file_gives_defaults(self):
        creds = settings.load_credentials(self.box)
        self.assertEqual(creds.mysql.host, "localhost")
        self.assertEqual(creds.mysql.port, 3306)
        self.assertFalse(creds.mysql.configured)
        self.assertFalse(creds.sqlserver.configured)
        self.assertIsNone(creds.sqlserver.port)

    def test_plain_legacy_port_and_invalid_port(self):
        self.creds.parent.mkdir(parents=True)
        self.creds.write_text("[MySQL]\nport = 3310\n[SQLServer]\nport = 99999\nserver = s\n")
        creds = settings.load_credentials(self.box)
        self.assertEqual(creds.mysql.port, 3310)
        self.assertIsNone(creds.sqlserver.port)
        self.assertEqual(creds.sqlserver.server, "s")  # valor nao cifrado e aceito

    def test_wrong_key_gives_empty_values_not_ciphertext(self):
        settings.save_credentials(settings.DbCredentials(
            mysql=settings.MySQLCredentials(user="root", password="x")), self.box)
        other = security.SecretBox(Fernet.generate_key())
        creds = settings.load_credentials(other)  # nao deve lancar
        self.assertEqual(creds.mysql.user, "")
        self.assertEqual(creds.mysql.password, "")

    def test_clearing_a_value_persists(self):
        creds = settings.DbCredentials(mysql=settings.MySQLCredentials(user="root", password="x"))
        settings.save_credentials(creds, self.box)
        creds.mysql.password = ""
        settings.save_credentials(creds, self.box)
        self.assertEqual(settings.load_credentials(self.box).mysql.password, "")


if __name__ == "__main__":
    unittest.main()
