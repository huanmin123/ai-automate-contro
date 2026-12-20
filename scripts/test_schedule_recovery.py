"""Exercise same-root schedule claims and process death with isolated local plans."""
from datetime import UTC, datetime, timedelta
import json
import multiprocessing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_automate_contro.app import schedule_manager as manager


def _run_worker(root, ready, release, crash):
    execute = manager.run_plan

    def hold_after_effect(*args, **kwargs):
        result = execute(*args, **kwargs)
        if result.status != "passed":
            raise AssertionError(result.error)
        if crash:
            os._exit(71)
        ready.set()
        if not release.wait(30):
            raise TimeoutError("Test did not release the schedule")
        return result

    with patch.object(manager, "run_plan", hold_after_effect):
        scan = manager.run_due_schedules(root)
        if not scan["ran"] or not scan["ran"][0]["ok"]:
            raise AssertionError(scan)


class ScheduleRecovery(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.plan = self.root / "plans" / "example" / "plan.json"
        self.plan.parent.mkdir(parents=True)
        self.plan.write_text(json.dumps({
            "name": "example", "automation_type": "browser",
            "steps": [{"action": "write", "type": "text", "path": "receipt.txt", "value": "done"}],
        }), encoding="utf-8")
        self.add("a")

    def add(self, identifier, *, replace=False):
        return manager.add_schedule(
            self.root, schedule_id=identifier, plan_file=self.plan, replace=replace,
            trigger={"type": "interval", "every_seconds": 3600, "run_immediately": True},
        )

    def worker(self, *, crash=False):
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        worker = ctx.Process(target=_run_worker, args=(self.root, ready, release, crash))
        worker.start()

        def finish():
            release.set()
            worker.join(30)
            self.assertEqual(worker.exitcode, 71 if crash else 0)

        self.addCleanup(finish)
        if crash:
            worker.join(30)
            self.assertEqual(worker.exitcode, 71)
        else:
            self.assertTrue(ready.wait(30), "Worker never reached the business effect")
        self.assertEqual((self.plan.parent / "output/text/receipt.txt").read_text(encoding="utf-8"), "done")
        return release, worker

    def pending(self, *, active=False):
        record, = manager.list_schedules(self.root)["pending"]
        self.assertIs(record["active"], active)
        self.assertTrue(record["run_id"])
        return record["run_id"]

    def assert_blocked(self):
        with patch.object(manager, "run_plan") as execute:
            # Even a later interval cannot be claimed while the first run is unresolved.
            future = datetime.now(UTC) + timedelta(days=2)
            with patch.object(manager, "_now_in_timezone", return_value=future):
                self.assertEqual(manager.run_due_schedules(self.root)["ran"], [])
            manual = manager.run_schedule_now(self.root, "a")
            self.assertFalse(manual["ok"])
            self.assertFalse(manual["ran"])
            execute.assert_not_called()
        with self.assertRaises(ValueError):
            manager.remove_schedule(self.root, "a")
        with self.assertRaises(ValueError):
            self.add("a", replace=True)

    def test_inflight_scan_manual_and_competing_writes(self):
        release, worker = self.worker()
        run_id = self.pending(active=True)
        self.assert_blocked()
        with self.assertRaises(ValueError):
            manager.resolve_schedule(self.root, "a", run_id=run_id, evidence="still executing")
        self.add("b")
        self.assertTrue(manager.run_schedule_now(self.root, "b")["ok"])
        manager.set_schedule_enabled(self.root, "a", False)
        release.set()
        worker.join(30)
        self.assertEqual(worker.exitcode, 0)
        state = manager.load_schedule_state(self.root)
        self.assertEqual({k: v["last_status"] for k, v in state.items()}, {"a": "passed", "b": "passed"})
        self.assertEqual(state["a"]["run_id"], run_id)
        for record in state.values():
            self.assertGreaterEqual(datetime.fromisoformat(record["last_finished_at"]),
                                    datetime.fromisoformat(record["last_started_at"]))
        self.assertFalse(manager.list_schedules(self.root)["schedules"][0]["enabled"])
        self.assertEqual(manager.list_schedules(self.root)["pending"], [])

    def test_crash_after_effect_requires_matching_resolution(self):
        self.worker(crash=True)
        run_id = self.pending()
        manager.set_schedule_enabled(self.root, "a", False)
        manager.set_schedule_enabled(self.root, "a", True)
        self.assert_blocked()
        for token, evidence in [(run_id, "  "), ("stale", "checked")]:
            with self.assertRaises(ValueError):
                manager.resolve_schedule(self.root, "a", run_id=token, evidence=evidence)
        self.assertEqual(self.pending(), run_id)
        before = manager.load_schedule_state(self.root)["a"]
        with patch.object(manager, "run_plan") as execute:
            result = manager.resolve_schedule(self.root, "a", run_id=run_id, evidence="receipt verified")
            self.assertTrue(result["ok"])
            self.assertEqual(manager.run_due_schedules(self.root)["ran"], [])
            execute.assert_not_called()
        state = manager.load_schedule_state(self.root)["a"]
        self.assertEqual(state["last_started_at"], before["last_started_at"])
        self.assertEqual(state["evidence"], "receipt verified")
        self.assertEqual(state["last_status"], "resolved")
        with self.assertRaises(ValueError):
            manager.resolve_schedule(self.root, "a", run_id=run_id, evidence="replayed")

    def test_overdue_legacy_record_and_delayed_confirmation(self):
        old_start = "2022-01-01T00:00:00+00:00"
        manager.save_schedule_state(self.root, {"a": {"last_status": "running", "last_started_at": old_start}})
        self.assert_blocked()
        token = self.pending()
        self.assertEqual(self.pending(), token)
        self.assertEqual(manager.load_schedule_state(self.root)["a"]["run_id"], token)
        manager.resolve_schedule(self.root, "a", run_id=token, evidence="checked")
        schedule, = manager.load_schedule_config(self.root)["schedules"]
        state = manager.load_schedule_state(self.root)["a"]
        self.assertEqual(state["last_started_at"], old_start)
        resolved = datetime.fromisoformat(state["resolved_at"])
        self.assertEqual(manager.compute_next_run_at(schedule, state), resolved + timedelta(hours=1))
        self.assertEqual(datetime.fromisoformat(state["next_run_at"]), resolved + timedelta(hours=1))
        listed, = manager.list_schedules(self.root)["schedules"]
        self.assertEqual(listed["next_run_at"], state["next_run_at"])
        self.assertEqual(manager.run_due_schedules(self.root)["ran"], [])
        with patch.object(manager, "run_plan", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            manager.run_schedule_now(self.root, "a")
        new_token = self.pending()
        self.assertNotEqual(token, new_token)
        with self.assertRaises(ValueError):
            manager.resolve_schedule(self.root, "a", run_id=token, evidence="old receipt")
        self.assertEqual(self.pending(), new_token)

    def test_orphan_survives_unrelated_removal(self):
        identifier = "nested/legacy"
        manager.save_schedule_state(self.root, {
            identifier: {"last_status": "running"}, "other": {"last_status": "passed"},
        })
        manager.remove_schedule(self.root, "a")
        self.assertEqual(set(manager.load_schedule_state(self.root)), {identifier})
        token = self.pending()
        for replace in (False, True):
            with self.assertRaises(ValueError):
                self.add(identifier, replace=replace)
        manager.resolve_schedule(self.root, identifier, run_id=token, evidence="checked orphan")
        self.assertEqual(manager.list_schedules(self.root)["pending"], [])
        self.assertTrue(self.add(identifier)["ok"])

    def test_daily_confirmation_exactly_at_trigger_moves_to_tomorrow(self):
        schedule = {"timezone": "UTC", "trigger": {"type": "daily", "at": "09:30"}}
        now = datetime(2026, 1, 5, 9, 30, tzinfo=UTC)
        state = {"last_status": "resolved", "resolved_at": now.isoformat(),
                 "last_started_at": (now - timedelta(days=3)).isoformat()}
        with patch.object(manager, "_now_in_timezone", return_value=now):
            self.assertEqual(manager.compute_next_run_at(schedule, state), now + timedelta(days=1))

    def test_fall_back_uses_instants_and_only_one_daily_trigger(self):
        zone = "America/New_York"
        tz = manager._load_timezone(zone)
        config = manager.load_schedule_config(self.root)
        schedule = config["schedules"][0]
        schedule.update(timezone=zone, trigger={"type": "interval", "every_seconds": 1200})
        manager.save_schedule_config(self.root, config)
        confirmed = datetime(2026, 11, 1, 5, 50, tzinfo=UTC)
        record = {"last_status": "resolved", "resolved_at": confirmed.isoformat()}
        manager.save_schedule_state(self.root, {"a": record})
        with patch.object(manager, "_now_in_timezone", return_value=confirmed.astimezone(tz)), \
                patch.object(manager, "run_plan", side_effect=RuntimeError("unexpected run")) as run:
            manager.run_due_schedules(self.root)
            run.assert_not_called()
        schedule["trigger"] = {"type": "daily", "at": "01:30"}
        confirmed = datetime(2026, 11, 1, 6, 5, tzinfo=UTC)
        record["resolved_at"] = confirmed.isoformat()
        with patch.object(manager, "_now_in_timezone", return_value=confirmed.astimezone(tz)):
            due = manager.compute_next_run_at(schedule, record)
        self.assertEqual(due.astimezone(UTC), datetime(2026, 11, 2, 6, 30, tzinfo=UTC))

    def test_error_results_are_terminal(self):
        with patch.object(manager, "run_plan", side_effect=RuntimeError("execution failed")):
            self.assertTrue(manager.run_schedule_now(self.root, "a")["ran"])
        state = manager.load_schedule_state(self.root)["a"]
        self.assertEqual((state["last_status"], state["last_error"]), ("failed", "execution failed"))
        self.plan.write_text("{}", encoding="utf-8")
        result = manager.run_schedule_now(self.root, "a")
        self.assertFalse(result["ran"])
        self.assertTrue(result["error"])
        state = manager.load_schedule_state(self.root)["a"]
        self.assertEqual((state["last_status"], state["last_error"]), ("failed", result["error"]))
        self.assertTrue(state["next_run_at"])

    def test_failed_state_replace_preserves_previous_record_and_prevents_execution(self):
        previous = {"a": {"last_status": "passed"}}
        manager.save_schedule_state(self.root, previous)
        with patch.object(Path, "replace", side_effect=OSError("disk unavailable")), \
                patch.object(manager, "run_plan") as execute, self.assertRaisesRegex(OSError, "disk unavailable"):
            manager.run_schedule_now(self.root, "a")
        execute.assert_not_called()
        self.assertEqual(manager.load_schedule_state(self.root), previous)


if __name__ == "__main__":
    unittest.main()
