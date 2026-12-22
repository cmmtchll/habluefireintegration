"""Bounded, entry-local incident evidence; never a continuous packet log."""

import asyncio
from collections import deque
from copy import deepcopy
from datetime import datetime, timezone
import json
import logging
from time import monotonic

_LOGGER = logging.getLogger(__name__)
INCIDENT_LIMIT = 10
INCIDENT_BYTES = 512 * 1024
BEFORE_LIMIT = 32
AFTER_LIMIT = 8
SAVE_DELAY = 1
OBSERVATION_SAVE_DELAY = 60
OBSERVATION_LIMIT = 512
SESSION_LIMIT = 50
OUTAGE_LIMIT = 20
BRIEF_RECOVERY_SECONDS = 60


class IncidentJournal:
    """Freeze pre/post-event metadata and delegate writes to HA storage."""

    def __init__(self, store, *, raw_enabled=False):
        self.store = store
        self.raw_enabled = raw_enabled
        self._records = []
        self._recent = deque(maxlen=BEFORE_LIMIT)
        self._active = None
        self._dirty = False
        self._dropped = 0
        self._removed = False
        self._revision = 0
        self._lock = asyncio.Lock()
        self._save_scheduled = False
        self._save_due = 0
        self._observed = {}
        self._observations_dropped = 0
        self._sessions = []
        self._outages = []
        self._discovery = None
        self._adapter_state = None

    async def async_load(self):
        data = await self.store.async_load()
        if data is not None:
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("incidents"), list)
                or type(data.get("dropped_oversized", 0)) is not int
                or data.get("dropped_oversized", 0) < 0
                or any(
                    not isinstance(item, dict)
                    or not isinstance(item.get("context"), dict)
                    or not isinstance(item.get("triggers"), list)
                    or any(not isinstance(kind, str)
                           for kind in item["triggers"])
                    or any(
                        not isinstance(item.get(window), list)
                        or len(item[window]) > limit
                        or any(not isinstance(note, dict)
                               for note in item[window])
                        for window, limit in (
                            ("before", BEFORE_LIMIT), ("after", AFTER_LIMIT),
                        )
                    )
                    for item in data["incidents"]
                )
            ):
                raise ValueError("Invalid BlueFire incident journal")
            self._records = deepcopy(data["incidents"])
            self._dropped = data.get("dropped_oversized", 0)
            observed = data.get("observed_parameters", [])
            sessions = data.get("sessions", [])
            outages = data.get("outages", [])
            discovery = data.get("last_discovery")
            dropped = data.get("observations_dropped", 0)
            adapter = data.get("adapter_state")
            if (
                not isinstance(observed, list)
                or any(
                    not isinstance(item, dict)
                    or type(item.get("mid")) is not int
                    or not 128 <= item["mid"] <= 255
                    or type(item.get("pid")) is not int
                    or not 0 <= item["pid"] <= 1023
                    or type(item.get("reports")) is not int
                    or item["reports"] < 0
                    or not isinstance(item.get("first_seen"), str)
                    or not isinstance(item.get("last_seen"), str)
                    for item in observed
                )
                or not isinstance(sessions, list)
                or any(not isinstance(item, dict)
                       or not isinstance(item.get("started_at"), str)
                       for item in sessions)
                or not isinstance(outages, list)
                or any(not isinstance(item, dict)
                       or not isinstance(item.get("started_at"), str)
                       or type(item.get("failed_attempts")) is not int
                       or item["failed_attempts"] < 0
                       or "recovered_at" not in item
                       or item["recovered_at"] is not None
                       and not isinstance(item["recovered_at"], str)
                       for item in outages)
                or discovery is not None and not isinstance(discovery, dict)
                or type(dropped) is not int or dropped < 0
                or adapter is not None and not isinstance(adapter, dict)
            ):
                raise ValueError("Invalid BlueFire recovery inventory")
            self._observed = {
                (item["mid"], item["pid"]): deepcopy(item)
                for item in observed[-OBSERVATION_LIMIT:]
            }
            self._observations_dropped = dropped
            self._sessions = deepcopy(sessions[-SESSION_LIMIT:])
            self._outages = deepcopy(outages[-OUTAGE_LIMIT:])
            self._discovery = deepcopy(discovery)
            self._adapter_state = deepcopy(adapter)
        if not self.raw_enabled:
            for record in self._records:
                for note in record.get("before", []) + record.get("after", []):
                    if note.pop("raw_reports", None) is not None:
                        self._dirty = True
        self._trim()
        if self._dirty:
            await self.async_flush()

    def new_session(self):
        """Do not join evidence from distinct BLE connections."""
        self._recent.clear()
        self._active = None

    def observe(self, notification):
        if self._removed:
            return
        note = deepcopy(notification)
        if not self.raw_enabled:
            note.pop("raw_reports", None)
        self._recent.append(note)
        if self._active is not None:
            self._active["after"].append(deepcopy(note))
            if len(self._active["after"]) >= AFTER_LIMIT:
                self._active = None
            self._changed()

    def observe_parameter(self, mid, pid):
        """Retain support evidence, never parameter values or raw reports."""
        if self._removed:
            return
        key = (mid, pid)
        now = datetime.now(timezone.utc).isoformat()
        if key not in self._observed:
            if len(self._observed) >= OBSERVATION_LIMIT:
                del self._observed[next(iter(self._observed))]
                self._observations_dropped += 1
            self._observed[key] = {
                "mid": mid, "pid": pid, "first_seen": now,
                "last_seen": now, "reports": 0,
            }
        record = self._observed[key]
        record["last_seen"] = now
        record["reports"] += 1
        self._changed(delay=OBSERVATION_SAVE_DELAY)

    def observed_parameters(self):
        return deepcopy(list(self._observed.values()))

    def session_update(self, record):
        """Preserve compact timelines separately from incident windows."""
        if self._removed:
            return
        startup = record.get("startup")
        if startup is not None and startup.get("stage") == "ready":
            self._adapter_state = {
                key: deepcopy(startup.get(key)) for key in (
                    "profile", "firmware", "j1708_available",
                    "subscriptions_sent",
                )
            }
            self._adapter_state["observed_at"] = record.get("ready_at")
        item = {
            key: deepcopy(record.get(key))
            for key in (
                "attempt", "started_at", "connected_at", "ready_at",
                "first_data_at", "first_published_at", "ended_at", "end_event",
                "retry_delay_s", "connection_path",
            )
        }
        item["reason"] = (
            str(record["reason"])[:512] if record.get("reason") else None
        )
        previous = next(
            (s for s in self._sessions
             if s["started_at"] == item["started_at"]), None,
        )
        if previous is None:
            previous = {}
            self._sessions.append(previous)
        ended = item["ended_at"] and not previous.get("ended_at")
        published = (
            item["first_published_at"]
            and not previous.get("first_published_at")
        )
        previous.update(item)
        del self._sessions[:-SESSION_LIMIT]
        if ended and item["end_event"] == "disconnected" and (
            item["reason"] not in (
                "Receiver stopped", "Receiver task cancelled",
            )
        ):
            if self._outages and item["first_published_at"] and (
                self._outages[-1]["recovered_at"]
                == item["first_published_at"]
            ) and (
                datetime.fromisoformat(item["ended_at"])
                - datetime.fromisoformat(item["first_published_at"])
            ).total_seconds() < BRIEF_RECOVERY_SECONDS:
                self._outages[-1]["recovered_at"] = None
                self._outages[-1]["brief_recoveries"] = (
                    self._outages[-1].get("brief_recoveries", 0) + 1
                )
            if not self._outages or self._outages[-1]["recovered_at"]:
                self._outages.append({
                    "started_at": item["ended_at"],
                    "first_reason": item["reason"],
                    "last_reason": item["reason"],
                    "failed_attempts": 0,
                    "brief_recoveries": 0,
                    "recovered_at": None,
                })
                del self._outages[:-OUTAGE_LIMIT]
            self._outages[-1]["last_reason"] = item["reason"]
            self._outages[-1]["failed_attempts"] += 1
        if published and self._outages and (
            self._outages[-1]["recovered_at"] is None
        ):
            self._outages[-1]["recovered_at"] = item["first_published_at"]
            self._outages[-1].setdefault(
                "first_recovered_at", item["first_published_at"],
            )
        self._changed()

    def discovery_completed(self, report):
        """Save scan provenance/errors, not returned VINs or raw values."""
        if self._removed:
            return
        self._discovery = {
            key: deepcopy(report[key]) for key in (
                "mode", "status", "started_at", "completed_at",
                "attempted_pids", "pending_pids", "errors",
                "readings_truncated",
            ) if key in report
        }
        self._changed()

    def adapter_state(self):
        return deepcopy(self._adapter_state)

    def record(self, kind, context):
        """Coalesce a burst into one incident until its post-window is full."""
        if self._removed:
            return
        if self._active is not None:
            if kind not in self._active["triggers"]:
                self._active["triggers"].append(kind)
            self._active["latest_context"] = deepcopy(context)
        else:
            self._active = {
                "time": datetime.now(timezone.utc).isoformat(),
                "triggers": [kind],
                "context": deepcopy(context),
                "before": deepcopy(list(self._recent)),
                "after": [],
            }
            self._records.append(self._active)
        self._changed()

    def _trim(self, *, measure_size=True):
        while len(self._records) > INCIDENT_LIMIT:
            self._records.pop(0)
            self._dirty = True
        if not measure_size:
            return
        while len(json.dumps(
            self._payload(), ensure_ascii=True,
        ).encode("utf-8")) > INCIDENT_BYTES:
            if self._records:
                removed = self._records.pop(0)
                if removed is self._active:
                    self._active = None
                self._dropped += 1
            elif self._sessions:
                self._sessions.pop(0)
            elif self._observed:
                del self._observed[next(iter(self._observed))]
                self._observations_dropped += 1
            elif self._outages:
                self._outages.pop(0)
            elif self._discovery is not None:
                self._discovery = None
            elif self._adapter_state is not None:
                self._adapter_state = None
            else:
                break
            self._dirty = True
            _LOGGER.warning("BlueFire incident journal size limit reached")

    def finish_session(self, context):
        if (
            not self._removed and self._records
            and self._records[-1]["context"].get("attempt")
            == context.get("attempt")
        ):
            self._records[-1]["final_context"] = deepcopy(context)
            self._records[-1]["completed_at"] = (
                datetime.now(timezone.utc).isoformat()
            )
            self._active = None
            self._changed()

    def _changed(self, *, delay=SAVE_DELAY):
        self._revision += 1
        self._dirty = True
        self._trim(measure_size=False)
        due = monotonic() + delay
        if not self._save_scheduled or due < self._save_due:
            self._save_scheduled = True
            self._save_due = due
            self.store.async_delay_save(self._delayed_data, delay)

    def _delayed_data(self):
        self._save_scheduled = False
        return self._data()

    def _data(self):
        self._trim()
        return deepcopy(self._payload())

    def _payload(self):
        return {
            "incidents": self._records,
            "dropped_oversized": self._dropped,
            "observed_parameters": list(self._observed.values()),
            "observations_dropped": self._observations_dropped,
            "sessions": self._sessions,
            "outages": self._outages,
            "last_discovery": self._discovery,
            "adapter_state": self._adapter_state,
        }

    def diagnostics(self):
        return {
            "raw_enabled": self.raw_enabled,
            "raw_policy": "checksum-valid telemetry only; no startup/controls",
            "incident_limit": INCIDENT_LIMIT,
            "byte_limit": INCIDENT_BYTES,
            "before_limit": BEFORE_LIMIT,
            "after_limit": AFTER_LIMIT,
            "session_limit": SESSION_LIMIT,
            "observation_limit": OBSERVATION_LIMIT,
            "dropped_oversized": self._dropped,
            **self._data(),
        }

    async def async_flush(self):
        async with self._lock:
            while self._dirty and not self._removed:
                revision = self._revision
                self._save_scheduled = False
                await self.store.async_save(self._data())
                self._dirty = self._revision != revision

    async def async_remove(self):
        self._removed = True
        async with self._lock:
            await self.store.async_remove()
            self._records.clear()
            self._sessions.clear()
            self._outages.clear()
            self._observed.clear()
            self._discovery = None
            self._adapter_state = None
            self.new_session()
            self._dirty = False
            self._save_scheduled = False


def incident_store(hass, entry_id):
    """Use the entry identity, not its mutable MAC or vehicle name."""
    from homeassistant.helpers.storage import Store

    return Store(
        hass, 1, f"bluefire.incidents.{entry_id}",
        private=True, atomic_writes=True,
    )
