# -*- coding: utf-8 -*-
"""Tests for Scheduler background task support."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import sys
import threading
import unittest
from unittest.mock import MagicMock, patch


class _FakeJob:
    def __init__(self, schedule_module):
        self._schedule_module = schedule_module
        self.next_run = datetime(2026, 1, 1, 18, 0, 0)
        self.at_time = None

    @property
    def day(self):
        return self

    def at(self, value):
        self.at_time = value
        hour, minute = [int(part) for part in value.split(":")]
        self.next_run = datetime(2026, 1, 1, hour, minute, 0)
        return self

    def do(self, fn):
        self.job_func = fn
        self._schedule_module.jobs.append(self)
        return self


class _FakeScheduleModule:
    def __init__(self):
        self.jobs = []

    def every(self):
        return _FakeJob(self)

    def get_jobs(self):
        return list(self.jobs)

    def run_pending(self):
        return None

    def cancel_job(self, job):
        self.jobs.remove(job)


class SchedulerBackgroundTaskTestCase(unittest.TestCase):
    def test_cn_schedule_skips_holidays_and_keeps_shanghai_time_across_dst(self):
        from src.scheduler import Scheduler

        scheduler = Scheduler(schedule_time="18:30", schedule_market="cn", register_signals=False,
                              pass_scheduled_for=True)
        for current, expected in (
            ("2026-06-01T00:00:00+00:00", "2026-06-01T18:30:00+08:00"),
            ("2026-11-28T14:00:00+00:00", "2026-11-30T18:30:00+08:00"),
            ("2026-10-01T02:00:00+00:00", "2026-10-08T18:30:00+08:00"),
            ("2026-03-08T10:00:00+00:00", "2026-03-09T18:30:00+08:00"),
            ("2026-11-01T09:00:00+00:00", "2026-11-02T18:30:00+08:00"),
        ):
            with self.subTest(current=current), patch("src.scheduler._shanghai_now", return_value=datetime.fromisoformat(current)):
                scheduler.set_daily_task(lambda **kwargs: None, run_immediately=False)
                self.assertEqual(scheduler.next_run_at().isoformat(), expected)

    def test_cn_report_uses_same_claim_instant_on_restart_and_skips_stale_day(self):
        from src.scheduler import Scheduler

        morning = datetime.fromisoformat("2026-06-01T09:00:00+08:00")
        evening = morning.replace(hour=18, minute=31)
        calls = []
        scheduler = Scheduler(schedule_time="18:30", schedule_market="cn", register_signals=False,
                              pass_scheduled_for=True)
        with patch("src.scheduler._shanghai_now", return_value=morning):
            scheduler.set_daily_task(lambda scheduled_for: calls.append(scheduled_for), run_immediately=True)
        self.assertEqual(calls, [])
        with patch("src.scheduler._shanghai_now", return_value=evening):
            scheduler.run_pending_daily_tasks()
            scheduler.run_pending_daily_tasks()
            scheduler.run_startup_task()
        self.assertEqual([value.astimezone(timezone.utc).isoformat() for value in calls],
                         ["2026-06-01T10:30:00+00:00"] * 2)
        with patch("src.scheduler._shanghai_now", return_value=evening.replace(day=3, hour=8)):
            scheduler.run_pending_daily_tasks()
        self.assertEqual(len(calls), 2)

    def test_cn_alert_gate_uses_trading_calendar_for_aware_instants(self):
        from src.scheduler import in_cn_trading_session

        for moment, expected in (
            ("2026-10-01T02:00:00+00:00", False), ("2026-11-30T02:00:00+00:00", True),
            ("2026-11-30T04:30:00+00:00", False), ("2026-11-30T07:02:00+00:00", False),
            ("2026-11-30T01:15:00+00:00", True), ("2026-11-30T01:25:01+00:00", False),
            ("2026-11-30T03:30:10+00:00", True), ("2026-11-30T07:00:14+00:00", True),
            ("2026-11-30T07:00:16+00:00", False), ("2100-01-04T02:00:00+00:00", False),
        ):
            with self.subTest(moment=moment):
                self.assertEqual(in_cn_trading_session(datetime.fromisoformat(moment)), expected)

    def test_cn_calendar_unknown_blocks_startup_and_reports_reason(self):
        from src.scheduler import Scheduler

        now = datetime(2026, 11, 30, 20, tzinfo=ZoneInfo("Asia/Shanghai"))
        callback = MagicMock()
        with patch("src.core.trading_calendar._XCALS_AVAILABLE", False), \
             patch("src.scheduler._shanghai_now", return_value=now):
            scheduler = Scheduler(schedule_time="18:30", schedule_market="cn", register_signals=False)
            scheduler.set_daily_task(callback, run_immediately=True)
            scheduler.run_pending_daily_tasks()
            self.assertIsNone(scheduler.next_run_at())
            self.assertEqual(scheduler.calendar_status, "unknown")
        callback.assert_not_called()

    def test_cn_resume_after_suspension_claims_only_latest_due_slot_today(self):
        from src.scheduler import Scheduler

        scheduler = Scheduler(schedule_times=["09:30", "18:30"], schedule_market="cn",
                              register_signals=False, pass_scheduled_for=True)
        callback = MagicMock()
        friday = datetime.fromisoformat("2026-11-27T08:00:00+08:00")
        monday = datetime.fromisoformat("2026-11-30T18:34:00+08:00")
        with patch("src.scheduler._shanghai_now", return_value=friday):
            scheduler.set_daily_task(callback, run_immediately=False)
        with patch("src.scheduler._shanghai_now", return_value=monday):
            scheduler.run_pending_daily_tasks()
            scheduler.run_pending_daily_tasks()
        callback.assert_called_once_with(scheduled_for=monday.replace(minute=30))

    def test_background_task_runs_when_interval_elapsed(self):
        fake_schedule = _FakeScheduleModule()
        with patch.dict(sys.modules, {"schedule": fake_schedule}):
            from src.scheduler import Scheduler

            scheduler = Scheduler(schedule_time="18:00")
            calls = []
            fake_thread = MagicMock()
            fake_thread.is_alive.return_value = False

            def _make_thread(target=None, **kwargs):
                fake_thread.start.side_effect = target
                return fake_thread

            with patch("src.scheduler.threading.Thread", side_effect=_make_thread):
                scheduler.add_background_task(lambda: calls.append("ran"), interval_seconds=1, run_immediately=True, name="test")

        self.assertEqual(calls, ["ran"])

    def test_background_task_waits_for_interval(self):
        fake_schedule = _FakeScheduleModule()
        with patch.dict(sys.modules, {"schedule": fake_schedule}):
            from src.scheduler import Scheduler

            scheduler = Scheduler(schedule_time="18:00")
            calls = []
            scheduler.add_background_task(lambda: calls.append("ran"), interval_seconds=60, run_immediately=False, name="test")

            with patch("src.scheduler.time.time", return_value=scheduler._background_tasks[0]["last_run"] + 10):
                scheduler._run_background_tasks()

        self.assertEqual(calls, [])

    def test_run_with_schedule_registers_background_tasks_before_immediate_daily_task(self):
        fake_schedule = _FakeScheduleModule()
        with patch.dict(sys.modules, {"schedule": fake_schedule}):
            from src import scheduler as scheduler_module

            order = []

            class FakeScheduler:
                def __init__(self, schedule_time="18:00", schedule_time_provider=None):
                    order.append(("init", schedule_time))
                    order.append(("provider", callable(schedule_time_provider)))

                def add_background_task(self, **kwargs):
                    order.append(("background", kwargs["name"]))

                def set_daily_task(self, task, run_immediately=True):
                    order.append(("daily", run_immediately))

                def run(self):
                    order.append(("run", None))

            with patch.object(scheduler_module, "Scheduler", FakeScheduler):
                scheduler_module.run_with_schedule(
                    task=lambda: None,
                    run_immediately=True,
                    background_tasks=[{
                        "task": lambda: None,
                        "interval_seconds": 60,
                        "run_immediately": True,
                        "name": "event_monitor",
                    }],
                )

        self.assertEqual(order[:4], [("init", "18:00"), ("provider", False), ("background", "event_monitor"), ("daily", True)])

    def test_scheduler_reloads_daily_job_when_schedule_time_changes(self):
        fake_schedule = _FakeScheduleModule()
        with patch.dict(sys.modules, {"schedule": fake_schedule}):
            from src.scheduler import Scheduler

            scheduler = Scheduler(
                schedule_time="18:00",
                schedule_time_provider=lambda: "09:30",
            )
            scheduler.set_daily_task(lambda: None, run_immediately=False)

            self.assertEqual(len(fake_schedule.jobs), 1)
            self.assertEqual(fake_schedule.jobs[0].at_time, "18:00")

            scheduler._refresh_daily_schedule_if_needed()

        self.assertEqual(len(fake_schedule.jobs), 1)
        self.assertEqual(fake_schedule.jobs[0].at_time, "09:30")
        self.assertEqual(scheduler.schedule_time, "09:30")

    def test_scheduler_registers_multiple_daily_jobs(self):
        fake_schedule = _FakeScheduleModule()
        with patch.dict(sys.modules, {"schedule": fake_schedule}):
            from src.scheduler import Scheduler

            scheduler = Scheduler(
                schedule_time="18:00",
                schedule_times=["15:10", "09:20", "15:10"],
            )
            scheduler.set_daily_task(lambda: None, run_immediately=False)

        self.assertEqual([job.at_time for job in fake_schedule.jobs], ["09:20", "15:10"])
        self.assertEqual(scheduler.schedule_times, ["09:20", "15:10"])

    def test_scheduler_stop_cancels_registered_daily_jobs(self):
        fake_schedule = _FakeScheduleModule()
        with patch.dict(sys.modules, {"schedule": fake_schedule}):
            from src.scheduler import Scheduler

            scheduler = Scheduler(
                schedule_time="18:00",
                schedule_times=["09:20", "15:10"],
            )
            scheduler.set_daily_task(lambda: None, run_immediately=False)
            self.assertEqual(len(fake_schedule.jobs), 2)

            scheduler.stop()

        self.assertEqual(fake_schedule.jobs, [])
        self.assertEqual(scheduler._daily_jobs, [])
        self.assertIsNone(scheduler._daily_job)

    def test_stop_during_pending_jobs_prevents_new_background_dispatch(self):
        fake_schedule = _FakeScheduleModule()
        pending_jobs_entered = threading.Event()
        release_pending_jobs = threading.Event()
        background_started = threading.Event()

        def run_pending():
            pending_jobs_entered.set()
            release_pending_jobs.wait(timeout=1)

        fake_schedule.run_pending = run_pending
        with patch.dict(sys.modules, {"schedule": fake_schedule}):
            from src.scheduler import Scheduler

            scheduler = Scheduler(schedule_time="18:00")
            with patch("src.scheduler.time.time", return_value=0):
                scheduler.add_background_task(
                    background_started.set,
                    interval_seconds=30,
                    run_immediately=False,
                    name="test",
                )

            with patch("src.scheduler.time.time", return_value=30), patch(
                "src.scheduler.time.sleep",
                return_value=None,
            ):
                scheduler_thread = threading.Thread(target=scheduler.run, daemon=True)
                scheduler_thread.start()
                self.assertTrue(pending_jobs_entered.wait(timeout=1))

                scheduler.stop()
                release_pending_jobs.set()
                scheduler_thread.join(timeout=1)

        self.assertFalse(scheduler_thread.is_alive())
        self.assertFalse(background_started.wait(timeout=0.1))

    def test_stop_before_run_enters_prevents_scheduler_restart(self):
        fake_schedule = _FakeScheduleModule()
        background_started = threading.Event()
        with patch.dict(sys.modules, {"schedule": fake_schedule}):
            from src.scheduler import Scheduler

            scheduler = Scheduler(schedule_time="18:00")
            with patch("src.scheduler.time.time", return_value=0):
                scheduler.add_background_task(
                    background_started.set,
                    interval_seconds=30,
                    run_immediately=False,
                    name="test",
                )

            scheduler.stop()

            def stop_after_pending_jobs():
                scheduler.shutdown_handler.shutdown_requested = True

            fake_schedule.run_pending = stop_after_pending_jobs
            with patch("src.scheduler.time.time", return_value=30), patch(
                "src.scheduler.time.sleep",
                return_value=None,
            ):
                scheduler_thread = threading.Thread(target=scheduler.run, daemon=True)
                scheduler_thread.start()
                scheduler_thread.join(timeout=1)

        self.assertFalse(scheduler_thread.is_alive())
        self.assertFalse(background_started.wait(timeout=0.1))

    def test_shutdown_during_pending_jobs_prevents_new_background_dispatch(self):
        fake_schedule = _FakeScheduleModule()
        pending_jobs_entered = threading.Event()
        release_pending_jobs = threading.Event()
        background_started = threading.Event()

        def run_pending():
            pending_jobs_entered.set()
            release_pending_jobs.wait(timeout=1)

        fake_schedule.run_pending = run_pending
        with patch.dict(sys.modules, {"schedule": fake_schedule}):
            from src.scheduler import Scheduler

            scheduler = Scheduler(schedule_time="18:00", register_signals=False)
            with patch("src.scheduler.time.time", return_value=0):
                scheduler.add_background_task(
                    background_started.set,
                    interval_seconds=30,
                    run_immediately=False,
                    name="test",
                )

            with patch("src.scheduler.time.time", return_value=30), patch(
                "src.scheduler.time.sleep",
                return_value=None,
            ):
                scheduler_thread = threading.Thread(target=scheduler.run, daemon=True)
                scheduler_thread.start()
                self.assertTrue(pending_jobs_entered.wait(timeout=1))

                scheduler.shutdown_handler.shutdown_requested = True
                release_pending_jobs.set()
                scheduler_thread.join(timeout=1)

        self.assertFalse(scheduler_thread.is_alive())
        self.assertFalse(background_started.wait(timeout=0.1))

    def test_scheduler_keeps_existing_daily_job_when_schedule_time_invalid(self):
        fake_schedule = _FakeScheduleModule()
        with patch.dict(sys.modules, {"schedule": fake_schedule}):
            from src.scheduler import Scheduler

            scheduler = Scheduler(
                schedule_time="18:00",
                schedule_time_provider=lambda: "25:99",
            )
            scheduler.set_daily_task(lambda: None, run_immediately=False)

            scheduler._refresh_daily_schedule_if_needed()

        self.assertEqual(len(fake_schedule.jobs), 1)
        self.assertEqual(fake_schedule.jobs[0].at_time, "18:00")
        self.assertEqual(scheduler.schedule_time, "18:00")

    def test_scheduler_keeps_current_daily_job_when_schedule_time_provider_fails(self):
        fake_schedule = _FakeScheduleModule()
        with patch.dict(sys.modules, {"schedule": fake_schedule}):
            from src.scheduler import Scheduler

            provider_calls = {"count": 0}

            def provider():
                provider_calls["count"] += 1
                if provider_calls["count"] == 1:
                    return "09:30"
                raise RuntimeError("boom")

            scheduler = Scheduler(
                schedule_time="18:00",
                schedule_time_provider=provider,
            )
            scheduler.set_daily_task(lambda: None, run_immediately=False)

            scheduler._refresh_daily_schedule_if_needed()
            scheduler._refresh_daily_schedule_if_needed()

        self.assertEqual(len(fake_schedule.jobs), 1)
        self.assertEqual(fake_schedule.jobs[0].at_time, "09:30")
        self.assertEqual(scheduler.schedule_time, "09:30")

    def test_scheduler_rejects_invalid_initial_schedule_time(self):
        fake_schedule = _FakeScheduleModule()
        with patch.dict(sys.modules, {"schedule": fake_schedule}):
            from src.scheduler import Scheduler

            scheduler = Scheduler(schedule_time="25:99")
            calls = []

            with self.assertRaisesRegex(ValueError, "25:99"):
                scheduler.set_daily_task(lambda: calls.append("ran"), run_immediately=True)

        self.assertEqual(calls, [])
        self.assertEqual(fake_schedule.jobs, [])


if __name__ == "__main__":
    unittest.main()
