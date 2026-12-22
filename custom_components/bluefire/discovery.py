"""Honest, bounded capability inventory, not arbitrary operation probing."""

from .catalog import lookup
from .const import J1708_READ_ACTIONS
from .j1587 import ENTITIES, READABLE_PIDS
from .signals import SIGNALS


def inventory(receiver):
    """Separate observed vehicle support from local implementation support."""
    observations = {}
    if receiver.incidents is not None:
        observations.update({
            (item["mid"], item["pid"]): item
            for item in receiver.incidents.observed_parameters()
        })
    for key, item in receiver._observed_parameters.items():
        observations.setdefault(key, item.copy())
    controllers = {}
    session = receiver._connection_record
    for (mid, pid), item in sorted(observations.items()):
        controller = controllers.setdefault(mid, {
            "mid": mid, "description": lookup("mid", mid),
            "identity_basis": "observed_source_not_verified_hardware",
            "parameters": [],
        })
        current = receiver._observed_parameters.get((mid, pid), {})
        controller["parameters"].append({
            **item, "parameter": lookup("pid", pid),
            "observed_this_session": bool(
                session is not None and current.get("session_started_at")
                == session["started_at"]
            ),
        })
    startup = receiver._startup
    bridge = receiver.bridge.diagnostics()
    known_j1939 = bridge.get("known_signals", [])
    return {
        "controllers": list(controllers.values()),
        "cached_telemetry": {
            "basis": "existing_bridge_and_discovery_ownership_not_new_reads",
            "j1939_known_signal_ids": known_j1939[:512],
            "j1939_signal_ids_truncated": len(known_j1939) > 512,
            "j1587_controller_identification": bridge.get(
                "j1587", {},
            ).get("controller_identification", {}),
        },
        "implementation": {
            "controller_filter_mid": 0,
            "controller_filter_meaning": "all responding controllers",
            "parameters": [
                {
                    "pid": pid, "description": lookup("pid", pid),
                    "passive_filter": pid in {p.pid for p in ENTITIES},
                    "read_allowed": True,
                    "vehicle_support": "unknown_unless_observed",
                }
                for pid in sorted(READABLE_PIDS)
            ],
            "actions": [
                *J1708_READ_ACTIONS, "read_parameter", "discover_adapter",
                "reconnect_bluetooth", "inspect_adapter",
                "capture_notifications", "cleanup_mqtt",
            ],
            "active_discovery_operations": [
                "allowlisted_one_shot_pid_read",
                "restore_existing_passive_pid_filter",
            ],
            "adapter_operations": [
                {"command": command, "operation": operation,
                 "basis": "implemented_path_not_device_enumeration",
                 "used_by_discovery": command == 155}
                for command, operation in (
                    (0, "legacy_version_read"),
                    (7, "j1708_availability_read"),
                    (8, "application_connected"),
                    (9, "client_compatibility"),
                    (130, "legacy_unsecured_authentication"),
                    (150, "legacy_platform_compatibility"),
                    (151, "j1939_report_receive"),
                    (153, "report_stream_start_stop"),
                    (154, "j1587_report_receive"),
                    (155, "allowlisted_pid_filter_and_read"),
                    (169, "unsecured_authentication"),
                    (171, "legacy_unsecured_authentication"),
                    (174, "obd_report_receive"),
                    (206, "adapter_variables_read"),
                    (255, "heartbeat_receive"),
                )
            ],
            "settings_writes": False,
            "vehicle_control": False,
            "j1939": {
                "active_discovery_available": False,
                "decoder_parameters": [
                    {"spn": signal.spn, "pgn": signal.pgn,
                     "name": signal.name, "unit": signal.unit}
                    for signal in SIGNALS
                ],
                "diagnostic_pgns": [65226, 65227],
            },
            "obd": {
                "mode": "passive_report_envelopes",
                "active_discovery_available": False,
            },
        },
        "adapter": {
            "connected": receiver.connected,
            "gatt_services": receiver.services,
            "settings_source": "cached_validated_startup_not_full_settings",
            "startup": startup.diagnostics() if startup is not None else None,
            "last_validated_startup": (
                receiver.incidents.adapter_state()
                if receiver.incidents is not None else None
            ),
        },
        "limitations": [
            "Not an exhaustive vendor or vehicle capability enumeration.",
            "Unobserved/no-response parameters are unknown, not absent.",
            "No unknown commands, setting changes, or vehicle control probes.",
            "Cached observations can predate the current BLE session.",
            "GATT is cached; discovery never opens another BLE link.",
            "Undecoded adapter settings and operations are not enumerated.",
            "Active inventory reads are J1708 only, not J1939/OBD probing.",
        ],
    }
