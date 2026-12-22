"""Test HA/BLE boundaries with mocks, not hardware commissioning."""

import asyncio
import importlib
import json
import sys
from datetime import datetime, timezone
from types import ModuleType, SimpleNamespace
from time import monotonic
import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.bluefire.health import Health
from custom_components.bluefire import (
    CONFIG_SCHEMA,
    async_setup,
    async_remove_entry,
    async_setup_entry,
    async_unload_entry,
)


def packet(body):
    """Frame a receive body exactly as the offline decoder expects."""
    from custom_components.bluefire.protocol import receive_checksum

    high, low = len(body) >> 8, len(body) & 255
    return bytes([high, low, high ^ low]) + body + bytes(
        [receive_checksum(body)]
    )


def module(name, **attributes):
    result = ModuleType(name)
    result.__dict__.update(attributes)
    return result


class BoundaryError(Exception):
    pass


class ConnectionFailure(Exception):
    pass


class ServiceSetupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.services = {}

        def register_service(domain, name, handler, **kwargs):
            self.services[name] = handler

        self.service_registration = Mock(side_effect=register_service)
        self.runtime = SimpleNamespace(
            inspecting=False, services=[], health=Health(),
            bluetooth_enabled=True,
        )
        self.receiver = SimpleNamespace(
            async_pause=AsyncMock(), async_resume=Mock(),
            async_read=AsyncMock(return_value={"pid": 96, "reports": []}),
            startup_diagnostics=Mock(return_value={"stage": "disabled"}),
            discovery_snapshot=Mock(return_value={"controllers": []}),
            async_discover=AsyncMock(return_value={"status": "partial"}),
        )
        self.runtime.receiver = self.receiver
        self.runtime.bridge = SimpleNamespace(
            async_disconnected=AsyncMock(),
        )
        self.entry = SimpleNamespace(
            domain="bluefire",
            state="loaded",
            runtime_data=self.runtime,
            data={"address": "AA:BB:CC:DD:EE:01"},
        )
        self.hass = SimpleNamespace(
            config_entries=SimpleNamespace(
                async_get_entry=Mock(return_value=self.entry)
            ),
            services=SimpleNamespace(async_register=self.service_registration),
        )
        self.config_schema = Mock(side_effect=lambda config: config)
        cv = module(
            "homeassistant.helpers.config_validation",
            string=str,
            config_entry_only_config_schema=Mock(
                return_value=self.config_schema
            ),
        )
        self.modules = patch.dict(sys.modules, {
            "homeassistant": module("homeassistant"),
            "homeassistant.config_entries": module(
                "homeassistant.config_entries",
                ConfigEntryState=SimpleNamespace(LOADED="loaded"),
            ),
            "homeassistant.core": module(
                "homeassistant.core",
                SupportsResponse=SimpleNamespace(ONLY="only"),
            ),
            "homeassistant.exceptions": module(
                "homeassistant.exceptions",
                ServiceValidationError=BoundaryError,
                HomeAssistantError=ConnectionFailure,
            ),
            "homeassistant.helpers": module(
                "homeassistant.helpers", config_validation=cv
            ),
            "homeassistant.helpers.config_validation": cv,
        })
        self.modules.start()
        self.addCleanup(self.modules.stop)

    def test_yaml_schema_is_limited_to_config_entries(self):
        config = {"bluefire": {}}
        self.assertEqual(CONFIG_SCHEMA(config), config)
        self.config_schema.assert_called_once_with(config)

    async def asyncSetUp(self):
        self.inspected = AsyncMock(return_value=[{"uuid": "service"}])
        self.captured = AsyncMock(return_value={"status": "completed"})
        inspect_patch = patch.dict(sys.modules, {
            "custom_components.bluefire.bluetooth": module(
                "custom_components.bluefire.bluetooth",
                async_inspect=self.inspected,
                async_capture_report=self.captured,
            )
        })
        inspect_patch.start()
        self.addCleanup(inspect_patch.stop)
        await async_setup(self.hass, {})
        self.inspect = self.services["inspect_adapter"]
        self.capture = self.services["capture_notifications"]

    async def test_passive_inventory_never_interrupts_disabled_or_busy_radio(
        self,
    ):
        self.runtime.bluetooth_enabled = False
        self.runtime.inspecting = True
        report = await self.services["discover_adapter"](SimpleNamespace(
            data={"entry_id": "entry"},
        ))
        self.assertEqual(report["status"], "cached_inventory")
        self.assertEqual(report["controllers"], [])
        self.receiver.async_pause.assert_not_awaited()
        self.receiver.async_resume.assert_not_called()
        self.receiver.async_discover.assert_not_awaited()

    async def test_active_discovery_does_not_lock_out_bluetooth_switch(self):
        async def scan(**kwargs):
            self.assertFalse(self.runtime.inspecting)
            return {"status": "interrupted"}

        self.receiver.async_discover.side_effect = scan
        result = await self.services["discover_adapter"](SimpleNamespace(
            data={"entry_id": "entry", "active": True, "duration": 12},
        ))
        self.assertEqual(result["status"], "interrupted")
        self.receiver.async_discover.assert_awaited_once_with(duration=12)
        self.receiver.async_pause.assert_not_awaited()
        self.runtime.bluetooth_enabled = False
        with self.assertRaisesRegex(BoundaryError, "Enable Bluetooth"):
            await self.services["discover_adapter"](SimpleNamespace(
                data={"entry_id": "entry", "active": True},
            ))

    async def test_vehicle_read_actions_delegate_and_release_busy_flag(self):
        for service, pid in (
            ("read_fuel_level", 96), ("read_diagnostic_codes", 194),
            ("read_odometer", 245), ("read_engine_hours", 247),
            ("read_total_fuel_used", 250),
            ("read_software_identification", 234),
            ("read_vehicle_identification", 237),
            ("read_component_identification", 243),
        ):
            result = await self.services[service](SimpleNamespace(
                service=service, data={"entry_id": "entry"},
            ))
            self.receiver.async_read.assert_awaited_with(pid)
            self.assertEqual(result, {"pid": 96, "reports": []})
            self.assertFalse(self.runtime.inspecting)
        self.receiver.async_pause.assert_not_awaited()
        self.receiver.async_resume.assert_not_called()

    async def test_mqtt_cleanup_defaults_to_preview_and_checks_connection(
        self,
    ):
        bridge = SimpleNamespace(
            async_cleanup_unobserved=AsyncMock(
                return_value={"dry_run": True, "count": 0, "entities": []}
            ),
        )
        self.runtime.bridge = bridge
        connected = Mock(return_value=False)
        confirm = AsyncMock()
        with (
            patch.dict(sys.modules, {
                "homeassistant.components": module(
                    "homeassistant.components",
                    mqtt=SimpleNamespace(is_connected=connected),
                ),
            }),
            patch("custom_components.bluefire.mqtt.async_confirm_removal",
                  new=confirm),
        ):
            action = self.services["cleanup_mqtt"]
            call = SimpleNamespace(data={"entry_id": "entry"})
            result = await action(call)
            self.assertTrue(result["dry_run"])
            self.assertTrue(
                bridge.async_cleanup_unobserved.call_args.kwargs["dry_run"]
            )
            call.data["dry_run"] = False
            with self.assertRaisesRegex(BoundaryError, "MQTT must"):
                await action(call)
            connected.return_value = True

            async def cleanup(remove, *, dry_run):
                self.assertTrue(self.runtime.inspecting)
                self.assertFalse(dry_run)
                await remove("owned/topic")
                return {"count": 1}

            bridge.async_cleanup_unobserved.side_effect = cleanup
            self.assertEqual(await action(call), {"count": 1})
            confirm.assert_awaited_once_with(self.hass, "owned/topic")
            bridge.async_cleanup_unobserved.side_effect = TimeoutError
            with self.assertRaisesRegex(ConnectionFailure, "not confirmed"):
                await action(call)
            self.assertFalse(self.runtime.inspecting)
            self.assertEqual(self.runtime.health.counters["mqtt_errors"], 1)
            bridge.async_cleanup_unobserved.side_effect = ConnectionFailure(
                "Timed out waiting for deletion echo for MQTT topic "
                "vehicle/coach/j1587/191/pid/250"
            )
            with self.assertRaisesRegex(
                ConnectionFailure, "deletion echo.*j1587/191/pid/250",
            ):
                await action(call)
            self.assertIn(
                "j1587/191/pid/250", self.runtime.health.last_error,
            )
            self.receiver.async_pause.assert_not_awaited()

    def test_read_action_metadata_matches_registered_actions(self):
        import json
        from pathlib import Path

        import yaml

        from custom_components.bluefire.const import J1708_READ_ACTIONS

        self.assertEqual(J1708_READ_ACTIONS, {
            "read_fuel_level": 96, "read_diagnostic_codes": 194,
            "read_odometer": 245, "read_engine_hours": 247,
            "read_total_fuel_used": 250,
            "read_software_identification": 234,
            "read_vehicle_identification": 237,
            "read_component_identification": 243,
        })
        folder = (
            Path(__file__).resolve().parents[1]
            / "custom_components" / "bluefire"
        )
        definitions = yaml.safe_load(
            (folder / "services.yaml").read_text(encoding="utf-8")
        )
        strings = json.loads(
            (folder / "strings.json").read_text(encoding="utf-8")
        )
        english = json.loads(
            (folder / "translations" / "en.json").read_text(encoding="utf-8")
        )
        for action in (*J1708_READ_ACTIONS, "read_parameter"):
            self.assertIn(action, self.services)
            self.assertTrue(
                definitions[action]["fields"]["entry_id"]["required"]
            )
            self.assertEqual(
                strings["services"][action], english["services"][action]
            )
            self.assertIn("mid", definitions[action]["fields"])
        self.assertIn("cleanup_mqtt", self.services)
        self.assertTrue(
            definitions["cleanup_mqtt"]["fields"]["dry_run"]["default"]
        )
        self.assertEqual(strings["services"]["cleanup_mqtt"],
                         english["services"]["cleanup_mqtt"])

    async def test_parameter_read_schema_targets_and_rejects_control_pids(
        self,
    ):
        import voluptuous as vol

        registration = next(
            call for call in self.service_registration.call_args_list
            if call.args[1] == "read_parameter"
        )
        schema = registration.kwargs["schema"]
        for data in (
            {"entry_id": "entry", "pid": 174},
            {"entry_id": "entry", "pid": "439", "mid": "128"},
            {"entry_id": "entry", "pid": 235, "mid": 0},
        ):
            normalized = schema(data)
            await self.services["read_parameter"](SimpleNamespace(
                service="read_parameter", data=normalized,
            ))
            if normalized.get("mid"):
                self.receiver.async_read.assert_awaited_with(
                    normalized["pid"], mid=128,
                )
            else:
                self.receiver.async_read.assert_awaited_with(normalized["pid"])
        for pid, mid in ((195, 128), (196, 128), (192, 128), (1, 128),
                         (439, 127), (439, 256), (439, -1)):
            with (
                self.subTest(pid=pid, mid=mid), self.assertRaises(vol.Invalid),
            ):
                schema({"entry_id": "entry", "pid": pid, "mid": mid})

    async def test_vehicle_reads_surface_errors_and_reject_busy_entries(self):
        action = self.services["read_fuel_level"]
        call = SimpleNamespace(
            service="read_fuel_level", data={"entry_id": "entry"},
        )
        self.runtime.inspecting = True
        with self.assertRaisesRegex(BoundaryError, "already running"):
            await action(call)
        self.runtime.inspecting = False
        self.runtime.receiver = None
        with self.assertRaisesRegex(BoundaryError, "not running"):
            await action(call)
        self.runtime.receiver = self.receiver
        self.receiver.async_read.side_effect = ConnectionFailure("no reports")
        with self.assertRaisesRegex(ConnectionFailure, "no reports"):
            await action(call)
        self.assertFalse(self.runtime.inspecting)
        self.assertEqual(self.runtime.health.counters["connection_errors"], 1)

    async def test_inspection_returns_metadata_and_clears_busy_flag(self):
        result = await self.inspect(
            SimpleNamespace(data={"entry_id": "entry"})
        )
        self.assertEqual(
            result,
            {"status": "receiver_enabled", "services": [{"uuid": "service"}]},
        )
        self.inspected.assert_awaited_once_with(
            self.hass, "AA:BB:CC:DD:EE:01"
        )
        self.receiver.async_pause.assert_awaited_once()
        self.receiver.async_resume.assert_called_once()
        self.assertFalse(self.runtime.inspecting)

    async def test_disabled_bluetooth_blocks_all_ble_actions(self):
        from custom_components.bluefire.const import J1708_READ_ACTIONS

        self.runtime.bluetooth_enabled = False
        for service in (
            *J1708_READ_ACTIONS, "read_parameter", "inspect_adapter",
            "capture_notifications", "reconnect_bluetooth",
        ):
            with self.subTest(service=service):
                with self.assertRaisesRegex(BoundaryError, "Enable Bluetooth"):
                    await self.services[service](SimpleNamespace(
                        service=service, data={"entry_id": "entry"},
                    ))
        self.inspected.assert_not_awaited()
        self.captured.assert_not_awaited()
        self.receiver.async_read.assert_not_awaited()
        self.receiver.async_pause.assert_not_awaited()

    async def test_reconnect_releases_link_and_resumes_after_mqtt_failure(
        self,
    ):
        action = self.services["reconnect_bluetooth"]
        call = SimpleNamespace(data={"entry_id": "entry"})
        self.assertEqual(await action(call), {"status": "reconnecting"})
        self.receiver.async_pause.assert_awaited_once()
        self.runtime.bridge.async_disconnected.assert_awaited_once()
        self.receiver.async_resume.assert_called_once()
        self.assertFalse(self.runtime.inspecting)
        self.runtime.bridge.async_disconnected.side_effect = (
            ConnectionFailure("MQTT offline")
        )
        with self.assertRaisesRegex(ConnectionFailure, "MQTT offline"):
            await action(call)
        self.assertEqual(self.receiver.async_resume.call_count, 2)
        self.assertFalse(self.runtime.inspecting)
        self.assertEqual(self.runtime.health.counters["mqtt_errors"], 1)
        self.receiver.async_pause.side_effect = ConnectionFailure("busy")
        with self.assertRaisesRegex(ConnectionFailure, "busy"):
            await action(call)
        self.assertEqual(self.receiver.async_resume.call_count, 2)
        self.assertFalse(self.runtime.inspecting)
        self.runtime.receiver = None
        with self.assertRaisesRegex(BoundaryError, "not running"):
            await action(call)

    async def test_inspection_refreshes_receiver_gatt_inventory(self):
        self.runtime.services = [{"uuid": "cached-service"}]
        result = await self.inspect(
            SimpleNamespace(data={"entry_id": "entry"})
        )
        self.assertEqual(
            result,
            {
                "status": "receiver_enabled",
                "services": [{"uuid": "service"}],
            },
        )
        self.inspected.assert_awaited_once_with(
            self.hass, "AA:BB:CC:DD:EE:01"
        )

    async def test_inspection_rejects_non_loaded_entry(self):
        self.entry.state = "not_loaded"
        with self.assertRaisesRegex(BoundaryError, "loaded BlueFire"):
            await self.inspect(SimpleNamespace(data={"entry_id": "entry"}))

    async def test_inspection_rejects_concurrent_request(self):
        self.runtime.inspecting = True
        with self.assertRaisesRegex(BoundaryError, "already running"):
            await self.inspect(SimpleNamespace(data={"entry_id": "entry"}))

    async def test_inspection_clears_busy_flag_after_failure(self):
        self.inspected.side_effect = BoundaryError("inspection failed")
        with self.assertRaisesRegex(BoundaryError, "inspection failed"):
            await self.inspect(SimpleNamespace(data={"entry_id": "entry"}))
        self.assertFalse(self.runtime.inspecting)

    async def test_failed_pause_does_not_resume_receiver(self):
        self.receiver.async_pause.side_effect = ConnectionFailure(
            "receiver pause timed out"
        )
        with self.assertRaisesRegex(
            ConnectionFailure, "receiver pause timed out"
        ):
            await self.inspect(SimpleNamespace(data={"entry_id": "entry"}))
        self.receiver.async_resume.assert_not_called()
        self.assertFalse(self.runtime.inspecting)

    async def test_inspection_connection_failure_is_counted(self):
        self.inspected.side_effect = ConnectionFailure("not visible")
        with self.assertRaises(ConnectionFailure):
            await self.inspect(SimpleNamespace(data={"entry_id": "entry"}))
        self.assertEqual(
            self.runtime.health.counters["connection_errors"], 1
        )
        self.assertEqual(
            self.runtime.health.last_error, "connection_errors: not visible"
        )

    async def test_capture_service_uses_duration_and_clears_busy_flag(self):
        result = await self.capture(SimpleNamespace(
            data={"entry_id": "entry", "duration": 7}
        ))
        self.assertEqual(result, {"status": "completed"})
        self.captured.assert_awaited_once_with(
            self.hass, "AA:BB:CC:DD:EE:01", self.runtime.health, 7
        )
        self.receiver.async_pause.assert_awaited_once()
        self.receiver.async_resume.assert_called_once()
        self.assertFalse(self.runtime.inspecting)
        self.captured.side_effect = ConnectionFailure("busy")
        with self.assertRaises(ConnectionFailure):
            await self.capture(SimpleNamespace(
                data={"entry_id": "entry", "duration": 7}
            ))
        self.assertFalse(self.runtime.inspecting)

    async def test_capture_service_rejects_concurrent_request(self):
        self.runtime.inspecting = True
        with self.assertRaisesRegex(BoundaryError, "already running"):
            await self.capture(SimpleNamespace(
                data={"entry_id": "entry", "duration": 7}
            ))
        self.captured.assert_not_awaited()

    def test_capture_schema_bounds_duration(self):
        import voluptuous as vol

        schemas = {
            call.args[1]: call.kwargs["schema"]
            for call in self.service_registration.call_args_list
        }
        schema = schemas["capture_notifications"]
        self.assertEqual(schema({"entry_id": "e"})["duration"], 20)
        self.assertEqual(
            schema({"entry_id": "e", "duration": "30"})["duration"], 30
        )
        for value in (4, 61):
            with self.assertRaises(vol.Invalid):
                schema({"entry_id": "e", "duration": value})


class BoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_persistent_incidents_are_exported_flushed_and_removed(self):
        from custom_components.bluefire.diagnostics import (
            async_get_config_entry_diagnostics,
        )

        self.entry.unique_id = self.entry.data["address"]
        await async_setup_entry(self.hass, self.entry)
        journal = self.entry.runtime_data.incidents
        journal.record("framing_error", {"attempt": 1})
        result = await async_get_config_entry_diagnostics(
            self.hass, self.entry,
        )
        self.assertEqual(
            result["incident_history"]["incidents"][0]["triggers"],
            ["framing_error"],
        )
        self.incident_store.async_save.assert_not_awaited()
        await async_unload_entry(self.hass, self.entry)
        self.assertEqual(
            self.incident_store.async_save.await_args.args[0]["incidents"][0][
                "context"
            ]["attempt"], 1,
        )
        await async_remove_entry(self.hass, self.entry)
        self.incident_store.async_remove.assert_awaited_once()

    async def test_disabling_raw_storage_purges_restored_snippets(self):
        self.incident_store.async_load.return_value = {
            "incidents": [{
                "context": {}, "triggers": ["framing_error"],
                "before": [{"raw_reports": [{"body_hex": "9a80600164"}]}],
                "after": [],
            }],
        }
        self.entry.data["store_raw_diagnostics"] = False
        await async_setup_entry(self.hass, self.entry)
        stored = self.incident_store.async_save.await_args.args[0]
        self.assertNotIn("raw_reports", stored["incidents"][0]["before"][0])
        self.assertFalse(self.entry.runtime_data.incidents.raw_enabled)

    async def test_incident_storage_load_failure_is_explicit(self):
        self.incident_store.async_load.side_effect = OSError(
            "disk unavailable",
        )
        with self.assertRaisesRegex(BoundaryError, "Persistent BlueFire"):
            await async_setup_entry(self.hass, self.entry)
        self.assertEqual(self.receiver_instances, [])

    async def test_shutdown_flushes_pending_incidents(self):
        await async_setup_entry(self.hass, self.entry)
        self.entry.runtime_data.incidents.record("gatt_stall", {})
        await self.shutdown[0](None)
        self.incident_store.async_save.assert_awaited_once()

    def setUp(self):
        self.callbacks = []
        self.tasks = []
        self.receiver_tasks = []
        self.background_tasks = []
        self.intervals = []
        self.birth = []
        self.shutdown = []
        self.store = SimpleNamespace(
            async_load=AsyncMock(return_value=None),
            async_save=AsyncMock(),
        )
        self.incident_store = SimpleNamespace(
            async_load=AsyncMock(return_value=None),
            async_save=AsyncMock(), async_delay_save=Mock(),
            async_remove=AsyncMock(),
        )
        self.mqtt = SimpleNamespace(
            async_wait_for_mqtt_client=AsyncMock(return_value=True),
            async_publish=AsyncMock(side_effect=self.publish),
            async_subscribe=AsyncMock(
                side_effect=lambda hass, topic, cb, qos: (
                    self.birth.append((topic, cb)) or Mock()
                )
            ),
            async_on_subscribe_done=Mock(
                side_effect=lambda hass, topic, qos, cb: cb() or Mock()
            ),
            is_connected=Mock(return_value=True),
            async_subscribe_connection_status=Mock(
                side_effect=lambda hass, cb: self.callbacks.append(
                    cb) or Mock()
            ),
        )
        self.client = SimpleNamespace(
            services=[], disconnect=AsyncMock(), start_notify=AsyncMock(),
            stop_notify=AsyncMock(), mtu_size=185,
        )
        self.connect = AsyncMock(return_value=self.client)
        self.receiver_instances = []
        self.advertisement_callbacks = []
        self.unavailable_callbacks = []
        self.service_info = None

        class Receiver:
            def __init__(receiver, *args, **kwargs):
                receiver.args = args
                receiver.kwargs = kwargs
                receiver.stop = Mock()
                receiver.services = []
                receiver.async_pause = AsyncMock()
                receiver.async_resume = Mock()
                receiver.async_advertisement = Mock()
                receiver.startup_diagnostics = Mock(return_value={
                    "stage": "disabled",
                })
                receiver.connection_diagnostics = Mock(return_value={
                    "connected": False, "events": [],
                })
                receiver.async_capture = AsyncMock(return_value={
                    "status": "skipped", "mode": "live",
                })
                self.receiver_instances.append(receiver)

            async def async_run(receiver):
                return None

        self.bluetooth = SimpleNamespace(
            async_ble_device_from_address=Mock(return_value=object()),
            async_last_service_info=Mock(
                side_effect=lambda hass, address, connectable: (
                    self.service_info
                )
            ),
            async_register_callback=Mock(
                side_effect=lambda hass, cb, matcher, mode: (
                    self.advertisement_callbacks.append(
                        (cb, matcher, mode)) or Mock()
                )
            ),
            async_track_unavailable=Mock(
                side_effect=lambda hass, cb, address, connectable: (
                    self.unavailable_callbacks.append(cb) or Mock()
                )
            ),
            BluetoothCallbackMatcher=dict,
            BluetoothScanningMode=SimpleNamespace(PASSIVE="passive"),
            async_scanner_count=Mock(
                side_effect=lambda hass, connectable: 2 if connectable else 3
            ),
            async_address_present=Mock(return_value=True),
        )
        self.modules = patch.dict(sys.modules, {
            "homeassistant": module("homeassistant"),
            "homeassistant.components": module(
                "homeassistant.components",
                mqtt=self.mqtt,
                bluetooth=self.bluetooth,
            ),
            "homeassistant.const": module(
                "homeassistant.const",
                Platform=SimpleNamespace(
                    SENSOR="sensor", BINARY_SENSOR="binary_sensor",
                    SWITCH="switch", BUTTON="button",
                ),
                EVENT_HOMEASSISTANT_STOP="homeassistant_stop",
            ),
            "homeassistant.core": module(
                "homeassistant.core", callback=lambda func: func
            ),
            "homeassistant.exceptions": module(
                "homeassistant.exceptions",
                ConfigEntryNotReady=BoundaryError,
                HomeAssistantError=BoundaryError,
            ),
            "homeassistant.helpers": module("homeassistant.helpers"),
            "homeassistant.loader": module(
                "homeassistant.loader",
                async_get_integration=AsyncMock(
                    return_value=SimpleNamespace(version="0.4.0")
                ),
            ),
            "homeassistant.helpers.storage": module(
                "homeassistant.helpers.storage",
                Store=Mock(side_effect=lambda hass, version, key, **kwargs: (
                    self.incident_store
                    if ".incidents." in key else self.store
                )),
            ),
            "homeassistant.helpers.event": module(
                "homeassistant.helpers.event",
                async_track_time_interval=Mock(
                    side_effect=lambda hass, cb, interval: (
                        self.intervals.append(cb) or Mock()
                    )
                ),
            ),
            "bleak": module("bleak"),
            "bleak.exc": module("bleak.exc", BleakError=BoundaryError),
            "bleak_retry_connector": module(
                "bleak_retry_connector",
                BleakClientWithServiceCache=object,
                establish_connection=self.connect,
            ),
            "custom_components.bluefire.receiver": module(
                "custom_components.bluefire.receiver",
                BlueFireReceiver=Receiver,
            ),
        })
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.hass = SimpleNamespace(
            data={},
            config_entries=SimpleNamespace(
                async_forward_entry_setups=AsyncMock(),
                async_unload_platforms=AsyncMock(return_value=True),
                async_entries=Mock(return_value=[]),
            ),
            bus=SimpleNamespace(async_listen_once=Mock(
                side_effect=lambda event, cb: (
                    self.shutdown.append(cb) or Mock()
                )
            )),
            async_create_task=lambda coro, name: self.create_task(
                None, coro, name
            ),
        )
        self.entry = SimpleNamespace(
            entry_id="test-entry",
            title="Coach adapter",
            options={},
            data={
                "vehicle_id": "coach",
                "address": "AA:BB:CC:DD:EE:01",
            },
            async_on_unload=Mock(),
            async_create_task=self.create_task,
            async_create_background_task=Mock(
                side_effect=self.create_background_task,
            ),
        )

    async def publish(self, hass, topic, payload, **kwargs):
        """Simulate broker delivery to active test subscriptions."""
        for subscribed_topic, callback in tuple(self.birth):
            if subscribed_topic == topic:
                callback(SimpleNamespace(payload=payload))

    def create_task(self, hass, coroutine, name):
        task = asyncio.create_task(coroutine, name=name)
        self.tasks.append(task)
        return task

    def create_background_task(self, hass, coroutine, name):
        self.receiver_tasks.append(name)
        task = asyncio.create_task(coroutine, name=name)
        self.background_tasks.append(task)
        return task

    async def test_setup_starts_live_receiver_without_waiting_for_ble(self):
        self.assertTrue(await async_setup_entry(self.hass, self.entry))
        self.connect.assert_not_awaited()
        self.assertEqual(self.receiver_tasks, ["BlueFire BLE receiver"])
        entries = self.hass.config_entries
        entries.async_forward_entry_setups.assert_awaited_once()
        self.assertEqual(
            entries.async_forward_entry_setups.call_args.args[1],
            ["sensor", "binary_sensor", "switch", "button"],
        )
        self.assertEqual(self.mqtt.async_publish.await_count, 6)
        self.mqtt.async_publish.assert_any_await(
            self.hass, "vehicle/coach/j1939/availability", "offline",
            qos=1, retain=True,
        )
        self.assertEqual(self.entry.async_on_unload.call_count, 8)
        self.assertEqual(len(self.receiver_instances), 1)
        self.assertEqual(
            self.receiver_instances[0].kwargs["j1587_extended"], None
        )
        self.assertFalse(
            self.receiver_instances[0].kwargs["j1708_startup"]
        )

    async def test_pending_receiver_does_not_block_startup_tasks(self):
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def receive_forever(receiver):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        receiver_class = sys.modules[
            "custom_components.bluefire.receiver"
        ].BlueFireReceiver
        with patch.object(receiver_class, "async_run", receive_forever):
            self.assertTrue(await asyncio.wait_for(
                async_setup_entry(self.hass, self.entry), 1
            ))
            await asyncio.wait_for(started.wait(), 1)
            task = self.background_tasks[0]
            try:
                self.entry.async_create_background_task.assert_called_once()
                call = self.entry.async_create_background_task.call_args
                self.assertIs(call.args[0], self.hass)
                self.assertEqual(call.args[2], "BlueFire BLE receiver")
                self.assertFalse(task.done())
                await asyncio.wait_for(asyncio.gather(*self.tasks), 1)
                self.assertNotIn(task, self.tasks)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertTrue(stopped.is_set())

    async def test_setup_restores_disabled_bluetooth_and_skips_capture(self):
        self.entry.options = {"bluetooth_enabled": False}
        self.entry.unique_id = "AA:BB:CC:DD:EE:01"
        await async_setup_entry(self.hass, self.entry)
        runtime = self.entry.runtime_data
        self.assertFalse(runtime.bluetooth_enabled)
        runtime.receiver.async_pause.assert_awaited_once()
        runtime.receiver.async_resume.assert_not_called()
        self.assertEqual(self.receiver_tasks, ["BlueFire BLE receiver"])
        api = importlib.import_module("custom_components.bluefire.diagnostics")
        result = await api.async_get_config_entry_diagnostics(
            self.hass, self.entry,
        )
        self.assertFalse(result["bluetooth_enabled"])
        self.assertEqual(result["protocol_status"], "receiver_disabled")
        self.assertEqual(result["capture"], {
            "status": "skipped", "reason": "Bluetooth is disabled",
        })
        runtime.receiver.async_capture.assert_not_awaited()
        runtime.receiver.async_resume.assert_not_called()

    async def test_setup_passes_explicit_j1708_startup_to_receiver(self):
        self.entry.data.update(j1708_startup=True, j1587_extended=True)
        self.assertTrue(await async_setup_entry(self.hass, self.entry))
        self.assertTrue(self.receiver_instances[0].kwargs["j1708_startup"])
        self.assertTrue(self.receiver_instances[0].kwargs["j1587_extended"])
        self.assertTrue(self.entry.runtime_data.bridge.j1587._j1708_polling)
        self.assertEqual(
            self.entry.runtime_data.bridge.j1587._availability_timeout, 180
        )

    async def test_setup_passes_confirmed_engine_profile_to_live_bridge(self):
        self.entry.data["engine_profile"] = "detroit_series_60_ddec_iv"
        self.assertTrue(await async_setup_entry(self.hass, self.entry))
        bridge = self.entry.runtime_data.bridge
        self.assertEqual(bridge.diagnostic_profile, "detroit_ddec_iii_iv")
        self.assertEqual(bridge.j1587.engine_profile,
                         "detroit_series_60_ddec_iv")

    async def test_missing_mqtt_client_is_retryable(self):
        self.mqtt.async_wait_for_mqtt_client.return_value = False
        with self.assertRaises(BoundaryError):
            await async_setup_entry(self.hass, self.entry)
        entries = self.hass.config_entries
        entries.async_forward_entry_setups.assert_not_awaited()
        self.mqtt.async_publish.assert_not_awaited()

    async def test_setup_with_broker_offline_waits_for_reconnect(self):
        self.mqtt.is_connected.return_value = False
        self.assertTrue(await async_setup_entry(self.hass, self.entry))
        self.mqtt.async_publish.assert_not_awaited()
        self.callbacks[-1](False)
        self.assertEqual(self.tasks, [])
        self.callbacks[-1](True)
        await asyncio.gather(*self.tasks)
        self.assertEqual(self.mqtt.async_publish.await_count, 6)

    async def test_reconnect_replays_definitions_but_no_state(self):
        await async_setup_entry(self.hass, self.entry)
        topic = "homeassistant/sensor/test/config"
        self.entry.runtime_data.bridge.discovery[topic] = "{}"
        self.mqtt.async_publish.reset_mock()
        self.callbacks[-1](True)
        await asyncio.gather(*self.tasks)
        calls = self.mqtt.async_publish.await_args_list
        self.assertEqual(len(calls), 7)
        self.assertEqual(calls[0].args[2], "offline")
        self.assertEqual(calls[4].args[1], "homeassistant/sensor/test/config")
        self.assertEqual(sum(
            "/binary_sensor/" in call.args[1] for call in calls
        ), 2)

    async def test_j1587_runtime_persists_and_rediscoveries_use_ha_mqtt(self):
        from custom_components.bluefire.protocol import J1587Report

        await async_setup_entry(self.hass, self.entry)
        bridge = self.entry.runtime_data.bridge
        await bridge.async_process_j1587(
            J1587Report(128, 190, bytes.fromhex("a0 0f"))
        )
        self.mqtt.async_publish.assert_any_await(
            self.hass, "vehicle/coach/j1587/availability", "online",
            qos=1, retain=True,
        )
        self.mqtt.async_publish.reset_mock()
        self.callbacks[-1](True)
        await asyncio.gather(*self.tasks)
        calls = self.mqtt.async_publish.await_args_list
        self.assertEqual(len(calls), 7)
        self.assertEqual(calls[-1].args[1],
                         "homeassistant/sensor/"
                         "bluefire_coach_j1587_128_190/config")
        self.assertTrue(all(
            not call.args[1].endswith("/pid/190") for call in calls
        ))
        self.connect.assert_not_awaited()

    async def test_unload_marks_offline(self):
        await async_setup_entry(self.hass, self.entry)
        self.mqtt.async_publish.reset_mock()
        self.assertTrue(await async_unload_entry(self.hass, self.entry))
        self.assertEqual(self.mqtt.async_publish.await_args.args[2], "offline")

    async def test_failed_platform_unload_preserves_runtime(self):
        await async_setup_entry(self.hass, self.entry)
        self.hass.config_entries.async_unload_platforms.return_value = False
        self.mqtt.async_publish.reset_mock()
        self.assertFalse(await async_unload_entry(self.hass, self.entry))
        self.mqtt.async_publish.assert_not_awaited()

    async def test_unload_with_disconnected_broker(self):
        await async_setup_entry(self.hass, self.entry)
        self.mqtt.is_connected.return_value = False
        self.mqtt.async_publish.reset_mock()
        self.assertTrue(await async_unload_entry(self.hass, self.entry))
        self.mqtt.async_publish.assert_not_awaited()
        record = self.store.async_save.await_args.args[0]["test-entry"]
        self.assertTrue(record["pending_offline"])
        self.mqtt.is_connected.return_value = True
        self.callbacks[0](True)
        await asyncio.gather(*self.tasks)
        calls = self.mqtt.async_publish.await_args_list
        self.assertTrue(any(
            call.args[1:3] == (
                "vehicle/coach/j1939/availability", "offline"
            )
            for call in calls
        ))
        self.assertFalse(
            self.store.async_save.await_args.args[0]["test-entry"][
                "pending_offline"
            ]
        )

    async def test_inspection_metadata_only_and_disconnects(self):
        api = importlib.import_module("custom_components.bluefire.bluetooth")
        self.client.services = [
            SimpleNamespace(uuid="service", characteristics=[
                SimpleNamespace(uuid="characteristic",
                                properties=["notify", "write"])
            ])
        ]
        result = await api.async_inspect(self.hass, "AA:BB:CC:DD:EE:FF")
        self.assertEqual(result, [{
            "uuid": "service",
            "characteristics": [{
                "uuid": "characteristic",
                "properties": ["notify", "write"],
            }],
        }])
        self.client.disconnect.assert_awaited_once()
        # The fake client intentionally offers no reads, subscriptions or
        # writes.

    async def test_inspection_offline_error_does_not_connect(self):
        api = importlib.import_module("custom_components.bluefire.bluetooth")
        self.bluetooth.async_ble_device_from_address.return_value = None
        with self.assertRaisesRegex(BoundaryError, "not visible"):
            await api.async_inspect(self.hass, "AA:BB:CC:DD:EE:FF")
        self.connect.assert_not_awaited()

    async def test_inspection_connect_failure_is_actionable(self):
        api = importlib.import_module("custom_components.bluefire.bluetooth")
        self.connect.side_effect = BoundaryError("adapter busy")
        with self.assertRaisesRegex(BoundaryError, "not used by another app"):
            await api.async_inspect(self.hass, "AA:BB:CC:DD:EE:FF")

    async def test_inspection_disconnects_on_serialization_failure(self):
        api = importlib.import_module("custom_components.bluefire.bluetooth")
        self.client.services = [object()]
        with self.assertRaises(AttributeError):
            await api.async_inspect(self.hass, "AA:BB:CC:DD:EE:FF")
        self.client.disconnect.assert_awaited_once()

    async def test_custom_birth_settings_and_prefix(self):
        self.hass.config_entries.async_entries.return_value = [
            SimpleNamespace(
                data={},
                options={
                    "discovery_prefix": "custom/ha",
                    "birth_message": {
                        "topic": "custom/status", "payload": "up",
                    },
                },
            )
        ]
        await async_setup_entry(self.hass, self.entry)
        self.assertEqual(self.birth[0][0], "custom/status")
        bridge = self.entry.runtime_data.bridge
        self.assertEqual(bridge.discovery_prefix, "custom/ha")
        bridge.discovery["custom/ha/sensor/test/config"] = "{}"
        self.mqtt.async_publish.reset_mock()
        await self.birth[0][1](SimpleNamespace(payload="online"))
        self.mqtt.async_publish.assert_not_awaited()
        await self.birth[0][1](SimpleNamespace(payload="up"))
        self.assertEqual(self.mqtt.async_publish.await_count, 5)
        self.mqtt.async_publish.assert_any_await(
            self.hass, "custom/ha/sensor/test/config", "{}",
            qos=1, retain=True,
        )

    async def test_disabled_birth_does_not_subscribe(self):
        self.hass.config_entries.async_entries.return_value = [
            SimpleNamespace(data={}, options={"birth_message": {}})
        ]
        await async_setup_entry(self.hass, self.entry)
        self.mqtt.async_subscribe.assert_not_awaited()
        self.assertEqual(self.entry.async_on_unload.call_count, 7)

    async def test_mqtt_reconnect_preserves_native_identification(self):
        from custom_components.bluefire.protocol import J1587Report

        await async_setup_entry(self.hass, self.entry)
        bridge = self.entry.runtime_data.bridge
        await bridge.async_process_j1587(
            J1587Report(128, 243, b"EXAMPLE ENGINE")
        )
        changed = Mock()
        remove = bridge.j1587.add_identification_listener(changed)
        self.mqtt.async_publish.reset_mock()
        self.callbacks[-1](True)
        await asyncio.gather(*self.tasks)
        self.assertEqual(
            bridge.j1587.identification_report(128, 243)["value"],
            "EXAMPLE ENGINE",
        )
        changed.assert_not_called()
        state, = [
            call for call in self.mqtt.async_publish.await_args_list
            if "/pid/" in call.args[1]
        ]
        self.assertTrue(state.kwargs["retain"])
        self.assertEqual(json.loads(state.args[2])["value"], "EXAMPLE ENGINE")
        await bridge.async_disconnected()
        self.assertEqual(bridge.j1587.identification_report(128, 243)["value"],
                         "EXAMPLE ENGINE")
        changed.assert_not_called()
        remove()

    async def test_restart_restores_identity_without_claiming_live_data(self):
        from copy import deepcopy
        from custom_components.bluefire.protocol import J1587Report

        await async_setup_entry(self.hass, self.entry)
        bridge = self.entry.runtime_data.bridge
        await bridge.async_process_j1587(
            J1587Report(128, 234, b"EXAMPLE SOFTWARE")
        )
        original = bridge.j1587.identification_report(128, 234)
        disk = deepcopy(self.store.async_save.await_args.args[0])
        self.store.async_load.return_value = disk
        self.hass.data.clear()
        self.mqtt.async_publish.reset_mock()
        await async_setup_entry(self.hass, self.entry)
        restored = self.entry.runtime_data.bridge
        self.assertEqual(
            restored.j1587.identification_report(128, 234), original
        )
        self.assertFalse(restored.j1587._online)
        self.assertIsNone(restored.j1587._last_frame)
        state, = [
            call for call in self.mqtt.async_publish.await_args_list
            if call.args[1] == "vehicle/coach/j1587/128/pid/234"
        ]
        self.assertEqual(json.loads(state.args[2]), original)
        self.assertTrue(state.kwargs["retain"])
        self.assertFalse(any(
            call.args[2] == "online"
            for call in self.mqtt.async_publish.await_args_list
        ))

    async def test_shutdown_withdraws_availability(self):
        await async_setup_entry(self.hass, self.entry)
        self.mqtt.async_publish.reset_mock()

        async def publish_after_stop(*args, **kwargs):
            self.receiver_instances[0].stop.assert_called_once()
            await self.publish(*args, **kwargs)

        self.mqtt.async_publish.side_effect = publish_after_stop
        await self.shutdown[0](object())
        self.assertEqual(self.mqtt.async_publish.await_count, 2)
        self.mqtt.async_publish.assert_any_await(
            self.hass, "vehicle/coach/j1939/availability", "offline",
            qos=1, retain=True,
        )
        self.mqtt.async_publish.assert_any_await(
            self.hass, "vehicle/coach/j1587/availability", "offline",
            qos=1, retain=True,
        )

    async def test_shutdown_stops_receiver_with_broker_disconnected(self):
        await async_setup_entry(self.hass, self.entry)
        self.mqtt.is_connected.return_value = False
        self.mqtt.async_publish.reset_mock()
        await self.shutdown[0](object())
        self.receiver_instances[0].stop.assert_called_once()
        self.mqtt.async_publish.assert_not_awaited()

    async def test_watchdog_calls_bridge_only_while_broker_connected(self):
        await async_setup_entry(self.hass, self.entry)
        bridge = self.entry.runtime_data.bridge
        bridge.async_check_stale = AsyncMock()
        await self.intervals[0](object())
        bridge.async_check_stale.assert_awaited_once()
        self.mqtt.is_connected.return_value = False
        await self.intervals[0](object())
        bridge.async_check_stale.assert_awaited_once()

    async def test_removal_uses_ledger_after_runtime_data_is_gone(self):
        from custom_components.bluefire.telemetry import Frame

        await async_setup_entry(self.hass, self.entry)
        await self.entry.runtime_data.bridge.async_process_frame(
            Frame(0x18F00400, bytes(8))
        )
        await async_unload_entry(self.hass, self.entry)
        del self.entry.runtime_data
        self.mqtt.async_publish.reset_mock()
        await async_remove_entry(self.hass, self.entry)
        cleared = [
            call.args[1] for call in self.mqtt.async_publish.await_args_list
            if call.args[2] == ""
        ]
        self.assertIn(
            "homeassistant/sensor/bluefire_coach_0_190/config", cleared
        )
        self.assertIn("vehicle/coach/j1939/availability", cleared)

    async def test_offline_removal_is_flushed_on_later_broker_connection(self):
        from custom_components.bluefire.telemetry import Frame

        await async_setup_entry(self.hass, self.entry)
        await self.entry.runtime_data.bridge.async_process_frame(
            Frame(0x18F00400, bytes(8))
        )
        await async_unload_entry(self.hass, self.entry)
        del self.entry.runtime_data
        self.mqtt.is_connected.return_value = False
        self.mqtt.async_publish.reset_mock()
        await async_remove_entry(self.hass, self.entry)
        self.mqtt.async_publish.assert_not_awaited()
        self.assertTrue(
            self.store.async_save.await_args.args[0]["test-entry"]["pending"]
        )
        self.mqtt.is_connected.return_value = True
        # The ledger's independent connection listener survives entry unload.
        self.callbacks[0](True)
        await asyncio.gather(*self.tasks)
        self.assertEqual(self.store.async_save.await_args.args[0], {})

    async def test_removal_without_mqtt_client_keeps_pending_cleanup(self):
        await async_setup_entry(self.hass, self.entry)
        del self.entry.runtime_data
        self.mqtt.is_connected.side_effect = KeyError("mqtt")
        self.mqtt.async_publish.reset_mock()
        await async_remove_entry(self.hass, self.entry)
        self.mqtt.async_publish.assert_not_awaited()
        self.assertTrue(
            self.store.async_save.await_args.args[0]["test-entry"]["pending"]
        )

    def ble_entry(self):
        self.entry.data["address"] = "AA:BB:CC:DD:EE:FF"
        self.entry.unique_id = "AA:BB:CC:DD:EE:FF"
        self.entry.options = {}
        self.service_info = SimpleNamespace(
            name="BlueFire LE", rssi=-71, tx_power=None, source="hci0",
            connectable=True, time=0.0, service_uuids=["b65d50ef"],
            manufacturer_data={65535: b"\x01\x02"},
            service_data={"b65d50ef": b"\x03"},
        )

    def notify_client(self, notifications, *, failing=()):
        """Deliver notifications as soon as each characteristic subscribes."""
        def characteristic(uuid, handle, properties):
            return SimpleNamespace(
                uuid=uuid, handle=handle, properties=properties
            )

        self.client.services = [SimpleNamespace(
            uuid="service", characteristics=[
                characteristic("j1939", 12, ["notify"]),
                characteristic("j1708", 15, ["indicate"]),
                characteristic("write", 18, ["write"]),
            ],
        )]

        async def start_notify(char, callback):
            if char.uuid in failing:
                raise BoundaryError("subscribe refused")
            for uuid, data in notifications:
                if uuid == char.uuid:
                    callback(char, bytearray(data))

        self.client.start_notify.side_effect = start_notify

    async def test_passive_advertisements_track_rssi_without_connecting(self):
        self.ble_entry()
        self.service_info.time = monotonic() - 60
        await async_setup_entry(self.hass, self.entry)
        health = self.entry.runtime_data.health
        self.assertEqual(health.rssi, -71)
        self.assertGreaterEqual(
            (datetime.now(timezone.utc) - health.last_advertisement)
            .total_seconds(),
            59,
        )
        callback, matcher, mode = self.advertisement_callbacks[0]
        self.assertEqual(matcher, {
            "address": "AA:BB:CC:DD:EE:FF", "connectable": False,
        })
        self.assertEqual(mode, "passive")
        callback(SimpleNamespace(rssi=-60, source="proxy"), "change")
        self.assertEqual((health.rssi, health.source), (-60, "proxy"))
        receiver = self.receiver_instances[0]
        receiver.async_advertisement.assert_not_called()
        connectable, matcher, mode = self.advertisement_callbacks[1]
        self.assertEqual(matcher, {
            "address": "AA:BB:CC:DD:EE:FF", "connectable": True,
        })
        self.assertEqual(mode, "passive")
        connectable(SimpleNamespace(), "change")
        receiver.async_advertisement.assert_called_once_with()
        self.unavailable_callbacks[0](SimpleNamespace())
        self.assertFalse(health.present)
        self.assertIsNone(health.rssi)
        self.connect.assert_not_awaited()

    async def test_mqtt_publish_success_and_failure_are_counted(self):
        await async_setup_entry(self.hass, self.entry)
        runtime = self.entry.runtime_data
        published = runtime.health.counters["mqtt_published"]
        self.assertGreater(published, 0)
        self.mqtt.async_publish.side_effect = BoundaryError("broker down")
        with self.assertRaises(BoundaryError):
            await runtime.bridge.publish("topic", "payload", False)
        self.assertEqual(runtime.health.counters["mqtt_errors"], 1)
        self.assertEqual(
            runtime.health.counters["mqtt_published"], published
        )

    async def test_mqtt_publish_timeout_is_reported(self):
        await async_setup_entry(self.hass, self.entry)
        runtime = self.entry.runtime_data

        async def never_publish(*_args, **_kwargs):
            await asyncio.Event().wait()

        self.mqtt.async_publish.side_effect = never_publish
        with patch("custom_components.bluefire.MQTT_PUBLISH_TIMEOUT", 0.01):
            with self.assertRaisesRegex(BoundaryError, "timed out"):
                await runtime.bridge.publish("test/topic", "payload", False)
        self.assertEqual(runtime.health.counters["mqtt_errors"], 1)

    async def test_capture_records_raw_notifications_and_failures(self):
        api = importlib.import_module("custom_components.bluefire.bluetooth")
        heartbeat = packet(b"\xff")
        self.notify_client(
            [("j1939", heartbeat[:2]), ("j1939", heartbeat[2:])],
            failing=("j1708",),
        )
        result = await api.async_capture(self.hass, "AA:BB:CC:DD:EE:FF", 0)
        self.assertEqual(
            [item["data"] for item in result["notifications"]],
            [heartbeat[:2], heartbeat[2:]],
        )
        self.assertEqual(result["subscribed"], [{
            "service": "service", "characteristic": "j1939", "handle": 12,
        }])
        self.assertEqual(
            result["subscribe_failures"][0]["error"], "subscribe refused"
        )
        self.assertEqual(result["mtu"], 185)
        self.assertEqual(
            result["services"][0]["characteristics"][0]["handle"], 12
        )
        self.client.stop_notify.assert_awaited_once()
        self.client.disconnect.assert_awaited_once()

    async def test_capture_bounds_notifications_and_ignores_stop_errors(self):
        api = importlib.import_module("custom_components.bluefire.bluetooth")
        self.notify_client([
            ("j1939", b"\x00"), ("j1939", b"\x00\x01"),
            ("j1939", b"\x00\x01\x02"),
        ])
        self.client.stop_notify.side_effect = BoundaryError("gone")
        with patch.object(api, "MAX_CAPTURE_NOTIFICATIONS", 2):
            result = await api.async_capture(self.hass, "AA:BB", 0)
        self.assertEqual(len(result["notifications"]), 2)
        self.assertEqual(result["dropped_notifications"], 1)
        self.assertEqual(result["received_notifications"], 3)
        self.assertEqual(result["received_bytes"], 6)
        self.assertIsNotNone(result["last_received"])
        self.client.disconnect.assert_awaited_once()

    async def test_capture_disconnects_when_unsubscribe_times_out(self):
        api = importlib.import_module("custom_components.bluefire.bluetooth")
        self.notify_client([("j1939", b"\x00")])
        self.client.stop_notify.side_effect = TimeoutError("cleanup timeout")

        with self.assertRaisesRegex(BoundaryError, "cleanup timeout"):
            await api.async_capture(self.hass, "AA:BB", 0)

        self.client.disconnect.assert_awaited_once()

    async def test_capture_failures_are_actionable(self):
        api = importlib.import_module("custom_components.bluefire.bluetooth")
        self.connect.side_effect = BoundaryError("adapter busy")
        with self.assertRaisesRegex(BoundaryError, "adapter busy"):
            await api.async_capture(self.hass, "AA:BB", 0)
        self.bluetooth.async_ble_device_from_address.return_value = None
        with self.assertRaisesRegex(BoundaryError, "not visible"):
            await api.async_capture(self.hass, "AA:BB", 0)

    async def test_diagnostics_dump_state_and_capture_raw_data(self):
        api = importlib.import_module("custom_components.bluefire.diagnostics")
        self.ble_entry()
        await async_setup_entry(self.hass, self.entry)
        self.entry.runtime_data.receiver = None
        pgn = packet(bytes([151, 0, 0xF0, 0x04, 3, 0, 8]) + bytes(8))
        self.notify_client([
            ("j1939", packet(b"\xff")), ("j1939", pgn),
            ("j1939", packet(b"\x07\x01")), ("j1708", b"\x00\x01\x00"),
        ])
        with patch.object(api, "CAPTURE_SECONDS", 0):
            result = await api.async_get_config_entry_diagnostics(
                self.hass, self.entry
            )
        self.assertEqual(result["entry"]["data"]["address"],
                         "AA:BB:CC:DD:EE:FF")
        self.assertEqual(result["integration_version"], "0.4.0")
        self.assertEqual(
            result["startup_before_capture"], None
        )
        self.assertTrue(result["mqtt"]["connected"])
        self.assertEqual(
            result["mqtt"]["ledger"]["record"]["vehicle_id"], "coach"
        )
        self.assertEqual(result["bridge"]["vehicle_id"], "coach")
        self.assertEqual(result["bluetooth"]["scanner_count"], 3)
        advertisement = result["bluetooth"]["last_advertisement"]
        self.assertEqual(advertisement["rssi"], -71)
        self.assertEqual(advertisement["manufacturer_data"], {"65535": "0102"})
        capture = result["capture"]
        self.assertEqual(capture["status"], "completed")
        self.assertEqual(
            [item["hex"] for item in capture["notifications"]][:2],
            [packet(b"\xff").hex(), pgn.hex()],
        )
        stream = capture["analysis"]["totals"]["stream"]
        self.assertEqual(stream["packets"], 3)
        self.assertEqual(stream["heartbeats"], 1)
        self.assertEqual(stream["pgn_reports"], 1)
        self.assertEqual(stream["unknown_commands"], 0)
        self.assertEqual(stream["framing_errors"], 1)
        counters = result["health"]["counters"]
        self.assertEqual(counters["notifications"], 4)
        self.assertEqual(counters["captures"], 1)
        self.assertEqual(
            result["health_before_capture"]["counters"]["captures"], 0
        )
        self.assertFalse(self.entry.runtime_data.inspecting)
        self.assertNotIn("data", capture["notifications"][0])

    async def test_diagnostics_observe_receiver_without_reconnecting(
        self,
    ):
        api = importlib.import_module("custom_components.bluefire.diagnostics")
        self.ble_entry()
        await async_setup_entry(self.hass, self.entry)
        receiver = self.entry.runtime_data.receiver
        receiver.async_capture.return_value = {
            "status": "completed", "mode": "live",
            "received_notifications": 4,
        }
        receiver.startup_diagnostics.side_effect = [
            {"stage": "subscribing"}, {"stage": "ready"},
        ]
        result = await api.async_get_config_entry_diagnostics(
            self.hass, self.entry
        )
        self.assertEqual(result["capture"]["mode"], "live")
        self.assertEqual(result["startup_before_capture"]["stage"],
                         "subscribing")
        self.assertEqual(result["startup"]["stage"], "ready")
        self.assertLessEqual(result["generated_at"], result["completed_at"])
        self.assertEqual(result["receiver_before_capture"]["events"], [])
        self.assertEqual(result["receiver"]["events"], [])
        receiver.async_capture.assert_awaited_once_with(api.CAPTURE_SECONDS)
        receiver.async_pause.assert_not_awaited()
        receiver.async_resume.assert_not_called()
        self.connect.assert_not_awaited()
        self.assertFalse(self.entry.runtime_data.inspecting)

    async def test_live_diagnostic_failure_releases_busy_flag(self):
        api = importlib.import_module("custom_components.bluefire.diagnostics")
        self.ble_entry()
        await async_setup_entry(self.hass, self.entry)
        receiver = self.entry.runtime_data.receiver
        receiver.async_capture.side_effect = BoundaryError("capture busy")
        result = await api.async_get_config_entry_diagnostics(
            self.hass, self.entry
        )
        self.assertEqual(result["capture"]["status"], "failed")
        self.assertFalse(self.entry.runtime_data.inspecting)
        receiver.async_pause.assert_not_awaited()

    async def test_diagnostics_report_busy_failed_and_missing_address(self):
        api = importlib.import_module("custom_components.bluefire.diagnostics")
        await async_setup_entry(self.hass, self.entry)
        self.entry.options = {}
        self.entry.unique_id = None
        self.entry.data.pop("address")
        result = await api.async_get_config_entry_diagnostics(
            self.hass, self.entry
        )
        self.assertIsNone(result["bluetooth"])
        self.assertEqual(result["capture"]["status"], "skipped")
        self.ble_entry()
        self.entry.runtime_data.receiver = None
        self.service_info = None
        self.entry.runtime_data.inspecting = True
        result = await api.async_get_config_entry_diagnostics(
            self.hass, self.entry
        )
        self.assertIn("running", result["capture"]["reason"])
        self.assertIsNone(result["bluetooth"]["last_advertisement"])
        self.entry.runtime_data.inspecting = False
        self.connect.side_effect = BoundaryError("adapter busy")
        result = await api.async_get_config_entry_diagnostics(
            self.hass, self.entry
        )
        self.assertEqual(result["capture"]["status"], "failed")
        self.assertEqual(
            result["health"]["counters"]["connection_errors"], 1
        )
        self.assertFalse(self.entry.runtime_data.inspecting)
        self.hass.data.clear()
        result = await api.async_get_config_entry_diagnostics(
            self.hass, self.entry
        )
        self.assertIsNone(result["mqtt"]["ledger"])
