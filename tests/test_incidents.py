"""Incident persistence, retention and explicit telemetry privacy."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.bluefire.incidents import (
    AFTER_LIMIT, BEFORE_LIMIT, INCIDENT_LIMIT, IncidentJournal,
)


class JournalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.disk = None

        async def save(data):
            self.disk = deepcopy(data)

        self.store = SimpleNamespace(
            async_load=AsyncMock(side_effect=lambda: deepcopy(self.disk)),
            async_save=AsyncMock(side_effect=save),
            async_delay_save=Mock(), async_remove=AsyncMock(),
        )
        self.journal = IncidentJournal(self.store)

    async def test_days_of_failed_attempts_retain_original_outage_after_reload(
        self,
    ):
        for attempt in range(1000):
            self.journal.session_update({
                "attempt": attempt, "started_at": f"session-{attempt}",
                "ended_at": f"end-{attempt}", "end_event": "disconnected",
                "reason": "original link loss" if attempt == 0 else (
                    "adapter not advertising"
                ),
            })
            self.journal.new_session()
            self.journal.record("connection_failure", {"attempt": attempt})
        await self.journal.async_flush()
        restored = IncidentJournal(self.store)
        await restored.async_load()
        data = restored.diagnostics()
        self.assertEqual(len(data["sessions"]), 50)
        self.assertEqual(len(data["incidents"]), INCIDENT_LIMIT)
        outage, = data["outages"]
        self.assertEqual(outage["first_reason"], "original link loss")
        self.assertEqual(outage["failed_attempts"], 1000)
        restored.session_update({
            "attempt": 1, "started_at": "new-process-session",
            "ready_at": "ready", "first_data_at": "received",
        })
        self.assertIsNone(restored.diagnostics()["outages"][0]["recovered_at"])
        restored.session_update({
            "attempt": 1, "started_at": "new-process-session",
            "ready_at": "ready", "first_data_at": "received",
            "first_published_at": "published",
        })
        await restored.async_flush()
        self.assertEqual(self.disk["outages"][0]["recovered_at"], "published")
        self.assertEqual(self.disk["outages"][0]["failed_attempts"], 1000)
        self.assertEqual(len(self.disk["sessions"]), 50)

    async def test_observations_do_not_starve_failure_persistence(self):
        for _ in range(1000):
            self.journal.observe_parameter(128, 190)
        self.store.async_delay_save.assert_called_once()
        self.assertEqual(self.store.async_delay_save.call_args.args[1], 60)
        self.journal.record("gatt_failure", {"phase": "receiving"})
        self.assertEqual(self.store.async_delay_save.call_count, 2)
        self.assertEqual(self.store.async_delay_save.call_args.args[1], 1)
        callback = self.store.async_delay_save.call_args.args[0]
        await self.store.async_save(callback())
        restored = IncidentJournal(self.store)
        await restored.async_load()
        observed, = restored.observed_parameters()
        self.assertEqual(observed["reports"], 1000)
        self.assertEqual(observed["pid"], 190)
        self.assertEqual(
            restored.diagnostics()["incidents"][0]["triggers"],
            ["gatt_failure"],
        )

    async def test_two_second_recovery_bursts_do_not_erase_original_failure(
        self,
    ):
        epoch = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.journal.session_update({
            "started_at": epoch.isoformat(), "ended_at": epoch.isoformat(),
            "end_event": "disconnected", "reason": "original link loss",
        })
        for attempt in range(1, 101):
            start = epoch + timedelta(seconds=attempt * 3)
            record = {
                "started_at": start.isoformat(),
                "first_published_at": start.isoformat(),
            }
            self.journal.session_update(record)
            record.update({
                "ended_at": (start + timedelta(seconds=2)).isoformat(),
                "end_event": "disconnected", "reason": "another short burst",
            })
            self.journal.session_update(record)
        await self.journal.async_flush()
        restored = IncidentJournal(self.store)
        await restored.async_load()
        outage, = restored.diagnostics()["outages"]
        self.assertEqual(outage["first_reason"], "original link loss")
        self.assertEqual(outage["failed_attempts"], 101)
        self.assertEqual(outage["brief_recoveries"], 100)
        self.assertIsNone(outage["recovered_at"])
        self.assertEqual(outage["first_recovered_at"],
                         (epoch + timedelta(seconds=3)).isoformat())

    async def test_inventory_and_cancelled_scan_survive_without_raw_values(
        self,
    ):
        for mid in range(128, 256):
            for pid in (96, 174, 190, 194, 234):
                self.journal.observe_parameter(mid, pid)
        self.journal.discovery_completed({
            "mode": "active", "status": "cancelled",
            "attempted_pids": [234], "pending_pids": [237],
            "readings": [{"value": "private controller identification"}],
        })
        self.journal.session_update({
            "started_at": "initialized", "ready_at": "validated",
            "startup": {
                "stage": "ready", "firmware": [3, 23, 0],
                "j1708_available": True, "profile": 3,
                "authentication_payload": "do not persist this",
            },
        })
        await self.journal.async_flush()
        restored = IncidentJournal(self.store)
        await restored.async_load()
        data = restored.diagnostics()
        self.assertEqual(len(data["observed_parameters"]), 512)
        self.assertEqual(data["observations_dropped"], 128)
        self.assertEqual(data["last_discovery"]["status"], "cancelled")
        self.assertNotIn("private controller", json.dumps(self.disk))
        self.assertEqual(restored.adapter_state()["firmware"], [3, 23, 0])
        self.assertNotIn("authentication_payload", json.dumps(self.disk))
        await restored.async_remove()
        restored.observe_parameter(128, 190)
        restored.session_update({"started_at": "late callback"})
        restored.discovery_completed({"mode": "active"})
        self.store.async_save.reset_mock()
        await restored.async_flush()
        self.store.async_save.assert_not_awaited()
        self.assertEqual(restored.observed_parameters(), [])

    async def test_metadata_size_limit_and_corrupt_inventory_fail_explicitly(
        self,
    ):
        for field, value in (
            ("observed_parameters", [{"mid": 128, "pid": 190}]),
            ("observations_dropped", -1),
            ("sessions", [None]), ("outages", [{"started_at": "bad"}]),
            ("last_discovery", []),
        ):
            self.disk = {"incidents": [], field: value}
            with self.assertRaisesRegex(ValueError, "Invalid"):
                await IncidentJournal(self.store).async_load()
        self.journal.session_update({"started_at": "original"})
        self.journal.observe_parameter(128, 190)
        self.journal.discovery_completed({
            "mode": "active", "status": "partial",
            "errors": [{"pid": 234, "error": "x" * 2000}],
        })
        with (
            patch("custom_components.bluefire.incidents.INCIDENT_BYTES", 400),
            self.assertLogs("custom_components.bluefire.incidents", "WARNING"),
        ):
            await self.journal.async_flush()
            self.assertLessEqual(len(json.dumps(self.disk).encode()), 400)

    async def test_freezes_pre_window_coalesces_and_bounds_post_window(self):
        for sequence in range(BEFORE_LIMIT + 4):
            self.journal.observe({"sequence": sequence})
        context = {"phase": "receiving"}
        self.journal.record("framing_error", context)
        context["phase"] = "changed externally"
        self.journal.record("gatt_failure", {"phase": "startup"})
        self.assertEqual(
            self.journal.diagnostics()["incidents"][0]["context"]["phase"],
            "receiving",
        )
        for sequence in range(AFTER_LIMIT + 4):
            self.journal.observe({"sequence": sequence + 100})
        record, = self.journal.diagnostics()["incidents"]
        self.assertEqual(record["before"][0]["sequence"], 4)
        self.assertEqual(len(record["before"]), BEFORE_LIMIT)
        self.assertEqual(len(record["after"]), AFTER_LIMIT)
        self.assertEqual(record["triggers"], ["framing_error", "gatt_failure"])
        self.assertEqual(record["latest_context"]["phase"], "startup")
        self.store.async_save.assert_not_awaited()
        await self.journal.async_flush()
        restored = IncidentJournal(self.store)
        await restored.async_load()
        self.assertEqual(
            restored.diagnostics()["incidents"],
            self.journal.diagnostics()["incidents"],
        )
        record["context"]["phase"] = "changed snapshot"
        self.assertEqual(
            self.journal.diagnostics()["incidents"][0]["context"]["phase"],
            "receiving",
        )

    async def test_default_metadata_only_and_disabling_raw_purges_disk(self):
        note = {"sequence": 1, "raw_reports": [{"body_hex": "9a80600164"}]}
        self.journal.observe(note)
        self.journal.record("framing_error", {})
        self.assertNotIn(
            "raw_reports", self.journal.diagnostics()["incidents"][0][
                "before"
            ][0],
        )
        enabled = IncidentJournal(self.store, raw_enabled=True)
        enabled.observe(note)
        enabled.record("framing_error", {})
        await enabled.async_flush()
        self.assertIn("raw_reports", self.disk["incidents"][0]["before"][0])
        disabled = IncidentJournal(self.store)
        await disabled.async_load()
        self.assertNotIn("raw_reports", self.disk["incidents"][0]["before"][0])

    async def test_retention_and_sessions_do_not_join_notifications(self):
        for attempt in range(INCIDENT_LIMIT + 4):
            self.journal.new_session()
            self.journal.observe({"sequence": attempt})
            self.journal.record("connection_failure", {"attempt": attempt})
        records = self.journal.diagnostics()["incidents"]
        self.assertEqual(len(records), INCIDENT_LIMIT)
        self.assertEqual(records[0]["context"]["attempt"], 4)
        self.assertEqual(len(records[-1]["before"]), 1)
        self.journal.new_session()
        self.journal.observe({"sequence": 99})
        self.assertEqual(records[-1]["after"], [])

    async def test_byte_limit_is_enforced_and_oversized_event_is_logged(self):
        with patch("custom_components.bluefire.incidents.INCIDENT_BYTES", 500):
            with self.assertLogs(
                "custom_components.bluefire.incidents", level="WARNING",
            ):
                self.journal.record("test", {"detail": "x" * 1000})
                self.journal.diagnostics()
            self.assertLessEqual(
                len(json.dumps(self.journal._data()).encode()), 500,
            )
        self.assertEqual(self.journal.diagnostics()["dropped_oversized"], 1)
        await self.journal.async_flush()
        restored = IncidentJournal(self.store)
        await restored.async_load()
        self.assertEqual(restored.diagnostics()["dropped_oversized"], 1)

    async def test_removal_prevents_late_callbacks_from_recreating_storage(
        self,
    ):
        self.journal.record("failure", {})
        await self.journal.async_remove()
        self.journal.observe({"sequence": 1})
        self.journal.record("late", {})
        await self.journal.async_flush()
        self.store.async_remove.assert_awaited_once()
        self.store.async_save.assert_not_awaited()
        self.assertEqual(self.journal.diagnostics()["incidents"], [])

    async def test_storage_failures_are_not_success_shaped(self):
        for corrupted in (
            {"incidents": "corrupted"},
            {"incidents": [{}]},
            {"incidents": [], "dropped_oversized": -1},
            {"incidents": [{
                "context": {}, "triggers": [],
                "before": ["invalid notification"], "after": [],
            }]},
        ):
            self.disk = corrupted
            with self.assertRaisesRegex(ValueError, "Invalid"):
                await self.journal.async_load()
        self.journal.record("failure", {})
        self.store.async_save.side_effect = OSError("disk full")
        with self.assertRaisesRegex(OSError, "disk full"):
            await self.journal.async_flush()
        self.store.async_save.side_effect = None
        await self.journal.async_flush()
        self.assertEqual(self.store.async_save.await_count, 2)

    async def test_frequent_observations_do_not_postpone_the_scheduled_save(
        self,
    ):
        self.journal.record("failure", {})
        for sequence in range(AFTER_LIMIT):
            self.journal.observe({"sequence": sequence})
        self.store.async_delay_save.assert_called_once()
        callback = self.store.async_delay_save.call_args.args[0]
        await self.store.async_save(callback())
        self.assertEqual(
            len(self.disk["incidents"][0]["after"]), AFTER_LIMIT,
        )
        self.journal.record("another_failure", {})
        self.assertEqual(self.store.async_delay_save.call_count, 2)

    async def test_session_completion_preserves_initial_and_final_context(
        self,
    ):
        self.journal.record("failure", {"attempt": 1, "phase": "startup"})
        self.journal.finish_session({"attempt": 2})
        self.assertNotIn(
            "final_context", self.journal.diagnostics()["incidents"][0],
        )
        final = {"attempt": 1, "phase": "idle", "cleanup_operations": ["done"]}
        self.journal.finish_session(final)
        self.journal.observe({"sequence": 99})
        record, = self.journal.diagnostics()["incidents"]
        self.assertEqual(record["context"]["phase"], "startup")
        self.assertEqual(record["final_context"], final)
        self.assertEqual(record["after"], [])
        self.assertIn("completed_at", record)

    async def test_notifications_arriving_during_flush_are_saved(self):
        saving = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def save(data):
            nonlocal calls
            calls += 1
            if calls == 1:
                saving.set()
                await release.wait()
            self.disk = deepcopy(data)

        self.store.async_save.side_effect = save
        self.journal.record("failure", {})
        flush = asyncio.create_task(self.journal.async_flush())
        await saving.wait()
        self.journal.observe({"sequence": 2})
        release.set()
        await flush
        self.assertEqual(self.disk["incidents"][0]["after"], [{"sequence": 2}])
        self.assertEqual(calls, 2)

    async def test_remove_waits_for_in_flight_save_then_prevents_recreation(
        self,
    ):
        saving = asyncio.Event()
        release = asyncio.Event()

        async def save(data):
            saving.set()
            await release.wait()

        self.store.async_save.side_effect = save
        self.journal.record("failure", {})
        flush = asyncio.create_task(self.journal.async_flush())
        await saving.wait()
        remove = asyncio.create_task(self.journal.async_remove())
        await asyncio.sleep(0)
        self.journal.record("late", {})
        self.store.async_remove.assert_not_awaited()
        release.set()
        await asyncio.gather(flush, remove)
        self.store.async_remove.assert_awaited_once()
        self.assertEqual(self.store.async_save.await_count, 1)
