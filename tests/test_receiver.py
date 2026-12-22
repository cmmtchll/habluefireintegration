"""Exercise the provisional BLE receiver without a radio or broker."""

import importlib
import asyncio
import json
import sys
from itertools import cycle
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.bluefire.health import Health
from custom_components.bluefire.incidents import IncidentJournal
from custom_components.bluefire.j1587 import ENTITIES
from custom_components.bluefire.telemetry import MqttBridge


def module(name, **attributes):
    result = ModuleType(name)
    result.__dict__.update(attributes)
    return result


class ReceiverTests(unittest.IsolatedAsyncioTestCase):
    async def run_ready_receiver(self, *, publish=None):
        self.bridge.async_process_j1587.side_effect = publish
        task = asyncio.create_task(self.receiver.async_run())

        async def stop():
            self.receiver.stop()
            await asyncio.wait_for(task, 2)

        self.addAsyncCleanup(stop)
        async with asyncio.timeout(1):
            while self.receiver._phase != "receiving":
                if task.done():
                    await task
                await asyncio.sleep(0)
        return task

    def send_rpm(self, rpm=1000, *, mid=128):
        self.receiver._notification_received(None, self.packet(
            bytes((154, mid, 190, 2))
            + int(rpm * 4).to_bytes(2, "little")
        ))

    async def send_j1587_and_wait(self, body):
        received = self.receiver.health.counters["j1587_reports"]
        self.receiver._notification_received(None, self.packet(body))
        # Pace BLE ingestion, not MQTT: the broker may still be blocked.
        async with asyncio.timeout(1):
            while self.receiver.health.counters["j1587_reports"] <= received:
                await asyncio.sleep(0)

    async def test_failed_filter_repairs_keep_publishing_without_reauth(self):
        self.configure_startup_session()
        self.attach_incidents()
        write = self.client.write_gatt_char.side_effect
        repairs = 0

        async def faulty_filter(characteristic, packet, *, response):
            nonlocal repairs
            body = packet[2:-1]
            if body[0] == 155 and int.from_bytes(body[2:4], "big") == 96:
                if self.receiver._startup.ready and body[4] == 0:
                    repairs += 1
                    if repairs < 4:
                        raise self.bleak_error("Unlikely Error")
                if body[4] == 1:
                    self.receiver._notification_received(
                        None, self.packet(bytes.fromhex("9a 80 60 01 64")),
                    )
            await write(characteristic, packet, response=response)

        self.client.write_gatt_char.side_effect = faulty_filter
        with (
            patch.object(self.api, "READ_WINDOW_SECONDS", 0.01),
            patch.object(self.api, "RECONNECT_MIN", 0.01),
        ):
            task = await self.run_ready_receiver()
            self.send_rpm()
            await asyncio.sleep(0.01)
            with self.assertRaisesRegex(
                self.home_assistant_error, "restore passive",
            ):
                await self.receiver.async_read(96)
            async with asyncio.timeout(1):
                while repairs < 4 or self.receiver._pending_restores:
                    self.send_rpm(1500)
                    await asyncio.sleep(0.005)
            self.send_rpm(2000)
            async with asyncio.timeout(1):
                while self.bridge.async_process_j1587.await_args.args[
                    0
                ].data != (8000).to_bytes(2, "little"):
                    await asyncio.sleep(0)
            self.assertFalse(task.done())
            self.client.disconnect.assert_not_awaited()
            self.assertEqual(self.connect.await_count, 1)
            self.assertEqual(self.startup_bodies.count(b"\x82\x00"), 1)
            self.assertFalse(self.receiver._reconnect_event.is_set())
            self.assertTrue(any(
                "subscription_restore_failed" in record["triggers"]
                for record in
                self.receiver.incidents.diagnostics()["incidents"]
            ))

    async def test_stalled_optional_identity_does_not_stop_fresh_data(self):
        self.configure_startup_session()
        writing = asyncio.Event()
        published = asyncio.Event()
        write = self.client.write_gatt_char.side_effect

        async def stall_identity(characteristic, packet, *, response):
            body = packet[2:-1]
            if body[0] == 155 and body[4] == 1:
                writing.set()
                await asyncio.Future()
            await write(characteristic, packet, response=response)

        self.client.write_gatt_char.side_effect = stall_identity
        with (
            patch.object(self.api, "OPTIONAL_WORK_DELAY", 0),
            patch.object(self.api, "BLE_OPERATION_TIMEOUT", 0.02),
            patch.object(self.api, "RECONNECT_MIN", 0.01),
        ):
            task = await self.run_ready_receiver(
                publish=lambda _: published.set(),
            )
            await asyncio.wait_for(writing.wait(), 1)
            for rpm in range(1100, 1300, 10):
                published.clear()
                self.send_rpm(rpm)
                await asyncio.wait_for(published.wait(), 1)
                await asyncio.sleep(0.003)
            self.assertGreater(
                self.bridge.async_process_j1587.await_count, 10,
            )
            self.assertTrue(self.receiver._startup.ready)
            self.assertFalse(task.done())
            self.assertEqual(self.connect.await_count, 1)
            self.client.disconnect.assert_not_awaited()
            self.assertGreater(
                self.receiver.health.counters["connection_errors"], 0,
            )

    async def test_traffic_resuming_during_failed_probe_does_not_reset_link(
        self,
    ):
        self.configure_startup_session()
        write = self.client.write_gatt_char.side_effect
        receiving = self.receiver._receive_is_recent
        probed = False

        async def late_failure(characteristic, packet, *, response):
            nonlocal probed
            if packet[2:-1] == b"\x07" and self.receiver._startup.ready:
                probed = True
                self.send_rpm(1800)
                raise self.bleak_error("Probe write failed after data resumed")
            await write(characteristic, packet, response=response)

        self.client.write_gatt_char.side_effect = late_failure
        with (
            patch("custom_components.bluefire.startup.KEEPALIVE_INTERVAL",
                  0.005),
            patch.object(self.api, "RECONNECT_MIN", 0.01),
            patch.object(self.receiver, "_receive_is_recent",
                         side_effect=lambda: probed and receiving()),
        ):
            task = await self.run_ready_receiver()
            async with asyncio.timeout(1):
                while not self.receiver.health.counters["connection_errors"]:
                    await asyncio.sleep(0)
                while self.bridge.async_process_j1587.await_args.args[
                    0
                ].data != (7200).to_bytes(2, "little"):
                    await asyncio.sleep(0)
            self.assertTrue(self.receiver._startup.ready)
            self.assertFalse(task.done())
            self.assertEqual(self.connect.await_count, 1)
            self.client.disconnect.assert_not_awaited()

    async def test_ready_filter_rejection_keeps_other_parameters_streaming(
        self,
    ):
        self.configure_startup_session()
        self.attach_incidents()
        task = await self.run_ready_receiver()
        self.receiver._notification_received(
            None, self.packet(b"\x9b\x00"),
        )
        self.send_rpm(2200)
        async with asyncio.timeout(1):
            while self.bridge.async_process_j1587.await_args is None or (
                self.bridge.async_process_j1587.await_args.args[0].data
                != (8800).to_bytes(2, "little")
            ):
                await asyncio.sleep(0)
        self.assertEqual(self.receiver._startup.subscription_rejections, 1)
        self.assertTrue(self.receiver._startup.ready)
        self.assertFalse(task.done())
        self.assertEqual(self.connect.await_count, 1)
        self.client.disconnect.assert_not_awaited()
        self.assertIn("subscription_rejected", self.receiver.incidents.
                      diagnostics()["incidents"][0]["triggers"])

    async def test_broker_hang_coalesces_backlog_and_delivers_latest_rpm(self):
        self.configure_startup_session()
        self.attach_incidents()
        publishing = asyncio.Event()
        release = asyncio.Event()
        messages = {}

        async def publish(topic, payload, retain):
            if not publishing.is_set():
                publishing.set()
                await release.wait()
            messages[topic] = payload

        self.receiver.bridge = MqttBridge("coach", publish)
        task = await self.run_ready_receiver()
        self.addCleanup(release.set)
        await asyncio.wait_for(publishing.wait(), 1)
        for index in range(500):
            await self.send_j1587_and_wait(
                bytes((154, 128, 190, 2))
                + ((1000 + index) * 4).to_bytes(2, "little"),
            )
        async with asyncio.timeout(1):
            while self.receiver.health.counters["j1587_reports"] < 501:
                await asyncio.sleep(0)
        self.assertFalse(self.receiver._overflow.is_set())
        self.assertEqual(len(self.receiver._publications), 1)
        self.assertEqual(messages, {})
        self.assertTrue(self.receiver._startup.ready)
        self.client.disconnect.assert_not_awaited()
        release.set()
        async with asyncio.timeout(1):
            topic = "vehicle/coach/j1587/128/pid/190"
            while topic not in messages or (
                json.loads(messages[topic])["value"] != 1499
            ):
                await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.assertEqual(self.connect.await_count, 1)
        session, = self.receiver.incidents.diagnostics()["sessions"]
        self.assertLessEqual(session["first_data_at"],
                             session["first_published_at"])

    async def test_mqtt_failure_and_timeout_do_not_reconnect_ble(self):
        self.configure_startup_session()
        calls = 0
        delivered = asyncio.Event()

        async def failing_broker(report):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise self.home_assistant_error("Broker offline")
            if calls == 2:
                await asyncio.Future()
            delivered.set()

        with (
            patch.object(self.api, "MQTT_PUBLISH_TIMEOUT", 0.01),
            patch.object(self.api, "RECONNECT_MIN", 0.01),
        ):
            task = await self.run_ready_receiver(publish=failing_broker)
            async with asyncio.timeout(1):
                while not delivered.is_set():
                    self.send_rpm(2000)
                    await asyncio.sleep(0.005)
            self.assertGreaterEqual(
                self.receiver.health.counters["mqtt_errors"], 2,
            )
            self.assertTrue(self.receiver._startup.ready)
            self.assertFalse(task.done())
            self.assertEqual(self.connect.await_count, 1)
            self.client.disconnect.assert_not_awaited()

    async def test_discovery_budget_cancels_stalled_write_and_repairs_filter(
        self,
    ):
        self.configure_startup_session()
        self.attach_incidents()
        write = self.client.write_gatt_char.side_effect

        async def stall_request(characteristic, packet, *, response):
            body = packet[2:-1]
            if body[0] == 155 and body[4] == 1:
                if int.from_bytes(body[2:4], "big") == 234:
                    await asyncio.Future()
                else:
                    self.receiver._notification_received(
                        None, self.packet(bytes.fromhex("9a 80 60 01 64")),
                    )
            await write(characteristic, packet, response=response)

        self.client.write_gatt_char.side_effect = stall_request
        task = await self.run_ready_receiver()
        result = await asyncio.wait_for(
            self.receiver.async_discover(duration=0.02), 0.2,
        )
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertFalse(self.receiver._discovery_active)
        with patch.object(self.api, "READ_WINDOW_SECONDS", 0.01):
            reading = await asyncio.wait_for(
                self.receiver.async_read(96), 0.2,
            )
        self.assertEqual(reading["reports"][0]["signals"][0]["value"], 50)
        async with asyncio.timeout(1):
            while self.receiver._pending_restores:
                await asyncio.sleep(0)
        self.assertTrue(self.receiver._startup.ready)
        self.assertFalse(task.done())
        self.assertEqual(self.connect.await_count, 1)
        self.client.disconnect.assert_not_awaited()

    async def test_link_loss_cancels_discovery_write_without_old_client_io(
        self,
    ):
        self.configure_startup_session()
        write = self.client.write_gatt_char.side_effect
        pending = asyncio.Event()

        async def stall_request(characteristic, packet, *, response):
            body = packet[2:-1]
            if body[0] == 155 and body[4] == 1:
                pending.set()
                await asyncio.Future()
            await write(characteristic, packet, response=response)

        self.client.write_gatt_char.side_effect = stall_request
        task = await self.run_ready_receiver()
        scan = asyncio.create_task(self.receiver.async_discover(duration=30))
        await asyncio.wait_for(pending.wait(), 1)
        self.connect.await_args.kwargs["disconnected_callback"](self.client)
        result = await asyncio.wait_for(scan, 0.2)
        self.assertEqual(result["status"], "interrupted")
        self.assertIn("disconnected", result["errors"][0]["error"])
        self.assertEqual(len(result["attempted_pids"]), 1)
        self.assertIsNone(self.receiver._read_waiter)
        self.receiver.stop()
        await asyncio.wait_for(task, 1)
        writes = self.client.write_gatt_char.await_count
        await asyncio.sleep(0.02)
        self.assertEqual(self.client.write_gatt_char.await_count, writes)
        self.assertEqual(self.connect.await_count, 1)

    async def test_silent_discovery_preserves_telemetry_and_unknowns(self):
        self.configure_startup_session()
        self.attach_incidents()
        task = await self.run_ready_receiver()
        self.receiver._notification_received(None, self.packet(
            bytes.fromhex("9a be ae 02 ff ff"),
        ))
        with patch.object(self.api, "READ_WINDOW_SECONDS", 0.001):
            report = await asyncio.wait_for(
                self.receiver.async_discover(duration=3), 2,
            )
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["pending_pids"], [])
        self.assertTrue(report["errors"])
        self.assertTrue(all(
            error["support"] == "unknown" for error in report["errors"]
        ))
        controller, = [
            item for item in report["controllers"] if item["mid"] == 190
        ]
        self.assertEqual(controller["parameters"][0]["pid"], 174)
        self.assertTrue(controller["parameters"][0]["observed_this_session"])
        self.assertNotIn("data", controller["parameters"][0])
        self.assertFalse(task.done())
        self.assertEqual(self.connect.await_count, 1)
        self.client.disconnect.assert_not_awaited()
        self.assertFalse(self.receiver._reconnect_event.is_set())
        snapshot = self.receiver.incidents.diagnostics()
        self.assertEqual(snapshot["last_discovery"]["status"], "partial")
        self.assertNotIn("readings", snapshot["last_discovery"])

    async def test_manual_read_preempts_discovery_and_repairs_old_filter(self):
        self.configure_startup_session()
        write = self.client.write_gatt_char.side_effect
        pending = asyncio.Event()

        async def requests(characteristic, packet, *, response):
            body = packet[2:-1]
            if body[0] == 155 and body[4] == 1:
                if int.from_bytes(body[2:4], "big") == 234:
                    pending.set()
                    await asyncio.Future()
                else:
                    self.receiver._notification_received(
                        None, self.packet(bytes.fromhex("9a 80 60 01 64")),
                    )
            await write(characteristic, packet, response=response)

        self.client.write_gatt_char.side_effect = requests
        task = await self.run_ready_receiver()
        scan = asyncio.create_task(self.receiver.async_discover(duration=30))
        await asyncio.wait_for(pending.wait(), 1)
        with self.assertRaisesRegex(self.home_assistant_error, "already"):
            await self.receiver.async_discover(duration=1)
        with patch.object(self.api, "READ_WINDOW_SECONDS", 0.01):
            result = await asyncio.wait_for(self.receiver.async_read(96), 0.2)
        self.assertEqual(result["reports"][0]["signals"][0]["value"], 50)
        self.assertEqual((await scan)["status"], "interrupted")
        async with asyncio.timeout(1):
            while self.receiver._pending_restores:
                await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.assertEqual(self.connect.await_count, 1)
        self.client.disconnect.assert_not_awaited()

    async def test_large_discovery_response_is_truncated_not_radio_reset(self):
        self.configure_startup_session()
        write = self.client.write_gatt_char.side_effect

        async def identity(characteristic, packet, *, response):
            body = packet[2:-1]
            if body[0] == 155 and body[4] == 1 and (
                int.from_bytes(body[2:4], "big") == 234
            ):
                reply = self.packet(bytes((154, 128, 234, 200)) + b"X" * 200)
                for offset in range(0, len(reply), 20):
                    self.receiver._notification_received(
                        None, reply[offset:offset + 20],
                    )
            await write(characteristic, packet, response=response)

        self.client.write_gatt_char.side_effect = identity
        task = await self.run_ready_receiver()
        with (
            patch.object(self.api, "READ_WINDOW_SECONDS", 0.01),
            patch.object(self.api, "DISCOVERY_READINGS_BYTES", 256),
        ):
            result = await self.receiver.async_discover(duration=0.04)
        self.assertIn(234, result["readings_truncated"])
        self.assertFalse(any(
            item["pid"] == 234 for item in result["readings"]
        ))
        self.assertFalse(task.done())
        self.assertTrue(self.receiver._startup.ready)
        self.assertEqual(self.connect.await_count, 1)
        self.client.disconnect.assert_not_awaited()

    async def test_mqtt_unique_source_overload_is_bounded_without_ble_reset(
        self,
    ):
        self.configure_startup_session()
        pending = asyncio.Event()
        release = asyncio.Event()
        delivered = asyncio.Event()

        async def broker(report):
            if not pending.is_set():
                pending.set()
                await release.wait()
            if report.mid == 128 and report.data == b"\xe0\x2e":
                delivered.set()

        task = await self.run_ready_receiver(publish=broker)
        self.addCleanup(release.set)
        await asyncio.wait_for(pending.wait(), 1)
        for mid in range(128, 256):
            for body in (
                bytes((154, mid, 190, 2, 160, 15)),
                bytes((154, mid, 96, 1, 100)),
            ):
                await self.send_j1587_and_wait(body)
        async with asyncio.timeout(1):
            while self.receiver.health.counters["j1587_reports"] < 257:
                await asyncio.sleep(0)
        self.assertLessEqual(len(self.receiver._publications), 128)
        self.assertGreater(self.receiver._publication_drops, 0)
        self.assertFalse(self.receiver._overflow.is_set())
        self.bridge.async_process_j1587.assert_awaited_once()
        release.set()
        self.send_rpm(3000)
        await asyncio.wait_for(delivered.wait(), 1)
        self.assertFalse(task.done())
        self.assertEqual(self.connect.await_count, 1)
        self.client.disconnect.assert_not_awaited()

    async def test_cleanup_cannot_remove_reports_waiting_behind_stalled_mqtt(
        self,
    ):
        self.configure_startup_session()
        pending = asyncio.Event()
        release = asyncio.Event()

        async def broker(*args):
            if not pending.is_set():
                pending.set()
                await release.wait()

        self.receiver.bridge = MqttBridge(
            "coach", broker, known_j1587=[[128, 190], [128, 96]],
        )
        task = await self.run_ready_receiver()
        self.addCleanup(release.set)
        await asyncio.wait_for(pending.wait(), 1)
        self.receiver._notification_received(
            None, self.packet(bytes.fromhex("9a 80 60 01 64")),
        )
        async with asyncio.timeout(1):
            while self.receiver.health.counters["j1587_reports"] < 2:
                await asyncio.sleep(0)
        confirm = AsyncMock()
        cleanup = asyncio.create_task(
            self.receiver.bridge.async_cleanup_unobserved(
                confirm, dry_run=False,
            ),
        )
        await asyncio.sleep(0)
        self.assertFalse(cleanup.done())
        release.set()
        result = await asyncio.wait_for(cleanup, 1)
        self.assertEqual(result["count"], 0)
        confirm.assert_not_awaited()
        self.assertFalse(task.done())
        self.client.disconnect.assert_not_awaited()

    def attach_incidents(self, *, raw=False):
        store = SimpleNamespace(
            async_load=AsyncMock(return_value=None), async_save=AsyncMock(),
            async_delay_save=Mock(), async_remove=AsyncMock(),
        )
        self.receiver.incidents = IncidentJournal(store, raw_enabled=raw)
        return store

    async def test_incident_preserves_128_byte_predecessor_and_recovery(
        self,
    ):
        store = self.attach_incidents()
        rpm = self.packet(bytes.fromhex("9a 80 be 02 11 00"))
        first = rpm * 12 + rpm[:8]
        second = rpm[8:] + rpm[:6]
        second += self.packet(bytes.fromhex("9a 80 60 01 64")) * 2
        self.receiver._notification_received(None, first)
        self.receiver._notification_received(None, second)
        journal = self.receiver.incidents
        record, = journal.diagnostics()["incidents"]
        before, failure = record["before"]
        self.assertEqual(before["length"], 128)
        self.assertEqual(failure["previous_length"], 128)
        self.assertEqual(failure["pending_before"], 8)
        self.assertEqual(failure["error_offsets"], [130])
        self.assertEqual(failure["recoveries"][0]["resumed_at"], 136)
        self.assertEqual(failure["discarded_bytes"], 6)
        self.assertNotIn("raw_reports", before)
        for _ in range(8):
            self.receiver._notification_received(None, self.packet(b"\xff"))
        self.assertEqual(
            len(journal.diagnostics()["incidents"][0]["after"]), 8,
        )
        store.async_save.assert_not_awaited()
        await journal.async_flush()
        self.assertEqual(len(store.async_save.await_args.args[0]["incidents"]),
                         1)

    async def test_raw_incidents_exclude_startup_and_authentication_payloads(
        self,
    ):
        self.attach_incidents(raw=True)
        self.receiver.j1708_startup = True
        self.receiver._startup = SimpleNamespace(
            ready=False, diagnostics=Mock(return_value={"stage": "startup"}),
        )
        auth = b"\x82example-authentication"
        telemetry = bytes.fromhex("9a 80 60 01 64")
        self.receiver._notification_received(
            None, self.packet(auth) + self.packet(telemetry),
        )
        self.receiver._notification_received(
            None, b"\x7f\x00\x00" + self.packet(b"\xff") * 2,
        )
        self.receiver._startup.ready = True
        self.receiver._notification_received(
            None, self.packet(auth) + self.packet(telemetry),
        )
        record, = self.receiver.incidents.diagnostics()["incidents"]
        self.assertNotIn("raw_reports", record["before"][0])
        self.assertEqual(record["after"][0]["raw_reports"], [{
            "command": 154, "body_hex": telemetry.hex(),
        }])
        self.assertNotIn(auth.hex(), json.dumps(record))
        self.assertNotIn("recent_notifications", record["context"])

    async def test_stalled_write_freezes_pending_then_failed_request_metadata(
        self,
    ):
        store = self.attach_incidents()

        async def hang():
            await asyncio.Future()

        request = {"pid": 94, "mid": 0, "mode": "monitoring"}
        with patch.object(self.api, "GATT_STALL_SECONDS", 0.001):
            with self.assertRaises(TimeoutError):
                await self.receiver._async_gatt_operation(
                    "write", hang, 0.02, command=155, length=12,
                    request=request,
                )
        record, = self.receiver.incidents.diagnostics()["incidents"]
        self.assertEqual(record["triggers"], ["gatt_stall", "gatt_failure"])
        pending = record["context"]["gatt_operations"][0]
        failed = record["latest_context"]["gatt_operations"][0]
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["request"]["pid"], 94)
        self.assertEqual(failed["status"], "failed")
        self.assertIsNotNone(failed["io_elapsed_s"])
        store.async_save.assert_not_awaited()

    async def test_cancellation_is_not_swallowed_by_stall_observer_cleanup(
        self,
    ):
        self.attach_incidents()

        async def cancel_on_completion():
            asyncio.current_task().cancel()

        task = asyncio.create_task(self.receiver._async_gatt_operation(
            "write", cancel_on_completion, 1, command=155,
        ))
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_intentional_pause_stop_and_cleanup_do_not_record_stalls(
        self,
    ):
        self.attach_incidents()
        for state in ("paused", "closed", "cleanup"):
            self.receiver._paused = state == "paused"
            self.receiver._closed = state == "closed"
            self.receiver._phase = state
            with patch.object(self.api, "GATT_STALL_SECONDS", 0):
                await self.receiver._async_gatt_operation(
                    "write", lambda: asyncio.sleep(0.01), 1, command=155,
                )
        self.assertEqual(
            self.receiver.incidents.diagnostics()["incidents"], [],
        )

    async def test_persistent_failure_retains_cleanup_and_disconnect_callback(
        self,
    ):
        self.attach_incidents()
        self.configure_startup_session(overrides={9: b"\x00"})

        async def connect(*_args, **kwargs):
            callback = kwargs["disconnected_callback"]

            async def disconnect():
                self.client.is_connected = False
                callback(self.client)

            self.client.disconnect.side_effect = disconnect
            return self.client

        self.connect.side_effect = connect
        self.bridge.async_disconnected.side_effect = self.receiver.stop
        await asyncio.wait_for(self.receiver.async_run(), 2)
        record, = self.receiver.incidents.diagnostics()["incidents"]
        self.assertIn("connection_failure", record["triggers"])
        final = record["final_context"]
        self.assertIn("compatibility rejected", final["failure"]["reason"])
        self.assertIsNotNone(final["connection_times"]["ended_at"])
        self.assertTrue(final["disconnect_callbacks"][0]["during_cleanup"])
        self.assertEqual(
            [operation["operation"] for operation in
             final["cleanup_operations"]],
            ["disconnect"],
        )

    async def test_notification_timing_fifo_keeps_fetched_item_with_full_queue(
        self,
    ):
        chunk = self.packet(b"\xff")
        for _ in range(128):
            self.receiver._notification_received(None, chunk)
        self.assertEqual(await self.receiver._queue.get(), chunk)
        self.receiver._notification_received(None, chunk)
        self.assertEqual(self.receiver._queue.qsize(), 128)
        self.assertEqual(self.receiver._notification_times.popleft()[0], 1)
        self.assertEqual(self.receiver._notification_times[0][0], 2)
        self.assertEqual(self.receiver._notification_times[-1][0], 129)
        self.assertFalse(self.receiver._overflow.is_set())

    async def test_incident_distinguishes_mqtt_backlog_and_cached_transport(
        self,
    ):
        self.attach_incidents()
        self.configure_startup_session()
        self.client.mtu_size = 185
        publishing = asyncio.Event()
        release = asyncio.Event()

        async def publish(_report):
            publishing.set()
            await release.wait()

        self.bridge.async_process_j1587.side_effect = publish
        task = asyncio.create_task(self.receiver._async_receive_session())
        try:
            await asyncio.wait_for(publishing.wait(), 1)
            self.receiver._notification_received(
                None, b"\x7f\x00\x00" + self.packet(b"\xff") * 2,
            )
            record, = self.receiver.incidents.diagnostics()["incidents"]
            context = record["context"]
            self.assertEqual(
                context["mqtt_publishing"]["status"], "publishing",
            )
            self.assertEqual(
                context["mqtt_publishing"]["publish_status"], "pending",
            )
            self.assertGreaterEqual(
                context["processing"]["queue_wait_s"], 0,
            )
            self.assertEqual(context["transport"]["reported_mtu"], 185)
            self.assertFalse(context["transport"]["mtu_verified"])
            self.assertIsNone(context["transport"]["hci_disconnect_reason"])
            requests = [
                operation["request"]
                for operation in context["gatt_operations"]
                if operation["request"] is not None
            ]
            self.assertTrue(any(r["interval_ms"] == 1000 for r in requests))
            self.assertFalse(any(r["mode"] == "on_request" for r in requests))
        finally:
            self.receiver.stop()
            release.set()
            with self.assertRaises(self.bleak_error):
                await asyncio.wait_for(task, 1)

    async def run_poll_cycles(self, cycles, read, *, before_cycle=None):
        self.configure_read()
        clock = [0]
        sleeps = []

        async def sleep(delay):
            sleeps.append(delay)
            if len(sleeps) > cycles:
                raise asyncio.CancelledError
            clock[0] += delay
            if before_cycle is not None:
                before_cycle(len(sleeps))

        self.receiver.async_read = AsyncMock(
            side_effect=lambda pid: read(pid, clock)
        )
        with (
            patch.object(self.api, "monotonic", side_effect=lambda: clock[0]),
            patch.object(self.api.asyncio, "sleep", side_effect=sleep),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await self.receiver._async_poll()
        return sleeps

    async def test_polling_runs_each_minute_without_read_duration_drift(self):
        reads = []

        def read(pid, clock):
            reads.append((clock[0], pid))
            clock[0] += 5

        sleeps = await self.run_poll_cycles(3, read)
        self.assertEqual(reads, [
            (60, 96), (65, 194), (70, 245), (75, 247), (80, 250),
            (120, 96), (125, 194), (130, 245), (135, 247), (140, 250),
            (180, 96), (185, 194), (190, 245), (195, 247), (200, 250),
        ])
        self.assertEqual(sleeps, [60, 35, 35, 35])

    async def test_slow_poll_round_does_not_burst_to_catch_up(self):
        reads = []

        def read(pid, clock):
            reads.append((clock[0], pid))
            clock[0] += 20

        sleeps = await self.run_poll_cycles(2, read)
        self.assertEqual(sleeps, [60, 60, 60])
        self.assertEqual(reads[:5], [
            (60, 96), (80, 194), (100, 245), (120, 247), (140, 250),
        ])
        self.assertEqual(reads[5:], [
            (220, 96), (240, 194), (260, 245), (280, 247), (300, 250),
        ])

    async def test_poll_backoff_is_per_pid_capped_and_resets_on_success(self):
        reads = []

        def read(pid, clock):
            reads.append((clock[0], pid))
            if pid == 96 and clock[0] < 1800:
                raise self.home_assistant_error("No fuel report")

        with self.assertLogs(
            "custom_components.bluefire.receiver", level="WARNING",
        ) as logs:
            await self.run_poll_cycles(31, read)
        self.assertEqual(
            [time for time, pid in reads if pid == 96],
            [60, 180, 420, 900, 1800, 1860],
        )
        for successful_pid in (194, 245, 247, 250):
            self.assertEqual(
                [time for time, pid in reads if pid == successful_pid],
                list(range(60, 1861, 60)),
            )
        self.assertEqual(self.receiver.health.counters["connection_errors"], 4)
        self.assertIn("retrying in 900 seconds", logs.output[-1])

    async def test_polling_skips_busy_read_and_retries_next_minute(self):
        reads = []
        waiter = asyncio.get_running_loop().create_future()

        def before_cycle(cycle):
            self.receiver._read_waiter = waiter if cycle == 1 else None

        await self.run_poll_cycles(
            2, lambda pid, clock: reads.append((clock[0], pid)),
            before_cycle=before_cycle,
        )
        waiter.cancel()
        self.assertEqual(reads, [
            (120, 96), (120, 194), (120, 245), (120, 247), (120, 250),
        ])

    async def test_polling_stops_if_connection_is_not_ready(self):
        for state in ("closed", "paused", "missing", "not_ready", "reconnect"):
            with self.subTest(state=state):
                self.configure_read()
                self.receiver._closed = state == "closed"
                self.receiver._paused = state == "paused"
                if state == "missing":
                    self.receiver._startup = None
                elif state == "not_ready":
                    self.receiver._startup.ready = False
                if state == "reconnect":
                    self.receiver._reconnect_event.set()
                self.receiver.async_read = AsyncMock()
                with patch.object(self.api.asyncio, "sleep", new=AsyncMock()):
                    await self.receiver._async_poll()
                self.receiver.async_read.assert_not_awaited()

    async def test_poll_task_starts_after_startup_and_is_cancelled_per_session(
        self,
    ):
        self.configure_startup_session()
        self.bridge.async_process_j1587.side_effect = None
        poll_started = asyncio.Event()
        poll_stopped = asyncio.Event()

        async def poll():
            self.assertTrue(self.receiver._startup.ready)
            poll_started.set()
            try:
                await asyncio.Future()
            finally:
                poll_stopped.set()

        self.receiver._async_poll = AsyncMock(side_effect=poll)
        for _ in range(2):
            self.client.is_connected = True
            poll_started.clear()
            poll_stopped.clear()
            task = asyncio.create_task(self.receiver._async_receive_session())
            await asyncio.wait_for(poll_started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(poll_stopped.is_set())
        self.assertEqual(self.receiver._async_poll.await_count, 2)
        self.assertEqual(self.client.disconnect.await_count, 2)

    async def test_poll_task_failure_is_not_silently_lost(self):
        self.configure_startup_session()
        self.bridge.async_process_j1587.side_effect = None
        self.receiver._async_poll = AsyncMock(
            side_effect=RuntimeError("poll worker failed")
        )
        with self.assertRaisesRegex(RuntimeError, "poll worker failed"):
            await asyncio.wait_for(self.receiver._async_receive_session(), 1)
        self.client.disconnect.assert_awaited_once()

    async def test_keepalive_and_polling_serialize_ble_writes(self):
        self.configure_startup_session()
        self.bridge.async_process_j1587.side_effect = None
        original_write = self.client.write_gatt_char.side_effect
        probe_started = asyncio.Event()
        release_probe = asyncio.Event()
        read_started = asyncio.Event()
        read_completed = asyncio.Event()
        active_writes = 0
        max_active_writes = 0

        async def write(characteristic, packet, *, response):
            nonlocal active_writes, max_active_writes
            active_writes += 1
            max_active_writes = max(max_active_writes, active_writes)
            try:
                body = packet[2:-1]
                if body == b"\x07" and self.receiver._startup.ready:
                    probe_started.set()
                    await release_probe.wait()
                await original_write(characteristic, packet, response=response)
                if body == bytes.fromhex("9b 00 00 60 01 01 00 00 00"):
                    self.receiver._notification_received(
                        None, self.packet(bytes.fromhex("9a 80 60 01 64"))
                    )
            finally:
                active_writes -= 1

        async def poll():
            await probe_started.wait()
            read_started.set()
            result = await self.receiver.async_read(96)
            self.assertEqual(result["reports"][0]["signals"][0]["value"], 50)
            read_completed.set()
            await asyncio.Future()

        self.client.write_gatt_char.side_effect = write
        self.receiver._async_poll = AsyncMock(side_effect=poll)
        with (
            patch(
                "custom_components.bluefire.startup.KEEPALIVE_INTERVAL", 0.01
            ),
            patch.object(self.api, "READ_WINDOW_SECONDS", 0.2),
            patch.object(
                self.receiver, "_receive_is_recent", return_value=False,
            ),
        ):
            task = asyncio.create_task(self.receiver.async_run())
            try:
                await asyncio.wait_for(read_started.wait(), 1)
                await asyncio.sleep(0)
                self.assertEqual(active_writes, 1)
                self.assertIsNotNone(self.receiver._read_waiter)
                self.assertFalse(any(
                    body[:4] == b"\x9b\x00\x00\x60" and body[4] == 1
                    for body in self.startup_bodies
                ))
                release_probe.set()
                await asyncio.wait_for(read_completed.wait(), 1)
                self.assertGreater(
                    self.receiver._startup.keepalive_responses, 0
                )
                self.assertEqual(max_active_writes, 1)
            finally:
                release_probe.set()
                self.receiver.stop()
                await asyncio.wait_for(task, 1)
        self.assertIsNone(self.receiver._read_waiter)
        self.assertIsNone(self.receiver._startup._response)

    async def test_automatic_poll_sends_reads_and_restores_passive_wire_modes(
        self,
    ):
        self.configure_startup_session()
        self.bridge.async_process_j1587.side_effect = None
        completed = asyncio.Event()
        original_write = self.client.write_gatt_char.side_effect
        report_bodies = {
            96: bytes.fromhex("9a 80 60 01 64"),
            194: bytes.fromhex("9a 80 c2 00"),
            245: bytes.fromhex("9a 80 f5 04 64 00 00 00"),
            247: bytes.fromhex("9a 80 f7 04 64 00 00 00"),
            250: bytes.fromhex("9a 80 fa 04 64 00 00 00"),
        }

        async def write(characteristic, packet, *, response):
            await original_write(characteristic, packet, response=response)
            body = packet[2:-1]
            if body[0] == 155 and body[4] == 1:
                pid = int.from_bytes(body[2:4], "big")
                if pid in report_bodies:
                    self.receiver._notification_received(
                        None, self.packet(report_bodies[pid])
                    )
            elif body == bytes.fromhex("9b 00 00 fa 00 02 03 e8 00"):
                if any(b[4] == 1 for b in self.startup_bodies if b[0] == 155):
                    completed.set()

        self.client.write_gatt_char.side_effect = write
        with (
            patch.object(self.api, "J1708_POLL_INTERVAL", 0.05),
            patch.object(self.api, "READ_WINDOW_SECONDS", 0.01),
        ):
            task = asyncio.create_task(self.receiver._async_receive_session())
            try:
                await asyncio.wait_for(completed.wait(), 1)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(self.startup_bodies[-10:], [
            b"\x9b\x00" + pid.to_bytes(2, "big") + mode
            for pid in (96, 194, 245, 247, 250)
            for mode in (
                b"\x01\x01\x00\x00\x00", b"\x00\x02\x03\xe8\x00",
            )
        ])
        reports = [
            call.args[0] for call in
            self.bridge.async_process_j1587.await_args_list
        ]
        self.assertTrue(any(
            r.pid == 96 and r.data == b"\x64" for r in reports
        ))
        self.assertTrue(any(r.pid == 194 and r.data == b"" for r in reports))
        for pid in (245, 247, 250):
            self.assertTrue(any(
                r.pid == pid and r.data == bytes.fromhex("64 00 00 00")
                for r in reports
            ))

    def configure_read(self):
        self.receiver.j1708_startup = True
        self.receiver.j1587_extended = True
        self.read_started = asyncio.Event()

        async def read(pid, *, restore=False, mid=0):
            if not restore:
                self.read_started.set()

        self.receiver._startup = SimpleNamespace(
            ready=True, async_read=AsyncMock(side_effect=read),
            disconnected=Mock(),
            diagnostics=Mock(return_value={"stage": "ready"}),
        )
        timer = patch.object(self.api, "READ_WINDOW_SECONDS", 0.02)
        timer.start()
        self.addCleanup(timer.stop)

    async def receive_read_body(self, body):
        self.receiver._notification_received(None, self.packet(body))
        chunk = self.receiver._queue.get_nowait()
        bodies = self.receiver._decoder.feed(chunk)
        self.receiver._record_stream_errors(recovered=bool(bodies))
        for received in bodies:
            await self.receiver._async_process_body(received)

    async def test_targeted_manual_read_filters_and_restores_wildcard(self):
        self.configure_read()
        self.receiver.bridge = MqttBridge(
            "coach", AsyncMock(), engine_profile="detroit_series_60_ddec_iv",
        )
        for pid, body in (
            (194, bytes.fromhex("c2 02 a8 21")),
            (243, b"\xf3\x06\x80MAKE*"),
            (439, bytes.fromhex("ff b7 02 20 03")),
            (174, bytes.fromhex("ae 02 40 01")),
        ):
            self.read_started.clear()
            task = asyncio.create_task(self.receiver.async_read(pid, mid=128))
            await self.read_started.wait()
            if pid != 243:
                await self.receive_read_body(b"\x9a\x82" + body)
            await self.receive_read_body(b"\x9a\x80" + body)
            result = await task
            report, = result["reports"]
            self.assertEqual(report["mid"], 128)
            self.receiver._startup.async_read.assert_any_await(pid, mid=128)
            self.receiver._startup.async_read.assert_awaited_with(
                pid, restore=True,
            )
            self.assertEqual(self.receiver._read_mid, 0)
            if pid == 194:
                match, = report["diagnostics"]["faults"][0][
                    "manufacturer_matches"
                ]
                self.assertEqual(match["code"], "46")
            elif pid == 243:
                self.assertEqual(report["identification"]["value"], "MAKE*")
            elif pid == 439:
                self.assertEqual(report["signals"][0]["value"], 100)
            else:
                self.assertFalse(report["value_decoded"])
                self.assertEqual(report["signals"], [])
                self.assertEqual(report["data"], "4001")

    async def test_wrong_source_does_not_satisfy_target_and_bad_mid_rejected(
        self,
    ):
        self.configure_read()
        for mid in (-1, 1, 127, 256, True, "128"):
            with self.assertRaisesRegex(self.home_assistant_error, "MID"):
                await self.receiver.async_read(96, mid=mid)
        task = asyncio.create_task(self.receiver.async_read(96, mid=128))
        await self.read_started.wait()
        await self.receive_read_body(
            bytes.fromhex("9a 82 60 01 64"),
        )
        with self.assertRaisesRegex(self.home_assistant_error, "MID 128"):
            await task
        self.receiver._startup.async_read.assert_awaited_with(96, restore=True)

    async def test_fuel_read_collects_sources_and_updates_existing_mqtt(self):
        self.configure_read()
        published = []

        async def publish(topic, payload, retain):
            if payload not in ("online", "offline"):
                published.append((topic, json.loads(payload)))

        self.receiver.bridge = MqttBridge("coach", publish)
        task = asyncio.create_task(self.receiver.async_read(96))
        await self.read_started.wait()
        for body in (
            "9a 80 60 01 64", "9a 82 60 01 96",
            "9a 80 60 01 78", "9a 83 60 01 ff",
            "9a 80 be 02 34 12",
        ):
            await self.receive_read_body(bytes.fromhex(body))
        result = await task
        self.assertEqual(result["pid"], 96)
        self.assertEqual(
            [(r["mid"], r["signals"][0]["value"])
             for r in result["reports"]],
            [(128, 60), (130, 75), (131, None)],
        )
        self.assertTrue(any(
            topic.endswith("/128/pid/96") and data["value"] == 60
            for topic, data in published
        ))
        self.receiver._startup.async_read.assert_awaited_with(96, restore=True)
        self.assertIsNone(self.receiver._read_waiter)

    async def test_128_byte_read_response_is_not_delayed_by_mqtt(self):
        self.configure_read()
        publishing = asyncio.Event()
        release = asyncio.Event()

        async def publish(_report):
            publishing.set()
            await release.wait()

        self.bridge.async_process_j1587.side_effect = publish
        read = asyncio.create_task(self.receiver.async_read(96))
        await self.read_started.wait()
        notification = self.packet(bytes.fromhex("9a 80 be 02 11 00")) * 11
        notification += self.packet(bytes.fromhex("9a 80 60 01 64"))
        notification += self.packet(bytes.fromhex("9a 80 60 01 66"))
        self.assertEqual(len(notification), 128)
        self.receiver._notification_received(None, notification)

        async def consume():
            chunk = self.receiver._queue.get_nowait()
            for body in self.receiver._decoder.feed(chunk):
                await self.receiver._async_process_body(body)

        consumer = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(publishing.wait(), 1)
            result = await asyncio.wait_for(read, 1)
            self.assertEqual(result["reports"][0]["signals"][0]["value"], 51)
            self.assertFalse(consumer.done())
            self.assertEqual(self.bridge.async_process_j1587.await_count, 1)
            self.receiver._startup.async_read.assert_awaited_with(
                96, restore=True,
            )
        finally:
            release.set()
            await asyncio.wait_for(consumer, 1)

    async def test_report_queued_before_read_is_not_a_fresh_response(self):
        self.configure_read()
        body = bytes.fromhex("9a 80 60 01 64")
        self.receiver._notification_received(None, self.packet(body))
        chunk = self.receiver._queue.get_nowait()
        read = asyncio.create_task(self.receiver.async_read(96))
        await self.read_started.wait()
        for queued_body in self.receiver._decoder.feed(chunk):
            await self.receiver._async_process_body(queued_body)
        with self.assertRaisesRegex(self.home_assistant_error, "No J1708 PID"):
            await read
        self.bridge.async_process_j1587.assert_awaited_once()

    async def test_read_recovers_truncated_report_after_128_byte_notification(
        self,
    ):
        self.configure_read()
        read = asyncio.create_task(self.receiver.async_read(96))
        await self.read_started.wait()
        rpm = self.packet(bytes.fromhex("9a 80 be 02 11 00"))
        damaged = self.packet(bytes.fromhex("9a 80 be 02 33 00"))
        first = rpm * 12 + rpm[:8]
        second = rpm[8:] + damaged[:6]
        second += self.packet(bytes.fromhex("9a 80 60 01 64"))
        second += self.packet(bytes.fromhex("9a 80 60 01 66"))
        self.assertEqual(len(first), 128)
        for notification in (first, second):
            self.receiver._notification_received(None, notification)
        result = await read
        self.assertEqual(result["reports"][0]["signals"][0]["value"], 51)
        self.bridge.async_process_j1587.assert_not_awaited()
        self.assertTrue(self.receiver._receive_is_recent())
        while not self.receiver._queue.empty():
            chunk = self.receiver._queue.get_nowait()
            bodies = self.receiver._decoder.feed(chunk)
            self.receiver._record_stream_errors(recovered=bool(bodies))
            for body in bodies:
                await self.receiver._async_process_body(body)
        self.assertEqual(self.bridge.async_process_j1587.await_count, 15)
        self.assertFalse(any(
            call.args[0].data == b"\x33\x00"
            for call in self.bridge.async_process_j1587.await_args_list
        ))
        self.assertEqual(self.receiver.health.counters["framing_errors"], 1)
        self.assertFalse(self.receiver._reconnect_event.is_set())

    async def test_queue_overflow_cannot_supply_a_successful_read_response(
        self,
    ):
        self.configure_read()
        self.receiver._queue = asyncio.Queue(maxsize=1)
        self.receiver._queue.put_nowait(b"pending")
        read = asyncio.create_task(self.receiver.async_read(96))
        await self.read_started.wait()
        with self.assertLogs(self.module_name, level="WARNING"):
            self.receiver._notification_received(
                None, self.packet(bytes.fromhex("9a 80 60 01 64")),
            )
        with self.assertRaisesRegex(self.home_assistant_error, "No J1708 PID"):
            await read
        self.assertTrue(self.receiver._overflow.is_set())
        self.bridge.async_process_j1587.assert_not_awaited()

    async def test_invalid_matching_read_report_is_logged_once_and_rejected(
        self,
    ):
        self.configure_read()
        read = asyncio.create_task(self.receiver.async_read(96))
        await self.read_started.wait()
        with self.assertLogs(self.module_name, level="WARNING") as logs:
            with self.assertRaises(self.api.ProtocolError):
                await self.receive_read_body(
                    bytes.fromhex("9a 80 60 02 64 00"),
                )
        with self.assertRaisesRegex(self.home_assistant_error, "No J1708 PID"):
            await read
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(self.receiver.health.counters["parse_errors"], 1)
        self.bridge.async_process_j1587.assert_not_awaited()

    async def test_diagnostic_read_distinguishes_faults_and_empty_report(self):
        self.configure_read()
        task = asyncio.create_task(self.receiver.async_read(194))
        await self.read_started.wait()
        await self.receive_read_body(
            bytes.fromhex("9a 80 c2 02 64 23")
        )
        await self.receive_read_body(
            bytes.fromhex("9a 82 c2 00")
        )
        result = await task
        engine, transmission = result["reports"]
        self.assertEqual(engine["diagnostics"]["faults"][0]["code"], 100)
        self.assertEqual(transmission["diagnostics"]["faults"], [])
        self.assertEqual(self.bridge.async_process_j1587.await_count, 2)
        self.receiver._startup.async_read.assert_awaited_with(
            194, restore=True
        )

    async def test_counter_reads_preserve_last_known_mqtt_on_unavailable(self):
        self.configure_read()
        published = []

        async def publish(topic, payload, retain):
            if payload not in ("online", "offline"):
                published.append((topic, json.loads(payload)))

        self.receiver.bridge = MqttBridge(
            "coach", publish, j1708_polling=True
        )
        for pid, unit, value in (
            (245, "km", 16.09344), (247, "h", 5), (250, "L", 47.317647),
        ):
            for data, expected in (
                (bytes.fromhex("64 00 00 00"), value), (b"\xff" * 4, None),
            ):
                self.read_started.clear()
                task = asyncio.create_task(self.receiver.async_read(pid))
                await self.read_started.wait()
                await self.receive_read_body(
                    bytes((154, 128, pid, 4)) + data
                )
                result = await task
                self.assertEqual(result["pid"], pid)
                self.assertEqual(
                    result["reports"][0]["signals"][0]["value"], expected
                )
                states = [
                    payload for topic, payload in published
                    if topic == f"vehicle/coach/j1587/128/pid/{pid}"
                ]
                self.assertEqual(states[-1]["value"], value)
                self.assertEqual(states[-1]["unit"], unit)
                self.assertEqual(states[-1]["value_basis"], "last_observed")
                self.assertEqual(len(states), 1)
            config, = [
                payload for topic, payload in published
                if topic == (
                    "homeassistant/sensor/"
                    f"bluefire_coach_j1587_128_{pid}/config"
                )
            ]
            self.assertEqual(config["state_class"], "total_increasing")
            self.assertNotIn("expire_after", config)
            self.assertNotIn("availability_topic", config)

    async def test_read_timeout_is_not_an_empty_or_cached_fault_list(self):
        self.configure_read()
        for pid in (96, 194, 245, 247, 250):
            with self.assertRaisesRegex(
                self.home_assistant_error, "No J1708 PID",
            ):
                await self.receiver.async_read(pid)
            self.receiver._startup.async_read.assert_awaited_with(
                pid, restore=True
            )
            self.assertIsNone(self.receiver._read_waiter)

    async def test_reads_require_ready_enabled_session_and_allowed_pid(self):
        with self.assertRaisesRegex(self.home_assistant_error, "Enable J1708"):
            await self.receiver.async_read(96)
        self.configure_read()
        for attribute in ("_closed", "_paused"):
            setattr(self.receiver, attribute, True)
            with self.assertRaises(self.home_assistant_error):
                await self.receiver.async_read(96)
            setattr(self.receiver, attribute, False)
        self.receiver._startup.ready = False
        with self.assertRaises(self.home_assistant_error):
            await self.receiver.async_read(96)
        self.receiver._startup.ready = True
        for pid in (195, True, "96"):
            with self.assertRaisesRegex(
                self.home_assistant_error, "Only supported J1708",
            ):
                await self.receiver.async_read(pid)
        self.receiver._startup.async_read.assert_not_awaited()

    async def test_concurrent_read_rejected_and_cancellation_restores(self):
        self.configure_read()
        task = asyncio.create_task(self.receiver.async_read(96))
        await self.read_started.wait()
        with self.assertRaisesRegex(self.home_assistant_error, "already"):
            await self.receiver.async_read(194)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.receiver._startup.async_read.assert_awaited_with(96, restore=True)
        self.assertIsNone(self.receiver._read_waiter)

    async def test_read_write_and_restore_failures_are_explicit(self):
        self.configure_read()
        self.receiver._startup.async_read.side_effect = [
            self.bleak_error("write failed"), None,
        ]
        with self.assertRaisesRegex(self.home_assistant_error, "write failed"):
            await self.receiver.async_read(96)
        self.receiver._startup.async_read.side_effect = [
            None, self.bleak_error("restore failed"),
        ]
        with self.assertRaisesRegex(
            self.home_assistant_error, "Unable to restore passive",
        ):
            await self.receiver.async_read(96)
        self.assertTrue(self.receiver._reconnect_event.is_set())
        self.assertIsNone(self.receiver._read_waiter)
        with self.assertRaisesRegex(self.home_assistant_error, "Enable J1708"):
            await self.receiver.async_read(96)

    async def test_disconnect_aborts_read_without_old_session_writer(self):
        self.configure_read()
        task = asyncio.create_task(self.receiver.async_read(194))
        await self.read_started.wait()
        self.receiver._startup.ready = False
        # Exercise the real session-finally disconnect path.
        self.client.services = []
        with self.assertRaises(self.home_assistant_error):
            await self.receiver._async_receive_session()
        with self.assertRaisesRegex(self.home_assistant_error, "disconnected"):
            await task
        self.receiver._startup.async_read.assert_awaited_once_with(194)
        self.assertIsNone(self.receiver._read_waiter)

    async def test_restore_failure_wakes_live_session_for_reconnection(self):
        self.configure_startup_session()
        ready = asyncio.Event()
        self.bridge.async_process_j1587.side_effect = lambda _: ready.set()
        task = asyncio.create_task(self.receiver._async_receive_session())
        await asyncio.wait_for(ready.wait(), 1)
        self.receiver._reconnect_event.set()
        with self.assertRaisesRegex(self.bleak_error, "restore failed"):
            await asyncio.wait_for(task, 1)
        self.assertFalse(self.receiver._startup.ready)
        self.client.disconnect.assert_awaited_once()

    def setUp(self):
        self.bridge = SimpleNamespace(
            report_received=Mock(),
            diagnostics=Mock(return_value={}),
            async_disconnected=AsyncMock(),
            async_process_pgn_report=AsyncMock(),
            async_process_j1587=AsyncMock(),
            async_process_obd_report=AsyncMock(),
        )
        self.bluetooth = SimpleNamespace(
            async_ble_device_from_address=Mock(return_value=object())
        )
        self.client = SimpleNamespace(
            services=[], disconnect=AsyncMock(), is_connected=False,
            start_notify=AsyncMock(), stop_notify=AsyncMock(),
            write_gatt_char=AsyncMock(),
        )
        self.connect = AsyncMock(return_value=self.client)
        self.home_assistant_error = type(
            "HomeAssistantError", (Exception,), {})
        self.bleak_error = type("BleakError", (Exception,), {})
        self.modules = patch.dict(sys.modules, {
            "homeassistant": module("homeassistant"),
            "homeassistant.components": module(
                "homeassistant.components", bluetooth=self.bluetooth
            ),
            "homeassistant.exceptions": module(
                "homeassistant.exceptions",
                HomeAssistantError=self.home_assistant_error,
            ),
            "bleak": module("bleak"),
            "bleak.exc": module("bleak.exc", BleakError=self.bleak_error),
            "bleak_retry_connector": module(
                "bleak_retry_connector",
                BleakClientWithServiceCache=object,
                establish_connection=self.connect,
            ),
        })
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.module_name = "custom_components.bluefire.receiver"
        sys.modules.pop(self.module_name, None)
        self.addCleanup(sys.modules.pop, self.module_name, None)
        self.api = importlib.import_module(self.module_name)
        self.receiver = self.api.BlueFireReceiver(
            object(), "AA:BB:CC:DD:EE:01", self.bridge,
            health=Health(),
        )

    @staticmethod
    def packet(body):
        total = sum(body)
        checksum = 255 if total == 0 else 255 - ((total - 1) % 255 + 1)
        high, low = divmod(len(body), 256)
        return bytes((high, low, high ^ low)) + body + bytes((checksum,))

    async def test_pgn_notification_is_parsed_and_forwarded(self):
        body = bytes.fromhex("97 00 f0 04 06 00 08 00 00 7d 40 1f ff ff ff")
        packet = self.packet(body)
        decoded = self.receiver._decoder.feed(packet[:6])
        self.assertEqual(decoded, ())
        decoded = self.receiver._decoder.feed(packet[6:])
        for message in decoded:
            await self.receiver._async_process_body(message)
        self.bridge.async_process_pgn_report.assert_awaited_once()
        report = self.bridge.async_process_pgn_report.await_args.args[0]
        self.assertEqual(report.pgn, 61444)
        self.assertEqual(report.data, bytes.fromhex("00 00 7d 40 1f ff ff ff"))
        self.assertEqual(self.receiver.health.counters["pgn_reports"], 1)
        self.assertIsNotNone(self.receiver.health.last_data)

    async def test_configured_j1587_format_and_obd_reports_route_separately(
            self):
        self.receiver.j1587_extended = True
        await self.receiver._async_process_body(
            bytes.fromhex("9a 80 be 02 34 12")
        )
        self.bridge.async_process_j1587.assert_awaited_once()
        self.assertEqual(
            self.bridge.async_process_j1587.await_args.args[0].pid, 190
        )
        await self.receiver._async_process_body(
            bytes.fromhex("ae 07 e8 01 00 0c 02 1f 40")
        )
        self.bridge.async_process_obd_report.assert_awaited_once()
        self.assertEqual(
            self.bridge.async_process_obd_report.await_args.args[0].pid, 12
        )

    async def test_j1587_requires_explicit_firmware_format(self):
        with self.assertRaisesRegex(
            self.api.ProtocolError, "Select a J1587 firmware format"
        ):
            await self.receiver._async_process_body(
                bytes.fromhex("9a 80 be 02 34 12")
            )
        self.bridge.async_process_j1587.assert_not_awaited()
        self.assertEqual(self.receiver.health.counters["parse_errors"], 1)
        self.assertEqual(self.receiver.health.counters["unknown_commands"], 0)

    async def test_controls_and_heartbeats_never_mark_telemetry_online(self):
        for command in (255, 42):
            await self.receiver._async_process_body(bytes((command,)))
        self.bridge.async_process_pgn_report.assert_not_awaited()
        self.bridge.async_process_j1587.assert_not_awaited()
        self.bridge.async_process_obd_report.assert_not_awaited()
        self.assertEqual(self.receiver.health.counters["heartbeats"], 1)
        self.assertEqual(self.receiver.health.counters["unknown_commands"], 1)

    async def test_malformed_j1587_values_are_counted_before_side_effects(
        self,
    ):
        cases = (
            ("9a 88 c2 01 00", "Truncated J1587 diagnostic entry"),
            ("9a 00 5c 01 00", "Expected a J1587 MID"),
            ("9a 80 c2 02 64 a3", "Missing J1587 diagnostic occurrence"),
            ("9a 80 5c 02 00 00", "fixed-width PID"),
            ("9a 80 f5 03 00 00 00", "value length does not match PID"),
        )
        for index, (body, error) in enumerate(cases, 1):
            with self.subTest(body=body):
                self.receiver.j1587_extended = True
                with (
                    self.assertLogs(self.module_name, "WARNING") as logs,
                    self.assertRaisesRegex(self.api.ProtocolError, error),
                ):
                    await self.receiver._async_process_body(
                        bytes.fromhex(body)
                    )
                self.assertIn(error, logs.output[0])
                self.assertEqual(
                    self.receiver.health.counters["parse_errors"], index
                )
                self.assertEqual(self.receiver.health.counters["packets"], 0)
                self.assertEqual(
                    self.receiver.health.counters["j1587_reports"], 0
                )
                self.assertIsNone(self.receiver.health.last_data)
                self.assertFalse(self.receiver._session_healthy)
                self.bridge.async_process_j1587.assert_not_awaited()

    async def test_valid_j1587_does_not_mask_bridge_failures(self):
        self.receiver.j1587_extended = True
        self.bridge.async_process_j1587.side_effect = ValueError(
            "publisher failure"
        )
        with self.assertRaisesRegex(ValueError, "publisher failure"):
            await self.receiver._async_process_body(
                bytes.fromhex("9a 80 5c 01 00")
            )
        self.assertEqual(self.receiver.health.counters["parse_errors"], 0)

    async def test_bad_j1587_reports_keep_live_session_and_read_open(self):
        self.configure_startup_session(report_on_start=False)
        messages = []
        received = asyncio.Event()

        async def publish(topic, payload, retain):
            messages.append((topic, payload, retain))
            if topic == "vehicle/coach/j1587/136/faults/194":
                received.set()

        self.receiver.bridge = MqttBridge("coach", publish)
        with (
            self.assertLogs(self.module_name, level="WARNING") as logs,
            patch.object(self.api, "READ_WINDOW_SECONDS", 0.1),
        ):
            task = asyncio.create_task(self.receiver.async_run())
            read = None
            try:
                async with asyncio.timeout(1):
                    while not (
                        self.receiver._startup and self.receiver._startup.ready
                    ):
                        await asyncio.sleep(0)
                read = asyncio.create_task(self.receiver.async_read(194))
                async with asyncio.timeout(1):
                    while self.receiver._read_waiter is None:
                        await asyncio.sleep(0)
                bad = (
                    bytes.fromhex("0005059a88c2010019")
                    + bytes.fromhex("0005059a005c010008")
                )
                self.receiver._notification_received(None, bad)
                async with asyncio.timeout(1):
                    while self.receiver.health.counters["parse_errors"] < 2:
                        await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertFalse(read.done())
                self.assertEqual(self.receiver._read_reports, {})
                self.assertIsNone(self.receiver.health.last_data)
                self.assertEqual(messages, [])
                self.receiver._notification_received(
                    None,
                    self.packet(bytes.fromhex("9a 80 5c 01 00"))
                    + bad
                    + self.packet(bytes.fromhex("9a 88 c2 02 64 23")),
                )
                await asyncio.wait_for(received.wait(), 1)
                result = await asyncio.wait_for(read, 1)
                self.assertEqual(result["reports"][0]["mid"], 136)
                self.assertEqual(
                    result["reports"][0]["diagnostics"]["fault_count"], 1
                )
                self.assertFalse(task.done())
                self.assertTrue(self.receiver._startup.ready)
                self.client.disconnect.assert_not_awaited()
                self.assertEqual(self.connect.await_count, 1)
                self.assertEqual(
                    self.receiver.health.counters["connection_errors"], 0
                )
                self.assertEqual(
                    self.receiver.health.counters["j1587_reports"], 2
                )
                self.assertEqual(
                    self.receiver.health.counters["parse_errors"], 4
                )
                self.assertEqual(
                    len([topic for topic, _, _ in messages
                         if topic.endswith("/faults/194")]), 1
                )
            finally:
                if read is not None and not read.done():
                    read.cancel()
                    await asyncio.gather(read, return_exceptions=True)
                self.receiver.stop()
                await asyncio.wait_for(task, 1)
        self.assertEqual(len(logs.output), 4)

    async def test_notification_callback_overflow_signals_reconnect(self):
        self.receiver._queue = __import__("asyncio").Queue(maxsize=1)
        self.receiver._queue.put_nowait(b"pending")
        self.receiver._notification_received(None, bytearray(b"next"))
        self.assertTrue(self.receiver._overflow.is_set())

    async def test_missing_device_fails_without_connection_attempt(self):
        self.bluetooth.async_ble_device_from_address.return_value = None
        with self.assertRaisesRegex(
            self.home_assistant_error, "not visible"
        ):
            await self.receiver._async_receive_session()
        self.connect.assert_not_awaited()

    async def test_unrecognized_service_is_rejected_and_disconnected(self):
        self.client.services = []
        with self.assertRaisesRegex(self.home_assistant_error, "service"):
            await self.receiver._async_receive_session()
        self.client.disconnect.assert_awaited_once()

    async def test_supported_notify_characteristics_are_selected(self):
        service = SimpleNamespace(
            uuid=self.api.EZ_SERVICE,
            characteristics=[
                SimpleNamespace(
                    uuid=self.api.EZ_RECEIVE, properties=["notify"]
                ),
                SimpleNamespace(
                    uuid=self.api.EZ_CLIENT_WRITE, properties=["write"]
                ),
            ],
        )
        self.client.services = [service]
        with self.assertRaises(self.bleak_error):
            await self.receiver._async_receive_session()
        self.client.start_notify.assert_awaited_once()
        self.client.stop_notify.assert_not_awaited()
        self.client.write_gatt_char.assert_not_awaited()

    async def test_indicate_characteristics_are_supported(self):
        service = SimpleNamespace(
            uuid=self.api.EZ_SERVICE,
            characteristics=[
                SimpleNamespace(
                    uuid=self.api.EZ_RECEIVE, properties=["indicate"]
                ),
            ],
        )
        self.client.services = [service]
        with self.assertRaises(self.bleak_error):
            await self.receiver._async_receive_session()
        self.client.start_notify.assert_awaited_once()

    async def test_session_consumes_ez_stream_and_cleans_up(self):
        body = bytes.fromhex("97 00 f0 04 06 00 08 00 00 7d 40 1f ff ff ff")
        characteristic = SimpleNamespace(
            uuid=self.api.EZ_RECEIVE, properties=["notify"]
        )
        self.client.services = [
            SimpleNamespace(
                uuid=self.api.EZ_SERVICE,
                characteristics=[characteristic],
            )
        ]
        self.client.is_connected = True
        self.bridge.async_process_pgn_report.side_effect = (
            lambda _report: setattr(self.client, "is_connected", False)
        )
        self.client.start_notify.side_effect = (
            lambda char, callback: callback(char, self.packet(body))
        )
        self.client.stop_notify.side_effect = self.bleak_error("stop failed")
        self.client.disconnect.side_effect = self.bleak_error(
            "disconnect failed"
        )
        with self.assertRaises(self.bleak_error):
            await self.receiver._async_receive_session()
        self.assertEqual(
            self.receiver.services,
            [{
                "uuid": self.api.EZ_SERVICE,
                "characteristics": [{
                    "uuid": self.api.EZ_RECEIVE,
                    "properties": ["notify"],
                }],
            }],
        )
        self.bridge.async_process_pgn_report.assert_awaited_once()
        self.client.stop_notify.assert_not_awaited()
        self.client.disconnect.assert_awaited_once()

    async def test_diagnostic_pause_closes_connection_without_offline_publish(
        self,
    ):
        ready = asyncio.Event()
        characteristic = SimpleNamespace(
            uuid=self.api.EZ_RECEIVE, properties=["notify"]
        )
        self.client.services = [
            SimpleNamespace(
                uuid=self.api.EZ_SERVICE,
                characteristics=[characteristic],
            )
        ]
        self.client.is_connected = True

        async def start_notify(*_args):
            ready.set()

        self.client.start_notify.side_effect = start_notify

        with patch(
            "custom_components.bluefire.receiver.asyncio.sleep",
            new=AsyncMock(),
        ):
            task = asyncio.create_task(self.receiver.async_run())
            await asyncio.wait_for(ready.wait(), 1)
            await self.receiver.async_pause()
            self.client.disconnect.assert_awaited_once()
            self.bridge.async_disconnected.assert_not_awaited()
            self.receiver.async_resume()
            self.receiver.stop()
            await asyncio.wait_for(task, 1)

    async def test_no_notify_characteristic_is_rejected(self):
        self.client.services = [
            SimpleNamespace(
                uuid=self.api.EZ_SERVICE,
                characteristics=[
                    SimpleNamespace(
                        uuid=self.api.EZ_RECEIVE, properties=["read"]
                    )
                ],
            )
        ]
        with self.assertRaisesRegex(self.home_assistant_error, "notification"):
            await self.receiver._async_receive_session()
        self.client.disconnect.assert_awaited_once()

    async def test_disabled_receiver_waits_until_resumed(self):
        await self.receiver.async_pause()
        session_started = asyncio.Event()

        async def session():
            session_started.set()
            await asyncio.Event().wait()

        self.receiver._async_receive_session = AsyncMock(side_effect=session)
        task = asyncio.create_task(self.receiver.async_run())
        try:
            await asyncio.sleep(0)
            self.receiver._async_receive_session.assert_not_awaited()
            self.receiver.async_resume()
            await asyncio.wait_for(session_started.wait(), 1)
            await self.receiver.async_pause()
            self.assertFalse(self.receiver.connected)
        finally:
            self.receiver.stop()
            await asyncio.wait_for(task, 1)

    async def test_pause_and_resume_interrupt_retry_backoff(self):
        sleeping = asyncio.Event()
        session_started = asyncio.Event()

        async def session():
            if self.receiver._async_receive_session.await_count == 1:
                raise self.bleak_error("unavailable")
            session_started.set()
            await asyncio.Event().wait()

        async def sleep(delay):
            sleeping.set()
            await asyncio.Event().wait()

        self.receiver._async_receive_session = AsyncMock(side_effect=session)
        with patch.object(self.api.asyncio, "sleep", side_effect=sleep):
            with self.assertLogs(
                "custom_components.bluefire.receiver", level="WARNING",
            ):
                task = asyncio.create_task(self.receiver.async_run())
                try:
                    await asyncio.wait_for(sleeping.wait(), 1)
                    await self.receiver.async_pause()
                    self.receiver.async_resume()
                    await asyncio.wait_for(session_started.wait(), 1)
                    self.assertEqual(
                        self.receiver._async_receive_session.await_count, 2,
                    )
                finally:
                    self.receiver.stop()
                    await asyncio.wait_for(task, 1)

    async def test_receiver_retries_failures_with_backoff(self):
        async def session():
            if self.receiver._async_receive_session.await_count == 1:
                raise self.api.ProtocolError("bad packet")
            self.receiver.stop()
            raise self.bleak_error("disconnected")

        self.receiver._async_receive_session = AsyncMock(side_effect=session)
        self.bridge.async_disconnected.side_effect = [
            RuntimeError("MQTT offline"), None,
        ]
        with patch(
            "custom_components.bluefire.receiver.asyncio.sleep",
            new=AsyncMock(),
        ) as sleep:
            await self.receiver.async_run()
        self.assertEqual(self.receiver._async_receive_session.await_count, 2)
        sleep.assert_awaited_once_with(self.api.RECONNECT_MIN)
        self.bridge.async_disconnected.assert_awaited()
        self.assertEqual(self.receiver.health.counters["framing_errors"], 1)
        self.assertEqual(self.receiver.health.counters["connection_errors"], 1)

    async def test_healthy_session_resets_backoff_after_startup_failures(self):
        async def session():
            attempt = self.receiver._async_receive_session.await_count
            self.receiver._session_healthy = attempt == 4
            if attempt == 6:
                self.receiver.stop()
            raise self.bleak_error("disconnected")

        self.receiver._async_receive_session = AsyncMock(side_effect=session)
        with patch.object(self.api.asyncio, "sleep", new=AsyncMock()) as sleep:
            await self.receiver.async_run()
        self.assertEqual(
            [call.args[0] for call in sleep.await_args_list], [2, 4, 8, 2, 4]
        )
        events = self.receiver.connection_diagnostics()["events"]
        self.assertEqual(events[-1]["event"], "disconnected")
        self.assertEqual(events[-1]["reason"], "disconnected")

    async def test_weeks_offline_preserve_retries_and_fast_recovery(self):
        clock = [100.0]
        delays = []

        async def session():
            attempt = self.receiver._async_receive_session.await_count
            if attempt == 4:
                self.receiver._connection_event("connected")
            if attempt == 6:
                self.receiver.stop()
            raise self.bleak_error("unavailable")

        async def sleep(delay):
            delays.append(delay)
            clock[0] += delay
            if len(delays) <= 3:
                clock[0] += 7 * 24 * 60 * 60

        self.receiver._async_receive_session = AsyncMock(side_effect=session)
        with (
            patch.object(self.api, "monotonic", side_effect=lambda: clock[0]),
            patch.object(self.api.asyncio, "sleep", side_effect=sleep),
            self.assertLogs(self.module_name, level="WARNING"),
        ):
            await self.receiver.async_run()
        self.assertEqual(delays, [2, 4, 8, 2, 2])
        self.assertGreater(clock[0], 21 * 24 * 60 * 60)

    async def test_offline_backoff_is_capped_and_fresh_advertisement_wakes_it(
        self,
    ):
        clock = [100.0]
        waiting = asyncio.Event()
        delays = []

        async def session():
            if self.receiver._async_receive_session.await_count == 7:
                self.receiver.stop()
            raise self.bleak_error("unavailable")

        async def sleep(delay):
            delays.append(delay)
            clock[0] += 1 if len(delays) == 6 else delay
            if len(delays) == 6:
                waiting.set()
                await asyncio.Future()

        self.receiver._async_receive_session = AsyncMock(side_effect=session)
        with (
            patch.object(self.api, "monotonic", side_effect=lambda: clock[0]),
            patch.object(self.api.asyncio, "sleep", side_effect=sleep),
            self.assertLogs(self.module_name, level="WARNING"),
        ):
            task = asyncio.create_task(self.receiver.async_run())
            try:
                await asyncio.wait_for(waiting.wait(), 1)
                self.receiver.async_advertisement()
                await asyncio.wait_for(task, 1)
            finally:
                self.receiver.stop()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(delays, [2, 4, 8, 16, 32, 60, 1])
        self.assertIn("retry_woken", [
            item["event"] for item in self.receiver._connection_events
        ])

    async def test_advertisements_respect_pause_stop_and_minimum_retry_gap(
        self,
    ):
        self.receiver._retry_started = 100
        task = asyncio.create_task(asyncio.Event().wait())
        self.receiver._retry_task = task
        try:
            with patch.object(self.api, "monotonic", return_value=101):
                self.receiver.async_advertisement()
                self.assertEqual(task.cancelling(), 0)
                self.assertTrue(self.receiver._retry_advertisement.is_set())
                self.receiver._retry_advertisement.clear()
            with patch.object(self.api, "monotonic", return_value=102):
                self.receiver._paused = True
                self.receiver.async_advertisement()
                self.assertEqual(task.cancelling(), 0)
                self.assertFalse(self.receiver._retry_advertisement.is_set())
                self.receiver._paused = False
                self.receiver._closed = True
                self.receiver.async_advertisement()
                self.assertEqual(task.cancelling(), 0)
                self.assertFalse(self.receiver._retry_advertisement.is_set())
                self.receiver._closed = False
                self.receiver.async_advertisement()
                self.assertTrue(self.receiver._retry_advertisement.is_set())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.receiver._retry_task = None
        self.receiver.async_advertisement()

    async def test_cleanup_time_counts_toward_two_second_retry_budget(self):
        clock = [100.0]

        async def session():
            if self.receiver._async_receive_session.await_count == 2:
                self.receiver.stop()
            self.receiver._recovery_started = clock[0]
            clock[0] += 0.6
            raise self.bleak_error("link lost")

        async def offline():
            clock[0] += 0.4

        self.receiver._async_receive_session = AsyncMock(side_effect=session)
        self.bridge.async_disconnected.side_effect = offline
        with (
            patch.object(self.api, "monotonic", side_effect=lambda: clock[0]),
            patch.object(self.api.asyncio, "sleep", new=AsyncMock()) as sleep,
            self.assertLogs(self.module_name, level="WARNING"),
        ):
            await self.receiver.async_run()
        sleep.assert_awaited_once_with(1)

    async def test_stalled_offline_publish_does_not_block_reconnect(self):
        async def session():
            if self.receiver._async_receive_session.await_count == 2:
                self.receiver.stop()
            raise self.bleak_error("link lost")

        async def offline():
            await asyncio.Future()

        self.receiver._async_receive_session = AsyncMock(side_effect=session)
        self.bridge.async_disconnected.side_effect = offline
        with (
            patch.object(self.api, "MQTT_DISCONNECT_TIMEOUT", 0.01),
            patch.object(self.api.asyncio, "sleep", new=AsyncMock()),
            self.assertLogs(self.module_name, level="WARNING"),
        ):
            await asyncio.wait_for(self.receiver.async_run(), 0.5)
        self.assertEqual(self.receiver._async_receive_session.await_count, 2)
        self.assertEqual(self.receiver.health.counters["mqtt_errors"], 2)

    async def test_advertisement_cannot_delay_an_already_fast_retry(self):
        clock = [100.0]
        waiting = asyncio.Event()
        delays = []
        attempts = []

        async def session():
            attempts.append(clock[0])
            if len(attempts) == 2:
                self.receiver.stop()
            self.receiver._recovery_started = clock[0]
            clock[0] += 1
            raise self.bleak_error("link lost")

        async def sleep(delay):
            delays.append(delay)
            if len(delays) == 1:
                clock[0] += 0.25
                waiting.set()
                await asyncio.Future()
            clock[0] += delay

        self.receiver._async_receive_session = AsyncMock(side_effect=session)
        with (
            patch.object(self.api, "monotonic", side_effect=lambda: clock[0]),
            patch.object(self.api.asyncio, "sleep", side_effect=sleep),
            self.assertLogs(self.module_name, level="WARNING"),
        ):
            task = asyncio.create_task(self.receiver.async_run())
            try:
                await asyncio.wait_for(waiting.wait(), 1)
                self.receiver.async_advertisement()
                await asyncio.wait_for(task, 1)
            finally:
                self.receiver.stop()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(delays, [1, 0.75])
        self.assertEqual(attempts, [100, 102])

    async def test_link_loss_aborts_write_and_ignores_old_callbacks(
        self,
    ):
        self.configure_startup_session()
        self.receiver._connection_event("connecting")
        writing = asyncio.Event()
        states = []
        self.receiver.health.add_listener(
            lambda: states.append(self.receiver.connected)
        )

        async def write(*_args, **_kwargs):
            writing.set()
            await asyncio.Future()

        self.client.write_gatt_char.side_effect = write
        task = asyncio.create_task(self.receiver._async_receive_session())
        try:
            await asyncio.wait_for(writing.wait(), 1)
            self.assertEqual(states, [True])
            callback = self.connect.await_args.kwargs["disconnected_callback"]
            callback(SimpleNamespace(is_connected=False))
            self.receiver.async_advertisement()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            callback(self.client)
            self.assertFalse(self.receiver.connected)
            self.assertFalse(states[-1])
            with self.assertRaisesRegex(
                self.bleak_error, "Bluetooth connection lost",
            ):
                await asyncio.wait_for(task, 0.2)
            self.assertFalse(self.receiver.connected)
            self.client.stop_notify.assert_not_awaited()
            self.assertEqual(self.receiver._startup.stage, "failed")
            self.assertEqual(self.receiver._startup.error,
                             "BlueFire Bluetooth connection lost")
            history = self.receiver.connection_diagnostics()[
                "connection_history"
            ][0]
            self.assertEqual(history["reason"],
                             "BlueFire Bluetooth connection lost")
            self.assertEqual(history["context"]["last_write"]["status"],
                             "pending")
            writes = [
                operation for operation in self.receiver._gatt_operations
                if operation["operation"] == "write"
            ]
            self.assertEqual(writes[-1]["status"], "cancelled")
            received = self.client.start_notify.await_args.args[1]
            before = dict(self.receiver.health.counters)
            received(None, self.packet(b"\xff"))
            self.assertEqual(self.receiver.health.counters, before)
            self.assertEqual(self.receiver._queue.qsize(), 0)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_link_loss_interrupts_pending_mqtt_publication(self):
        self.configure_startup_session()
        publishing = asyncio.Event()

        async def publish(_report):
            publishing.set()
            await asyncio.Future()

        self.bridge.async_process_j1587.side_effect = publish
        task = asyncio.create_task(self.receiver._async_receive_session())
        try:
            await asyncio.wait_for(publishing.wait(), 1)
            disconnected = self.connect.await_args.kwargs[
                "disconnected_callback"
            ]
            disconnected(self.client)
            with self.assertRaisesRegex(
                self.bleak_error, "Bluetooth connection lost",
            ):
                await asyncio.wait_for(task, 0.2)
            self.assertEqual(self.receiver._publishing["publish_status"],
                             "failed")
            self.assertFalse(self.receiver.connected)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_progressing_startup_has_a_total_deadline(self):
        self.configure_startup_session()
        write = self.client.write_gatt_char.side_effect

        async def slow_write(*args, **kwargs):
            await write(*args, **kwargs)
            self.receiver._notification_received(None, self.packet(b"\xff"))
            await asyncio.sleep(0.005)

        self.client.write_gatt_char.side_effect = slow_write
        with (
            patch.object(self.api, "STARTUP_TIMEOUT", 0.05),
            self.assertRaisesRegex(
                self.home_assistant_error, "exceeded total deadline",
            ),
        ):
            await asyncio.wait_for(
                self.receiver._async_receive_session(), 0.5,
            )
        self.assertGreater(self.client.write_gatt_char.await_count, 1)
        self.assertEqual(self.receiver._startup.stage, "failed")
        self.client.disconnect.assert_awaited_once()

    async def test_malformed_frame_increments_framing_error_once(self):
        characteristic = SimpleNamespace(
            uuid=self.api.EZ_RECEIVE, properties=["notify"]
        )
        self.client.services = [
            SimpleNamespace(
                uuid=self.api.EZ_SERVICE,
                characteristics=[characteristic],
            )
        ]
        self.client.is_connected = True
        malformed = bytearray(self.packet(b"\xff"))
        malformed[2] ^= 1
        self.client.start_notify.side_effect = (
            lambda char, callback: callback(char, malformed)
        )
        cleanup_snapshots = []

        async def disconnect():
            cleanup_snapshots.append(self.receiver.connection_diagnostics())

        self.client.disconnect.side_effect = disconnect

        async def stop_after_failure(_delay):
            self.receiver.stop()

        with patch(
            "custom_components.bluefire.receiver.asyncio.sleep",
            new=AsyncMock(side_effect=stop_after_failure),
        ), patch.object(
            self.api, "RECEIVE_ERROR_LIMIT", 1,
        ):
            await self.receiver.async_run()

        self.assertEqual(self.receiver.health.counters["framing_errors"], 1)
        history = self.receiver.connection_diagnostics()["connection_history"]
        self.assertEqual(len(history), 1)
        record = history[0]
        self.assertIn("Too many malformed", record["reason"])
        self.assertIsNotNone(record["connected_at"])
        self.assertIsNotNone(record["ended_at"])
        self.assertIsNone(record["ready_at"])
        self.assertEqual(record["context"]["exception_type"], "BleakError")
        self.assertEqual(record["context"]["counters"]["framing_errors"], 1)
        cleanup_record = cleanup_snapshots[0]["connection_history"][0]
        self.assertEqual(cleanup_record["reason"], record["reason"])
        self.assertEqual(
            cleanup_record["context"]["exception_type"], "BleakError"
        )
        self.assertIsNotNone(cleanup_record["ended_at"])
        self.assertEqual(
            record["context"]["recent_notifications"][0]["hex"],
            malformed.hex(),
        )

    async def test_history_retains_last_ten_attempts_with_separate_counters(
        self,
    ):
        async def session():
            self.receiver.health.count("notifications")
            if self.receiver._async_receive_session.await_count == 12:
                self.receiver.stop()
            raise self.bleak_error("link lost")

        self.receiver._async_receive_session = AsyncMock(side_effect=session)
        with patch.object(self.api.asyncio, "sleep", new=AsyncMock()):
            await self.receiver.async_run()
        history = self.receiver.connection_diagnostics()["connection_history"]
        self.assertEqual(len(history), 10)
        self.assertEqual([item["attempt"] for item in history],
                         list(range(3, 13)))
        self.assertEqual(history[0]["retry_delay_s"], 8)
        self.assertIsNone(history[-1]["retry_delay_s"])
        for record in history:
            self.assertEqual(record["end_event"], "disconnected")
            self.assertEqual(record["reason"], "link lost")
            self.assertEqual(record["context"]["counters"]["notifications"], 1)
            self.assertEqual(
                record["context"]["counters"]["connection_errors"], 1
            )
            self.assertIsNone(record["connected_at"])
            self.assertEqual(
                record["context"]["exception_type"], "BleakError"
            )

    def test_notification_history_is_bounded_and_excludes_authentication(self):
        self.receiver._connection_event("connecting")
        self.receiver._startup = SimpleNamespace(ready=False)
        self.receiver._notification_received(None, b"authentication")
        self.assertEqual(len(self.receiver._recent_notifications), 0)
        self.receiver._startup = None
        characteristic = SimpleNamespace(uuid=self.api.EZ_RECEIVE, handle=16)
        for value in range(12):
            self.receiver._notification_received(
                characteristic, bytes((value,)) * 600
            )
        self.receiver._connection_event("disconnected", "test")
        record = self.receiver.connection_diagnostics()[
            "connection_history"
        ][0]
        notifications = record["context"]["recent_notifications"]
        self.assertEqual(len(notifications), 10)
        self.assertEqual(notifications[0]["hex"], (b"\x02" * 512).hex())
        self.assertTrue(notifications[0]["truncated"])
        self.assertEqual(notifications[0]["length"], 600)
        self.assertEqual(notifications[0]["characteristic"],
                         self.api.EZ_RECEIVE)
        self.assertEqual(notifications[0]["handle"], 16)
        notifications[0]["hex"] = "changed by caller"
        self.receiver._connection_event("connecting")
        self.receiver._connection_event("disconnected", "another test")
        history = self.receiver.connection_diagnostics()["connection_history"]
        self.assertEqual(history[0]["context"]["recent_notifications"][0][
            "hex"
        ], (b"\x02" * 512).hex())
        self.assertEqual(history[1]["context"]["recent_notifications"], [])

    def test_disconnect_context_records_queue_fragments_and_bluetooth(self):
        self.receiver._connection_event("connecting")
        self.receiver._decoder.feed(b"\x00")
        self.receiver._control_decoder.feed(b"\x00\x01")
        self.receiver._queue = asyncio.Queue(maxsize=1)
        self.receiver._queue.put_nowait(b"queued")
        self.receiver._overflow.set()
        self.receiver.health.advertisement(-76, "scanner")
        self.receiver.health.data_seen()
        self.receiver._last_write = {
            "time": "write time", "command": 7, "length": 4,
        }
        self.receiver._connection_event("disconnected", "stream failed")
        context = self.receiver.connection_diagnostics()[
            "connection_history"
        ][0]["context"]
        self.assertEqual(context["pending_bytes"], 1)
        self.assertEqual(context["control_pending_bytes"], 2)
        self.assertEqual(context["queue_depth"], 1)
        self.assertEqual(context["queue_capacity"], 1)
        self.assertTrue(context["queue_overflow"])
        self.assertEqual(context["bluetooth"]["rssi"], -76)
        self.assertEqual(context["bluetooth"]["source"], "scanner")
        self.assertIsNotNone(context["bluetooth"]["last_advertisement"])
        self.assertIsNotNone(context["last_data"])
        self.assertEqual(context["last_write"]["command"], 7)
        self.assertGreaterEqual(context["duration_s"], 0)

    def test_connection_history_without_health(self):
        self.receiver.health = None
        self.receiver._connection_event("connecting")
        self.receiver._connection_event("disconnected", "test")
        context = self.receiver.connection_diagnostics()[
            "connection_history"
        ][0]["context"]
        self.assertIsNone(context["bluetooth"])
        self.assertIsNone(context["last_data"])
        self.assertEqual(context["counters"], {})

    async def test_isolated_corruption_recovers_without_reconnecting(self):
        characteristic = SimpleNamespace(
            uuid=self.api.EZ_RECEIVE, properties=["notify"]
        )
        self.client.services = [SimpleNamespace(
            uuid=self.api.EZ_SERVICE, characteristics=[characteristic],
        )]
        self.client.is_connected = True
        self.receiver.j1587_extended = True
        report = self.packet(bytes.fromhex("9a 80 be 02 a0 0f"))
        chunk = report + b"\x00\x05\x05" + report + self.packet(b"\xff")
        self.client.start_notify.side_effect = (
            lambda char, callback: callback(char, chunk)
        )
        received = asyncio.Event()

        async def publish(_report):
            received.set()

        self.bridge.async_process_j1587.side_effect = publish
        task = asyncio.create_task(self.receiver.async_run())
        try:
            await asyncio.wait_for(received.wait(), 1)
            self.assertFalse(task.done())
            self.client.disconnect.assert_not_awaited()
            self.assertEqual(self.connect.await_count, 1)
            self.assertEqual(self.receiver.health.counters["framing_errors"],
                             1)
            self.assertEqual(
                self.receiver.health.counters["connection_errors"], 0
            )
            stream = self.receiver.connection_diagnostics()["receive_stream"]
            self.assertEqual(stream["resynchronizations"], 1)
            self.assertFalse(stream["resynchronizing"])
            self.assertTrue(self.receiver._receive_is_recent())
        finally:
            self.receiver.stop()
            await asyncio.wait_for(task, 1)

    def test_corruption_budget_is_bounded_and_old_errors_expire(self):
        chunk = b"\x7f\x00\x00" + self.packet(b"\xff") * 2
        with patch.object(self.api, "monotonic", return_value=0):
            for _ in range(9):
                self.receiver._decoder.feed(chunk)
                self.receiver._record_stream_errors()
            self.assertEqual(self.receiver.health.counters["framing_errors"],
                             9)
            self.receiver._decoder.feed(chunk)
            with self.assertRaisesRegex(self.bleak_error, "10 in 10 seconds"):
                self.receiver._record_stream_errors()
        with patch.object(self.api, "monotonic", return_value=11):
            self.receiver._decoder.feed(chunk)
            self.receiver._record_stream_errors()
            stream = self.receiver.connection_diagnostics()["receive_stream"]
            self.assertEqual(stream["recent_framing_errors"], 1)

    def test_recovered_traffic_does_not_exhaust_corruption_budget(self):
        report = self.packet(bytes.fromhex("9a 80 be 02 a0 0f"))
        chunk = b"\x7f\x00\x00" + report * 2
        with patch.object(self.api, "monotonic", return_value=0):
            for _ in range(self.api.RECEIVE_ERROR_LIMIT * 2):
                bodies = self.receiver._decoder.feed(chunk)
                self.assertEqual(len(bodies), 2)
                self.receiver._record_stream_errors(recovered=bool(bodies))
        self.assertEqual(
            self.receiver.health.counters["framing_errors"], 20
        )
        self.assertEqual(
            self.receiver.connection_diagnostics()[
                "receive_stream"
            ]["recent_framing_errors"], 0,
        )

    def test_clean_recovery_clears_previous_corruption_budget(self):
        self.receiver._decoder.feed(b"\x7f\x00\x00")
        self.receiver._record_stream_errors()
        bodies = self.receiver._decoder.feed(self.packet(b"\xff") * 2)
        self.receiver._record_stream_errors(recovered=bool(bodies))
        self.assertEqual(len(bodies), 2)
        self.assertEqual(list(self.receiver._framing_error_times), [])

    def test_startup_corruption_uses_the_same_bounded_recovery(self):
        self.receiver._startup = SimpleNamespace(ready=False)
        self.receiver._decoder.feed(b"\x7f\x00\x00")
        self.receiver._record_stream_errors()
        self.assertEqual(self.receiver.health.counters["framing_errors"], 1)
        self.assertTrue(self.receiver._decoder.resynchronizing)
        for _ in range(self.api.RECEIVE_ERROR_LIMIT - 2):
            self.receiver._decoder.feed(self.packet(b"\xff") * 2)
            self.receiver._decoder.feed(b"\x7f\x00\x00")
            self.receiver._record_stream_errors()
        self.receiver._decoder.feed(self.packet(b"\xff") * 2)
        self.receiver._decoder.feed(b"\x7f\x00\x00")
        with self.assertRaisesRegex(self.bleak_error, "Too many malformed"):
            self.receiver._record_stream_errors()

    async def test_persistent_corruption_without_valid_packets_times_out(self):
        characteristic = SimpleNamespace(
            uuid=self.api.EZ_RECEIVE, properties=["notify"]
        )
        self.client.services = [SimpleNamespace(
            uuid=self.api.EZ_SERVICE, characteristics=[characteristic],
        )]
        self.client.is_connected = True
        self.client.start_notify.side_effect = (
            lambda char, callback: callback(char, bytes(128))
        )
        with patch.object(self.api, "RECEIVE_SILENCE_TIMEOUT", 0.01):
            with self.assertRaisesRegex(
                self.bleak_error, "No valid BlueFire receive packets"
            ):
                await asyncio.wait_for(
                    self.receiver._async_receive_session(), 2
                )
        self.client.disconnect.assert_awaited_once()
        self.assertIsNone(self.receiver._last_valid_packet)
        self.assertEqual(self.receiver.health.counters["framing_errors"], 1)

    def test_receive_activity_requires_valid_packets_and_expires(self):
        with patch.object(self.api, "monotonic", return_value=0):
            self.receiver._notification_received(None, bytes(128))
            self.assertFalse(self.receiver._receive_is_recent())
            self.receiver._notification_received(
                None, self.packet(b"\xff") * 2
            )
            self.assertTrue(self.receiver._receive_is_recent())
        with patch.object(self.api, "monotonic", return_value=30):
            self.assertFalse(self.receiver._receive_is_recent())

    async def test_connection_timeout_has_a_reason_and_retains_retries(self):
        async def connect(*_args, **_kwargs):
            await asyncio.Future()

        self.connect.side_effect = connect
        with (
            patch.object(self.api, "CONNECTION_TIMEOUT", 0.01),
            patch.object(
                self.api.asyncio, "sleep", new=AsyncMock(
                    side_effect=lambda _: self.receiver.stop()
                ),
            ) as sleep,
            self.assertLogs(self.module_name, level="WARNING") as logs,
        ):
            await asyncio.wait_for(self.receiver.async_run(), 1)
        history = self.receiver.connection_diagnostics()["connection_history"]
        reason = (
            "BlueFire Bluetooth connection timed out (limit: 0.01 seconds)"
        )
        self.assertEqual(history[0]["reason"], reason)
        self.assertEqual(history[0]["context"]["exception_message"], reason)
        self.assertEqual(
            history[0]["context"]["exception_type"], "TimeoutError"
        )
        self.assertEqual(
            history[0]["context"]["exception_chain"][0],
            {"type": "TimeoutError", "message": reason},
        )
        self.assertEqual(history[0]["retry_delay_s"], self.api.RECONNECT_MIN)
        self.assertEqual(self.receiver.health.counters["connection_errors"], 1)
        self.assertIn(reason, logs.output[0])
        sleep.assert_awaited_once_with(self.api.RECONNECT_MIN)
        self.client.start_notify.assert_not_awaited()

    async def test_connected_session_is_not_limited_by_connect_timeout(self):
        characteristic = SimpleNamespace(
            uuid=self.api.EZ_RECEIVE, properties=["notify"]
        )
        self.client.services = [
            SimpleNamespace(
                uuid=self.api.EZ_SERVICE,
                characteristics=[characteristic],
            )
        ]
        self.client.is_connected = True
        with patch.object(self.api, "CONNECTION_TIMEOUT", 0.01):
            task = asyncio.create_task(self.receiver._async_receive_session())
            await asyncio.sleep(0.05)
            self.assertFalse(task.done())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.client.disconnect.assert_awaited_once()

    async def test_stop_interrupts_idle_session_and_disconnects(self):
        ready = asyncio.Event()
        characteristic = SimpleNamespace(
            uuid=self.api.EZ_RECEIVE, properties=["notify"]
        )
        self.client.services = [
            SimpleNamespace(
                uuid=self.api.EZ_SERVICE,
                characteristics=[characteristic],
            )
        ]
        self.client.is_connected = True

        async def start_notify(*_args):
            ready.set()

        self.client.start_notify.side_effect = start_notify
        task = asyncio.create_task(self.receiver.async_run())
        await asyncio.wait_for(ready.wait(), 1)
        self.receiver.stop()
        await asyncio.wait_for(task, 1)
        self.client.disconnect.assert_awaited_once()

    async def test_receiver_stops_cleanly_after_session_returns(self):
        async def session():
            self.receiver.stop()

        self.receiver._async_receive_session = AsyncMock(side_effect=session)
        await self.receiver.async_run()
        self.bridge.async_disconnected.assert_awaited_once()

    async def test_receiver_propagates_cancellation_after_cleanup(self):
        self.receiver._async_receive_session = AsyncMock(
            side_effect=asyncio.CancelledError
        )
        with self.assertRaises(asyncio.CancelledError):
            await self.receiver.async_run()
        self.bridge.async_disconnected.assert_awaited_once()

    def configure_startup_session(
        self, overrides=None, *, report_on_start=True,
        report_body=bytes.fromhex("9a 80 be 02 a0 0f"),
    ):
        self.receiver.j1708_startup = True
        self.receiver.j1587_extended = True
        self.bluetooth.async_ble_device_from_address.return_value = (
            SimpleNamespace(name="BlueFire EZ")
        )
        self.client.is_connected = True
        self.write_characteristic = SimpleNamespace(
            uuid=self.api.EZ_CLIENT_WRITE, properties=["write", "indicate"]
        )
        self.client.services = [SimpleNamespace(
            uuid=self.api.EZ_SERVICE,
            characteristics=[
                self.write_characteristic,
                SimpleNamespace(
                    uuid=self.api.EZ_RECEIVE, properties=["notify"]
                ),
            ],
        )]
        self.startup_bodies = []
        responses = {
            0: bytes((3, 23, 4, 1, 0)) + bytes(16),
            9: b"\x01", 130: b"\x01", 171: b"\x01",
            206: bytes(15), 7: b"\x01", 8: b"",
        }
        responses.update(overrides or {})

        async def subscribe(characteristic, callback):
            if characteristic.uuid == self.api.EZ_RECEIVE:
                callback(characteristic, self.packet(b"\xff"))
                callback(
                    characteristic,
                    self.packet(report_body),
                )

        async def write(characteristic, packet, *, response):
            self.assertIs(characteristic, self.write_characteristic)
            self.assertIs(response, True)
            self.assertEqual(sum(packet) % 255, 0)
            self.assertLessEqual(len(packet), 20)
            body = packet[2:-1]
            self.startup_bodies.append(body)
            data = responses.get(body[0])
            if body[0] == 153:
                data = body[1:]
            if data is not None:
                reply = self.packet(bytes((body[0],)) + data)
                if body == b"\x99\x01" and report_on_start:
                    reply += self.packet(report_body)
                self.receiver._notification_received(None, reply)

        self.client.start_notify.side_effect = subscribe
        self.client.write_gatt_char.side_effect = write
        self.bridge.async_process_j1587.side_effect = (
            lambda _: setattr(self.client, "is_connected", False)
        )

    async def test_live_startup_routes_only_authenticated_j1708_reports(self):
        self.configure_startup_session()
        for _ in range(2):
            self.client.is_connected = True
            with self.assertRaises(self.bleak_error):
                await asyncio.wait_for(
                    self.receiver._async_receive_session(), 2
                )
            diagnostics = self.receiver.startup_diagnostics()
            self.assertEqual(diagnostics["stage"], "disconnected")
            self.assertEqual(diagnostics["firmware"], [3, 23, 0])
            self.assertEqual(diagnostics["subscriptions_sent"], len(ENTITIES))
            self.assertEqual(diagnostics["discarded_reports"], 1)
        self.assertEqual(self.bridge.async_process_j1587.await_count, 2)
        self.assertEqual(self.startup_bodies.count(b"\x00"), 2)
        self.assertEqual(self.startup_bodies.count(b"\x99\x01"), 2)
        for pid in (234, 237, 243):
            self.assertEqual(self.startup_bodies.count(
                b"\x9b\x00" + pid.to_bytes(2, "big")
                + b"\x01\x01\x00\x00\x00"
            ), 0)
        self.assertEqual(self.client.disconnect.await_count, 2)
        self.assertEqual(self.receiver._decoder.pending_bytes, 0)

    async def test_startup_recovers_initial_fragment_and_negotiation_noise(
        self,
    ):
        for command in (None, 0, 9, 130, 153):
            with self.subTest(command=command):
                self.configure_startup_session()
                original_subscribe = self.client.start_notify.side_effect
                original_write = self.client.write_gatt_char.side_effect
                errors_before = self.receiver.health.counters["framing_errors"]
                injected = False

                def noise():
                    nonlocal injected
                    injected = True
                    self.receiver._notification_received(
                        None, b"\x7f\x00\x00" + self.packet(b"\xff") * 2
                    )

                async def subscribe(characteristic, callback):
                    if command is None and not injected:
                        noise()
                    await original_subscribe(characteristic, callback)

                async def write(characteristic, packet, *, response):
                    if command == packet[2] and not injected:
                        noise()
                    await original_write(
                        characteristic, packet, response=response
                    )

                self.client.start_notify.side_effect = subscribe
                self.client.write_gatt_char.side_effect = write
                self.bridge.async_process_j1587.reset_mock()
                with self.assertRaisesRegex(
                    self.bleak_error, "Bluetooth connection lost"
                ):
                    await asyncio.wait_for(
                        self.receiver._async_receive_session(), 2
                    )
                self.assertTrue(injected)
                self.assertEqual(
                    self.receiver.health.counters["framing_errors"],
                    errors_before + 1,
                )
                self.assertEqual(self.startup_bodies.count(b"\x99\x01"), 1)
                self.bridge.async_process_j1587.assert_awaited_once()
        self.assertEqual(self.client.disconnect.await_count, 5)
        self.assertEqual(self.receiver._decoder.pending_bytes, 0)

    async def test_authentication_rejection_is_visible_and_never_starts_data(
        self,
    ):
        self.configure_startup_session(overrides={130: b"\x00"})
        with self.assertRaisesRegex(
            self.home_assistant_error, "authentication_1 rejected"
        ):
            await asyncio.wait_for(
                self.receiver._async_receive_session(), 2
            )
        self.assertEqual(
            self.receiver.startup_diagnostics()["stage"], "failed"
        )
        self.assertNotIn(b"\x99\x01", self.startup_bodies)
        self.bridge.async_process_j1587.assert_not_awaited()
        self.client.disconnect.assert_awaited_once()

    async def test_startup_to_real_mqtt_bridge_publishes_1000_rpm(self):
        self.configure_startup_session()
        await self.assert_startup_publishes_real_mqtt_state()
        self.assertTrue(
            self.receiver.startup_diagnostics()["j1708_available"]
        )

    async def test_startup_identification_replies_reach_mqtt_and_diagnostics(
        self,
    ):
        timer = patch.object(self.api, "OPTIONAL_WORK_DELAY", 0)
        timer.start()
        self.addCleanup(timer.stop)
        for extended in (False, True):
            with self.subTest(extended=extended):
                self.configure_startup_session(
                    overrides={
                        0: bytes((3, 23 if extended else 18, 4, 1, 0))
                        + bytes(16),
                    },
                    report_on_start=False,
                )
                self.receiver.j1587_extended = extended
                write = self.client.write_gatt_char.side_effect
                fixtures = {
                    234: (128, b"EXAMPLE ECU SOFTWARE REV A"),
                    237: (128, b"EXAMPLE VIN"),
                    243: (130, b"EXAMPLE TRANSMISSION*MODEL*SERIAL*"),
                }
                messages = {}
                received = asyncio.Event()

                async def identify(characteristic, packet, *, response):
                    await write(characteristic, packet, response=response)
                    body = packet[2:-1]
                    if body[0] != 155 or body[4] != 1:
                        return
                    pid = int.from_bytes(body[2:4], "big")
                    if pid not in fixtures:
                        return
                    mid, text = fixtures[pid]
                    pid_bytes = (
                        bytes((pid,)) if extended else pid.to_bytes(2, "big")
                    )
                    reply = self.packet(
                        bytes((154, mid)) + pid_bytes
                        + bytes((len(text),)) + text
                    )
                    for offset in range(0, len(reply), 20):
                        self.receiver._notification_received(
                            None, reply[offset:offset + 20]
                        )

                async def publish(topic, payload, retain):
                    messages[topic] = (payload, retain)
                    if topic == "vehicle/coach/j1587/130/pid/243":
                        received.set()

                self.client.write_gatt_char.side_effect = identify
                self.receiver.bridge = MqttBridge("coach", publish)
                self.receiver._identification_completed = False
                task = asyncio.create_task(
                    self.receiver._async_receive_session()
                )
                try:
                    await asyncio.wait_for(received.wait(), 2)
                    self.assertTrue(self.receiver._startup.ready)
                    self.assertEqual(
                        self.receiver.startup_diagnostics()[
                            "identification_requests_sent"], 3
                    )
                    for pid, (mid, text) in fixtures.items():
                        payload, retain = messages[
                            f"vehicle/coach/j1587/{mid}/pid/{pid}"
                        ]
                        self.assertTrue(retain)
                        state = json.loads(payload)
                        self.assertEqual(state["value"], text.decode("ascii"))
                        self.assertEqual(state["identity_basis"],
                                         "controller_reported")
                    identity = self.receiver.bridge.diagnostics()["j1587"][
                        "controller_identification"
                    ]
                    self.assertEqual(identity["130"]["243"]["value"],
                                     fixtures[243][1].decode("ascii"))
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

    async def test_initially_unavailable_bus_still_publishes_real_mqtt_state(
        self,
    ):
        self.configure_startup_session(overrides={7: b"\x00"})
        await self.assert_startup_publishes_real_mqtt_state()
        self.assertFalse(
            self.receiver.startup_diagnostics()["j1708_available"]
        )

    async def assert_startup_publishes_real_mqtt_state(self):
        messages = []

        async def publish(topic, payload, retain):
            self.assertTrue(self.receiver._startup.ready)
            messages.append((topic, payload, retain))
            if topic == "vehicle/coach/j1587/128/pid/190":
                self.client.is_connected = False

        self.receiver.bridge = MqttBridge("coach", publish)
        with self.assertRaises(self.bleak_error):
            await asyncio.wait_for(
                self.receiver._async_receive_session(), 2
            )
        states = [
            (json.loads(payload), retain)
            for topic, payload, retain in messages
            if topic == "vehicle/coach/j1587/128/pid/190"
        ]
        self.assertEqual(len(states), 1)
        state, retain = states[0]
        self.assertEqual(state["value"], 1000)
        self.assertEqual(state["unit"], "rpm")
        self.assertEqual(state["datalink"], "j1708")
        self.assertFalse(retain)
        self.assertIn(
            ("vehicle/coach/j1587/availability", "online", True),
            messages,
        )
        self.assertFalse(any(
            topic.startswith("vehicle/coach/j1939")
            for topic, _, _ in messages
        ))
        diagnostics = self.receiver.startup_diagnostics()
        self.assertIsNone(diagnostics["error"])
        self.assertEqual(diagnostics["subscriptions_sent"], len(ENTITIES))
        self.assertEqual(self.receiver.health.counters["connection_errors"], 0)

    async def test_expanded_subscription_publishes_transmission_temperature(
        self,
    ):
        self.configure_startup_session(
            report_body=bytes.fromhex("9a 82 b1 02 50 03"),
        )
        messages = {}

        async def publish(topic, payload, retain):
            self.assertTrue(self.receiver._startup.ready)
            messages[topic] = payload
            if topic == "vehicle/coach/j1587/130/pid/177":
                self.client.is_connected = False

        self.receiver.bridge = MqttBridge("coach", publish)
        with self.assertRaises(self.bleak_error):
            await asyncio.wait_for(self.receiver._async_receive_session(), 2)
        self.assertIn(
            bytes.fromhex("9b 00 00 b1 00 02 03 e8 00"),
            self.startup_bodies,
        )
        state = json.loads(messages["vehicle/coach/j1587/130/pid/177"])
        self.assertEqual(
            (state["mid"], state["pid"], state["value"], state["unit"]),
            (130, 177, 100, "°C"),
        )
        config = json.loads(messages[
            "homeassistant/sensor/bluefire_coach_j1587_130_177/config"
        ])
        self.assertEqual(config["device_class"], "temperature")
        self.assertEqual(config["unit_of_measurement"], "°C")
        self.assertEqual(self.receiver._startup.subscriptions_sent,
                         len(ENTITIES))
        self.assertEqual(self.receiver._startup.discarded_reports, 1)

    async def test_unavailable_status_without_telemetry_never_publishes_online(
        self,
    ):
        self.configure_startup_session(
            overrides={7: b"\x00"}, report_on_start=False,
        )
        publish = AsyncMock()
        self.receiver.bridge = MqttBridge("coach", publish)
        task = asyncio.create_task(self.receiver._async_receive_session())
        try:
            async with asyncio.timeout(2):
                while (
                    self.receiver._startup is None
                    or not self.receiver._startup.ready
                ):
                    if task.done():
                        task.result()
                        self.fail("Session ended before report setup")
                    await asyncio.sleep(0)
            self.assertFalse(self.receiver._startup.j1708_available)
            self.assertEqual(self.receiver._startup.discarded_reports, 1)
            self.assertFalse(task.done())
            publish.assert_not_awaited()
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_startup_timeout_is_visible_and_disconnects(self):
        self.configure_startup_session(overrides={0: None})
        with patch(
            "custom_components.bluefire.startup.STEP_TIMEOUT", 0.2
        ):
            with self.assertRaisesRegex(
                self.home_assistant_error, "Timed out during version"
            ):
                await asyncio.wait_for(
                    self.receiver._async_receive_session(), 2
                )
        self.client.disconnect.assert_awaited_once()
        self.assertIn(
            "version", self.receiver.startup_diagnostics()["error"]
        )

    async def test_live_startup_errors_reach_health_and_offline_state(self):
        self.configure_startup_session(overrides={9: b"\x00"})
        real_sleep = asyncio.sleep

        async def sleep(delay):
            if delay:
                self.receiver.stop()
            else:
                await real_sleep(0)

        with patch.object(self.api.asyncio, "sleep", new=sleep):
            await asyncio.wait_for(self.receiver.async_run(), 2)
        self.assertEqual(self.receiver.health.counters["connection_errors"], 1)
        self.assertIn(
            "compatibility rejected", self.receiver.health.last_error
        )
        self.bridge.async_disconnected.assert_awaited_once()
        self.bridge.async_process_j1587.assert_not_awaited()

    async def test_ready_session_keeps_listening_without_repeating_startup(
        self,
    ):
        self.configure_startup_session()
        received = asyncio.Event()
        self.bridge.async_process_j1587.side_effect = lambda _: received.set()
        task = asyncio.create_task(self.receiver.async_run())
        try:
            await asyncio.wait_for(received.wait(), 2)
            self.receiver._notification_received(None, self.packet(b"\xff"))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertTrue(self.receiver._startup.ready)
            self.assertEqual(self.startup_bodies.count(b"\x00"), 1)
            self.assertFalse(task.done())
        finally:
            self.receiver.stop()
            await asyncio.wait_for(task, 1)

    async def test_live_traffic_keeps_streaming_without_probes_or_reauth(self):
        self.configure_startup_session()
        receiving = asyncio.Event()
        self.bridge.async_process_j1587.side_effect = None
        with patch(
            "custom_components.bluefire.startup.KEEPALIVE_INTERVAL", 0.01
        ):
            task = asyncio.create_task(self.receiver.async_run())
            try:
                self.bridge.async_process_j1587.side_effect = (
                    lambda _: receiving.set()
                )
                await asyncio.wait_for(receiving.wait(), 1)
                for _ in range(10):
                    receiving.clear()
                    self.receiver._notification_received(
                        None, self.packet(bytes.fromhex("9a 80 be 02 a0 0f")),
                    )
                    await asyncio.wait_for(receiving.wait(), 1)
                    await asyncio.sleep(0.01)
                self.assertTrue(self.receiver._startup.ready)
                self.assertGreaterEqual(
                    self.bridge.async_process_j1587.await_count, 10,
                )
                self.assertEqual(self.startup_bodies.count(b"\x00"), 1)
                self.assertEqual(self.startup_bodies.count(b"\x82\x00"), 1)
                self.assertEqual(self.startup_bodies.count(b"\x99\x01"), 1)
                self.assertEqual(self.receiver._startup.keepalive_requests, 0)
                self.assertEqual(self.connect.await_count, 1)
                self.client.disconnect.assert_not_awaited()
            finally:
                self.receiver.stop()
                await asyncio.wait_for(task, 1)
        sent = self.client.write_gatt_char.await_count
        await asyncio.sleep(0.02)
        self.assertEqual(self.client.write_gatt_char.await_count, sent)
        self.assertIsNone(self.receiver._startup._response)

    async def test_keepalive_timeout_is_recorded_and_disconnects(self):
        self.configure_startup_session(report_on_start=False)
        write = self.client.write_gatt_char.side_effect

        async def ignore_probe(*args, **kwargs):
            if args[1][2:-1] == b"\x07" and self.receiver._startup.ready:
                return
            await write(*args, **kwargs)

        self.client.write_gatt_char.side_effect = ignore_probe
        with patch(
            "custom_components.bluefire.startup.KEEPALIVE_INTERVAL", 0.01
        ), patch(
            "custom_components.bluefire.startup.STEP_TIMEOUT", 0.2
        ), patch.object(
            self.receiver, "_receive_is_recent", return_value=False,
        ):
            with self.assertRaisesRegex(
                self.home_assistant_error, "Timed out during J1708 keepalive"
            ):
                await asyncio.wait_for(
                    self.receiver._async_receive_session(), 2
                )
        self.assertEqual(self.receiver._startup.stage, "failed")
        self.client.disconnect.assert_awaited_once()
        self.assertFalse(self.receiver.connection_diagnostics()["connected"])

    async def test_missing_probe_replies_keep_receiving_session_open(self):
        self.configure_startup_session(report_on_start=False)
        write = self.client.write_gatt_char.side_effect
        ignore = True

        async def probe(*args, **kwargs):
            if (
                ignore and args[1][2:-1] == b"\x07"
                and self.receiver._startup.ready
            ):
                self.receiver._notification_received(
                    None, self.packet(b"\xff")
                )
                return
            await write(*args, **kwargs)

        self.client.write_gatt_char.side_effect = probe
        with patch(
            "custom_components.bluefire.startup.KEEPALIVE_INTERVAL", 0.01
        ), patch(
            "custom_components.bluefire.startup.STEP_TIMEOUT", 0.2
        ), patch.object(
            self.receiver, "_receive_is_recent",
            side_effect=cycle((False, True)),
        ):
            task = asyncio.create_task(self.receiver.async_run())
            try:
                async with asyncio.timeout(2):
                    while (
                        self.receiver._startup is None
                        or self.receiver._startup.keepalive_timeouts < 3
                    ):
                        await asyncio.sleep(0.01)
                self.assertFalse(task.done())
                self.assertTrue(self.receiver._connected)
                self.client.disconnect.assert_not_awaited()
                self.assertEqual(self.connect.await_count, 1)
                ignore = False
                async with asyncio.timeout(1):
                    while not self.receiver._startup.keepalive_responses:
                        await asyncio.sleep(0.01)
                self.assertEqual(
                    self.receiver._startup.keepalive_consecutive_timeouts, 0
                )
            finally:
                self.receiver.stop()
                await asyncio.wait_for(task, 1)

    async def test_probe_write_failure_reaches_health_and_offline_state(self):
        self.configure_startup_session(report_on_start=False)
        write = self.client.write_gatt_char.side_effect

        async def fail_probe(*args, **kwargs):
            if args[1][2:-1] == b"\x07" and self.receiver._startup.ready:
                raise self.bleak_error("probe write failed")
            await write(*args, **kwargs)

        self.client.write_gatt_char.side_effect = fail_probe
        self.receiver.health.add_listener(
            lambda: self.receiver.stop()
            if self.receiver.health.counters["connection_errors"] else None
        )
        with patch(
            "custom_components.bluefire.startup.KEEPALIVE_INTERVAL", 0.01
        ), patch.object(
            self.receiver, "_receive_is_recent", return_value=False,
        ):
            await asyncio.wait_for(self.receiver.async_run(), 2)
        self.assertEqual(self.receiver.health.counters["connection_errors"], 1)
        self.assertIn("probe write failed", self.receiver.health.last_error)
        self.assertEqual(self.receiver._startup.stage, "failed")
        self.assertEqual(self.receiver._startup.error, "probe write failed")
        self.bridge.async_disconnected.assert_awaited_once()
        self.client.disconnect.assert_awaited_once()

    async def test_probe_sends_independently_of_mqtt_publication(self):
        self.configure_startup_session()
        publishing = asyncio.Event()
        release = asyncio.Event()
        probed = asyncio.Event()
        write = self.client.write_gatt_char.side_effect

        async def publish(_report):
            publishing.set()
            await release.wait()

        async def probe(*args, **kwargs):
            if args[1][2:-1] == b"\x07" and self.receiver._startup.ready:
                self.startup_bodies.append(b"\x07")
                reply = self.packet(b"\x07\x01")
                for fragment in (reply[:2], reply[2:4], reply[4:]):
                    self.receiver._notification_received(None, fragment)
                probed.set()
            else:
                await write(*args, **kwargs)

        self.bridge.async_process_j1587.side_effect = publish
        self.client.write_gatt_char.side_effect = probe
        with patch(
            "custom_components.bluefire.startup.KEEPALIVE_INTERVAL", 0.01
        ), patch(
            "custom_components.bluefire.startup.STEP_TIMEOUT", 0.05
        ), patch.object(
            self.receiver, "_receive_is_recent", return_value=False,
        ):
            task = asyncio.create_task(self.receiver.async_run())
            try:
                await asyncio.wait_for(publishing.wait(), 1)
                await asyncio.wait_for(probed.wait(), 1)
                await asyncio.sleep(0.1)
                self.assertFalse(release.is_set())
                self.assertTrue(self.receiver._startup.ready)
                self.assertGreaterEqual(
                    self.receiver._startup.keepalive_responses, 3
                )
                release.set()
                async with asyncio.timeout(1):
                    while not self.receiver._startup.keepalive_responses:
                        await asyncio.sleep(0)
            finally:
                release.set()
                self.receiver.stop()
                await asyncio.wait_for(task, 1)

    async def test_pause_cancels_pending_probe_before_releasing_ble(self):
        self.configure_startup_session(report_on_start=False)
        waiting = asyncio.Event()
        write = self.client.write_gatt_char.side_effect

        async def ignore_probe(*args, **kwargs):
            if args[1][2:-1] == b"\x07" and self.receiver._startup.ready:
                waiting.set()
                return
            await write(*args, **kwargs)

        self.client.write_gatt_char.side_effect = ignore_probe
        with patch(
            "custom_components.bluefire.startup.KEEPALIVE_INTERVAL", 0.01
        ), patch.object(
            self.receiver, "_receive_is_recent", return_value=False,
        ):
            task = asyncio.create_task(self.receiver.async_run())
            try:
                await asyncio.wait_for(waiting.wait(), 1)
                await self.receiver.async_pause()
                self.assertIsNone(self.receiver._startup._response)
                sent = self.client.write_gatt_char.await_count
                await asyncio.sleep(0.03)
                self.assertEqual(self.client.write_gatt_char.await_count, sent)
                self.client.disconnect.assert_awaited_once()
                self.bridge.async_disconnected.assert_not_awaited()
                history = self.receiver.connection_diagnostics()[
                    "connection_history"
                ]
                self.assertEqual(history[-1]["end_event"], "paused")
                self.assertEqual(
                    history[-1]["reason"], "Receiver pause requested"
                )
                context = history[-1]["context"]
                self.assertEqual(context["startup"]["stage"], "ready")
                self.assertEqual(context["startup"]["expected_command"], 7)
                self.assertEqual(context["startup"]["keepalive"]["requests"],
                                 1)
                self.assertEqual(context["last_write"]["command"], 7)
                self.assertIsNotNone(history[-1]["ready_at"])
            finally:
                self.receiver.stop()
                await asyncio.wait_for(task, 1)

    async def test_live_capture_keeps_session_open_and_counts_once(self):
        self.configure_startup_session(report_on_start=False)
        task = asyncio.create_task(self.receiver._async_receive_session())
        capture = None
        try:
            async with asyncio.timeout(1):
                while not (
                    self.receiver._startup and self.receiver._startup.ready
                ):
                    await asyncio.sleep(0)
            before = dict(self.receiver.health.counters)
            capture = asyncio.create_task(self.receiver.async_capture(0.03))
            await asyncio.sleep(0)
            characteristic = SimpleNamespace(
                uuid=self.api.EZ_RECEIVE, handle=16
            )
            self.receiver._notification_received(
                characteristic, self.packet(b"\xff")
            )
            result = await capture
            self.assertEqual(result["mode"], "live")
            self.assertFalse(result["connection_lost"])
            self.assertLessEqual(result["started_at"], result["stopped_at"])
            self.assertLessEqual(result["stopped_at"], result["completed_at"])
            self.assertEqual(result["received_notifications"], 1)
            self.assertEqual(result["notifications"][0]["handle"], 16)
            self.assertEqual(result["notifications"][0]["hex"],
                             self.packet(b"\xff").hex())
            self.assertEqual(self.receiver.health.counters["notifications"],
                             before["notifications"] + 1)
            self.assertEqual(self.receiver.health.counters["heartbeats"],
                             before["heartbeats"] + 1)
            self.assertEqual(self.receiver.health.counters["captures"], 1)
            self.client.disconnect.assert_not_awaited()
            self.assertFalse(task.done())
        finally:
            if capture is not None and not capture.done():
                capture.cancel()
                await asyncio.gather(capture, return_exceptions=True)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_link_callback_retains_path_and_cleanup_evidence(self):
        self.configure_startup_session(report_on_start=False)
        self.bridge.async_process_j1587.side_effect = None
        self.client._connected_scanner = SimpleNamespace(source="proxy")
        self.client.backend_id = "esphome"
        self.receiver._connection_event("connecting")
        task = asyncio.create_task(self.receiver._async_receive_session())
        try:
            async with asyncio.timeout(1):
                while not (
                    self.receiver._startup and self.receiver._startup.ready
                ):
                    await asyncio.sleep(0)
            callback = self.connect.await_args.kwargs["disconnected_callback"]
            writes = self.client.write_gatt_char.await_count
            capture = asyncio.create_task(self.receiver.async_capture(20))
            await asyncio.sleep(0)
            self.client.is_connected = False
            callback(self.client)
            self.client.disconnect.side_effect = (
                lambda: callback(self.client)
            )
            with self.assertRaisesRegex(
                self.bleak_error, "Bluetooth connection lost"
            ):
                await asyncio.wait_for(task, 2)
            result = await asyncio.wait_for(capture, 1)
            self.assertTrue(result["connection_lost"])
            self.assertEqual(self.client.write_gatt_char.await_count, writes)
            self.assertEqual(self.connect.await_count, 1)
            snapshot = self.receiver.connection_diagnostics()
            record = snapshot["connection_history"][0]
            self.assertEqual(record["connection_path"]["source"], "proxy")
            self.assertEqual(record["connection_path"]["backend"], "esphome")
            self.assertEqual(
                [item["during_cleanup"]
                 for item in record["disconnect_callbacks"]],
                [False, True],
            )
            self.assertFalse(
                record["disconnect_callbacks"][0]["during_establishment"]
            )
            self.assertEqual(record["context"]["phase"], "receiving")
            self.assertFalse(record["context"]["client_connected"])
            self.assertEqual(
                [item["operation"] for item in record["cleanup_operations"]],
                ["disconnect"],
            )
            self.assertTrue(all(
                item["status"] == "completed"
                for item in record["cleanup_operations"]
            ))
            self.assertIsNone(snapshot["client_connected"])
            record["connection_path"]["source"] = "changed by caller"
            self.assertEqual(self.receiver.connection_diagnostics()[
                "connection_path"
            ]["source"], "proxy")
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_gatt_lock_timeout_does_not_replace_last_sent_write(self):
        action = AsyncMock()
        await self.receiver._async_gatt_operation(
            "write", action, 1, command=7, length=4,
        )
        action.reset_mock()
        lock = asyncio.Lock()
        await lock.acquire()
        try:
            with self.assertRaises(TimeoutError):
                await self.receiver._async_gatt_operation(
                    "write", action, 0.01, command=155, length=12, lock=lock,
                )
        finally:
            lock.release()
        action.assert_not_awaited()
        snapshot = self.receiver.connection_diagnostics()
        failed = snapshot["gatt_operations"][-1]
        self.assertEqual(failed["status"], "failed")
        self.assertIsNone(failed["started_at"])
        self.assertEqual(failed["exception_chain"][0]["type"], "TimeoutError")
        self.assertEqual(self.receiver._last_write["command"], 7)
        self.assertEqual(self.receiver._last_write["status"], "completed")

    async def test_cleanup_timeout_is_retained_after_original_failure(self):
        self.configure_startup_session()
        self.receiver.j1587_extended = None
        self.receiver._connection_event("connecting")

        async def disconnect():
            await asyncio.Future()

        self.client.disconnect.side_effect = disconnect
        with (
            patch.object(self.api, "BLE_CLEANUP_TIMEOUT", 0.01),
            self.assertRaisesRegex(
                self.home_assistant_error, "Select a J1587"
            ),
        ):
            await self.receiver._async_receive_session()
        record = self.receiver.connection_diagnostics()[
            "connection_history"
        ][0]
        self.assertEqual(record["context"]["phase"], "validating_services")
        self.assertEqual(
            record["connection_path"]["source_status"], "unavailable"
        )
        self.assertIsNone(record["connection_path"]["source"])
        cleanup = record["cleanup_operations"][-1]
        self.assertEqual(cleanup["status"], "failed")
        self.assertEqual(cleanup["operation"], "disconnect")
        self.assertEqual(
            cleanup["exception_chain"][0]["type"], "TimeoutError"
        )
        self.assertIsNone(self.receiver.connection_diagnostics()[
            "client_connected"
        ])

    async def test_live_capture_is_bounded_and_stops_at_session_boundary(self):
        self.receiver._connected = True
        self.receiver._session_ended = asyncio.Event()
        with patch.object(self.api, "MAX_CAPTURE_NOTIFICATIONS", 1):
            task = asyncio.create_task(self.receiver.async_capture(20))
            await asyncio.sleep(0)
            with self.assertRaisesRegex(
                self.home_assistant_error, "already running"
            ):
                await self.receiver.async_capture(0)
            for _ in range(3):
                self.receiver._notification_received(
                    None, self.packet(b"\xff")
                )
            self.receiver._session_ended.set()
            result = await asyncio.wait_for(task, 1)
        self.assertTrue(result["connection_lost"])
        self.assertEqual(result["received_notifications"], 3)
        self.assertEqual(result["dropped_notifications"], 2)
        self.assertEqual(len(result["notifications"]), 1)
        self.assertEqual(self.receiver.health.counters["notifications"], 3)
        self.assertIsNone(self.receiver._capture_callback)

    async def test_live_capture_skips_offline_and_cleans_up_on_cancel(self):
        result = await self.receiver.async_capture(20)
        self.assertEqual(result["status"], "skipped")
        self.connect.assert_not_awaited()
        self.receiver._connected = True
        self.receiver._session_ended = asyncio.Event()
        task = asyncio.create_task(self.receiver.async_capture(20))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(self.receiver._capture_callback)
        self.assertEqual(self.receiver.health.counters["captures"], 0)

    async def test_failed_write_aborts_startup_and_disconnects(self):
        self.configure_startup_session()
        self.receiver._connection_event("connecting")

        async def failed_write(*_args, **_kwargs):
            try:
                raise OSError("GATT Protocol Error: Unlikely Error")
            except OSError as err:
                raise self.bleak_error("write refused") from err

        self.client.write_gatt_char.side_effect = failed_write
        with self.assertRaisesRegex(self.bleak_error, "write refused"):
            await asyncio.wait_for(
                self.receiver._async_receive_session(), 2
            )
        self.client.disconnect.assert_awaited_once()
        self.assertIsNone(self.receiver._startup._response)
        self.assertEqual(
            self.receiver.startup_diagnostics()["error"], "write refused"
        )
        self.assertEqual(
            self.receiver.startup_diagnostics()["stage"], "failed"
        )
        self.bridge.async_process_j1587.assert_not_awaited()
        context = self.receiver.connection_diagnostics()[
            "connection_history"
        ][0]["context"]
        write = context["last_write"]
        self.assertEqual(write["status"], "failed")
        self.assertEqual(write["command"], 0)
        self.assertEqual(write["characteristic"], self.api.EZ_CLIENT_WRITE)
        self.assertEqual(write["exception_chain"], [
            {"type": "BleakError", "message": "write refused"},
            {"type": "OSError",
             "message": "GATT Protocol Error: Unlikely Error"},
        ])
        self.assertEqual(context["exception_chain"], write["exception_chain"])
        self.assertNotIn("payload", write)
        self.assertNotIn("hex", write)

    async def test_pause_cancels_active_startup_and_resumes_a_fresh_session(
        self,
    ):
        self.configure_startup_session(overrides={0: None})
        writing = asyncio.Event()
        write = self.client.write_gatt_char.side_effect

        async def signal_write(*args, **kwargs):
            await write(*args, **kwargs)
            writing.set()

        self.client.write_gatt_char.side_effect = signal_write
        task = asyncio.create_task(self.receiver.async_run())
        await asyncio.wait_for(writing.wait(), 1)
        await self.receiver.async_pause()
        self.client.disconnect.assert_awaited_once()
        self.assertIsNone(self.receiver._startup._response)
        self.bridge.async_disconnected.assert_not_awaited()
        self.receiver.async_resume()
        self.receiver.stop()
        await asyncio.wait_for(task, 1)

    async def test_startup_requires_format_and_both_ez_characteristics(self):
        self.configure_startup_session()
        self.receiver.j1587_extended = None
        with self.assertRaisesRegex(
            self.home_assistant_error, "Select a J1587"
        ):
            await self.receiver._async_receive_session()
        self.receiver.j1587_extended = True
        self.write_characteristic.properties = ["write-without-response"]
        with self.assertRaisesRegex(
            self.home_assistant_error, "requires both EZ"
        ):
            await self.receiver._async_receive_session()
        self.client.write_gatt_char.assert_not_awaited()

    def test_disabled_and_not_started_diagnostics(self):
        self.assertEqual(
            self.receiver.startup_diagnostics(), {"stage": "disabled"}
        )
        self.receiver.j1708_startup = True
        self.assertEqual(
            self.receiver.startup_diagnostics(), {"stage": "not_started"}
        )


if __name__ == "__main__":
    unittest.main()
