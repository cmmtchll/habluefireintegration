# Troubleshooting and diagnostics

[Home](../README.md) · [Setup](getting-started.md) · [J1708 startup](j1708.md)

> **Diagnostics are unredacted.** Downloads and captures can contain Bluetooth
> MACs, vehicle identifiers, VINs, serial numbers, and location-related data.
> Review them before sharing; do not commit raw captures.

## Start with the symptom

| Symptom | Check |
| --- | --- |
| No nearby devices | Adapter power/range, a connectable HA scanner/proxy, and competing BLE apps; use manual setup only if you know the real adapter MAC |
| Setup waits for MQTT | Configure HA's MQTT integration and broker first; BlueFire retries when HA's MQTT client becomes available |
| HA startup times out waiting on `BlueFire BLE receiver` | Update BlueFire and restart HA; the receiver must run as a config-entry background task, not startup work |
| `receiver_enabled`, but no measurements | This is an enabled-state indicator, not success; inspect receiver/startup state and protocol last-data timestamps |
| Connected, only heartbeats | Heartbeats prove transport reception, not bus data; check firmware format and whether unsecured J1708 startup is intentionally enabled |
| Startup `ready`, but telemetry offline | `ready` only confirms report setup; the ECU must actually send a valid supported report |
| Initial J1708 availability is false | This is logged but does not block passive setup; it is not itself a disconnect condition |
| Only some sensors appear | Decoder support does not imply ECU broadcast support; use a supported manual J1708 read where appropriate |
| Values disappear or show disconnected | Inspect per-protocol freshness, per-sensor expiry, last-data timestamps, and receiver history; other traffic cannot keep a missing measurement fresh |
| Totals/text remain visible offline | Expected for retained last-known counters and identification; inspect `last_observed` |
| Repeated reconnects | Check connection history, startup deadlines/rejections, receive-stream errors, scanner visibility, and competing connections |
| Entities missing after upgrade | Restart after replacing files; reload the updated entry to republish discovery and add new diagnostic entities |

No response to a read is not proof of an absent sensor, and no fault response is
not a clean bill of health. See [read semantics](j1708.md#responses-and-errors)
and [MQTT freshness](mqtt.md#delivery-and-freshness).

## Download diagnostics

Open **Settings → Devices & services → BlueFire → ⋮ → Download diagnostics**.
The download observes the existing EZ subscriptions for up to **20 seconds**
without pausing the receiver, disconnecting, reauthenticating, or sending
extra BLE commands. Startup, polling, probes, and normal publishing continue.

| Section | What to inspect |
| --- | --- |
| Config entry | Data/options, MAC, vehicle ID, integration version, and protocol status |
| MQTT / bridge | Connection/discovery settings, durable ownership record, online state, frame age, known signals, and topics for both protocols |
| Bluetooth | Scanner/connectable counts, visibility, last advertisement, name, RSSI, TX power, source scanner/proxy, service UUIDs, manufacturer/service data |
| `health_before_capture` / `health` | Receive/error counters, RSSI history, recent errors, and capture summary |
| `startup_before_capture` / `startup` | Startup state before/after capture: stage, firmware, expected command, initial J1708 availability, subscriptions, session error, and keepalive counters |
| `receiver_before_capture` / `receiver` | Live state, retry delay, notification time, recent events, and connection history |
| Capture and analysis | Notification bytes, framing/parse errors, report tallies, sample decoded records, rates, gaps, and length histogram |

No subscribed session means the raw capture is `skipped`; it does not open a
new connection. If another inspection/capture owns BLE, the file still includes
other state and explains the skip. A capture ends early on session disconnect
(`connection_lost`) rather than combining fragments from different connections.
`generated_at` and `completed_at` bound the whole download. Live captures also
include `started_at`, `stopped_at`, and `completed_at`, separating observation
from analysis. The receiver records `capture_started` / `capture_stopped` events
so a later download can correlate a subsequent disconnect with collection.

Notifications include offset time, characteristic UUID/handle, length, and hex
payload. The capture is bounded to **5,000 notifications**, with
`dropped_notifications` reporting overflow.

### Persistent incident history

Version 0.9.7 automatically retains an entry-local journal of the latest **10
incidents**, capped at **512 KiB**, in Home Assistant's `.storage` directory.
`incident_history` in diagnostics includes that journal even when BLE is offline.
It survives entry reloads and HA restarts and is deleted on entry removal.
Atomic incident/session writes are coalesced on a one-second delay;
orderly unload and shutdown flush pending changes. An abrupt power loss can
lose pending evidence, normally about one second for failures/session changes
and up to one minute for parameter-observation updates. Storage failures surface
through Home Assistant storage logging or propagated exceptions.

The same byte-limited journal also retains **50 compact session timelines**,
**20 grouped outages**, up to **512 observed MID/PID pairs**, the last validated
startup summary, and the latest active discovery's progress/errors. Repeated
offline failures increment the current outage rather than overwriting its
original cause. An outage closes on the first successful telemetry publication,
not merely on BLE subscription or startup readiness. Session records distinguish
first valid telemetry received from first successful publication. A later
failure opens a new outage. If that first-publication recovery fails again
within 60 seconds, it reopens the existing outage and increments
`brief_recoveries`, preserving the original cause across repeated short bursts.
First publication is a provisional recovery marker, not proof of stability.
Parameter observations store IDs, counts, and first/last-seen times, not values.
Discovery persistence excludes returned values, VINs, and raw responses.
Observation updates cannot postpone a pending incident save, and an incident
expedites a pending observation save. These fields survive reloads/restarts.

Framing errors, queue overflow, stalled/failed writes and connection failures
freeze up to **32 preceding notifications** and **8 following notifications**.
Each notification records sequence, UTC time, byte range within the session,
length/previous length, gap, pending bytes, command numbers, framing-error
offsets, discarded-byte totals and confirmed resynchronization positions.
Startup command summaries contain no response payloads.

Incidents retain the initial context, the latest coalesced failure context, and
final cleanup results when a failed session ends. They include disconnect
callback timestamps, advertisement RSSI/source, PID/MID/request mode and interval
for subscription writes, lock wait/I/O timing, queue delay, MQTT processing
state/timing, connection path and cached GATT properties. Reported MTU is
explicitly unverified because some backends return a default;
actual connection parameters and HCI disconnect
reason remain unknown. Collection makes no additional BLE requests.

Persistence is **metadata-only by default**. In **Reconfigure**, opt into
**Store raw telemetry in diagnostic incidents** to retain up to four complete,
checksum-valid telemetry bodies per recorded notification. These can contain
VINs and other vehicle identifiers. Startup, authentication, control payloads,
corrupt bytes and unclassified fragments are never persisted as raw snippets.
Disabling the option removes previously stored snippets on reload.
This setting controls persistence only: explicitly requested diagnostic downloads
and standalone captures remain unredacted.

Analysis compares stream and padded-notification framing per characteristic.
It includes packet counts, errors, decode rate, command/PGN/J1587/OBD tallies,
known-PGN labels, firmware formats that parse, samples, timing, and lengths.
`selected_framing` identifies the mode explaining the data with fewer errors.
This diagnostic comparison does not choose or change the live firmware format.

A capture can start/end mid-packet. Its independent analysis can report boundary
errors without adding them to live receiver health. Observation does not count
traffic twice, publish extra MQTT data, or change telemetry availability.

## Read connection history

Receiver snapshots include the latest **20 connection events** with UTC
timestamps and failure reasons. Connection establishment has a **30-second**
deadline. Once subscribed, J1708 negotiation/report setup has a separate
**30-second total deadline**, in addition to its per-exchange deadlines.
Heartbeats cannot keep a stalled startup running indefinitely.

### Recovery timing

The receiver retries indefinitely, including after days or weeks without the
adapter. Recovery uses two modes:

| Mode | Policy |
| --- | --- |
| Recently active | Two-second retry budget for two minutes after a connection, valid packet, or fresh connectable advertisement |
| Long absence | Failed attempts back off from 2 seconds to periodic 60-second checks; a fresh connectable advertisement wakes the wait |

Advertisements wake only this receiver's retry wait. They never interrupt an
active attempt or subscribed session, create parallel connections, or override
the disabled Bluetooth switch. Even an advertisement arriving early in a
long backoff is remembered, while preserving a two-second minimum retry gap.
Re-enabling Bluetooth resets inherited backoff.

A live BLE disconnect callback immediately marks transport disconnected and
interrupts pending GATT/MQTT work instead of waiting for that work's timeout.
Callbacks from an old client cannot feed notifications into a new session.
Automatic recovery disconnects directly instead of issuing serial unsubscribe
writes to a failed link. The BLE disconnect itself retains its five-second
cleanup deadline: starting a second connection before releasing the first
would risk more churn. Offline MQTT publication gets a one-second budget;
failure is logged/counted and does not indefinitely block BLE recovery.
Cleanup time counts toward the two-second retry budget, not in addition to it.
Intentional pause/stop still performs orderly unsubscribe/disconnect.

**Two seconds is a retry-scheduling target, not a guarantee of restored
telemetry.** BLE establishment, backend cleanup, required startup exchanges,
and ECU reporting add time. Silent links without a disconnect callback still
use the 30-second valid-packet watchdog. The establishment and startup deadlines
are separate; they are not a combined 30-second cold-start guarantee.
Radio/adapter/backend faults can prevent either target. A hardware soak test
must establish actual outage duration and sustained connectivity; synthetic
tests do not establish that observed connection flapping is fixed.

Bluetooth connection state changes notify native sensors immediately rather
than waiting for their 15-second polling interval. Existing history exports
can therefore lag the receiver's actual connect/disconnect timestamps.

The commissioning goals remain **1-2 seconds end-to-end recovery** after a
brief active-session interruption and **5-30 seconds to first fresh telemetry**
after a long absence, with a powered, reachable adapter and responding ECU.
Those are not established by the retry changes alone. Measure actual report
gaps across repeated ignition cycles, verify no integration-induced flapping
during sustained operation, and verify automatic return after an extended
power-off period without a toggle/reload/reconnect action. Record BLE link,
startup-ready and first-fresh-report times separately. Do not count heartbeat
reception, a brief telemetry burst, or a passing synthetic test as meeting
these end-to-end goals.

`connection_history` is an in-memory ring of the last **10 attempts**, including
the current one. Each record contains attempt/start/connected/ready/end times,
disconnect reason, and scheduled retry delay.

The current snapshot also exposes the session `phase`, the BLE client's
`client_connected` flag, `fast_reconnect_remaining_s`, `startup_timeout_s`,
and the last ten `gatt_operations`. Each operation
records its characteristic, command/length when writing, queued/start/completion
times, status, elapsed time (including lock waits), and up to three exception
causes with messages capped at 512 characters. Write payloads are never retained.
An operation with no `started_at` never reached BLE I/O.

Each attempt retains `disconnect_callbacks` with exact UTC times and flags
distinguishing establishment, live link loss, and intentional cleanup.
Callbacks do not themselves explain the controller's disconnect reason.
The pre-cleanup context retains the original exception chain and operation
history; `cleanup_operations` separately records cancellation and unsubscribe/
disconnect failures instead of replacing the original failure.

At disconnect it freezes startup/keepalive state, last write command/time
**without the write payload**, per-attempt traffic counters, last data and
notification times, Bluetooth advertisement/RSSI/source, queue depth/overflow,
and pending decoder bytes. Context is saved before BLE cleanup, even when a
capture ends during disconnect.

It also retains the last **10 receive notifications**, capped at **512 bytes
each** with truncation flags. Startup/authentication notifications are excluded;
telemetry can still contain vehicle data. History survives automatic reconnects,
but resets on entry unload/reload or HA restart and is not written to disk.

### Multiple Bluetooth receivers

HA supports a local adapter and an ESPHome proxy together and chooses an
available connection path automatically. Two scanners seeing the same device
does not itself establish two active BlueFire sessions. An unstable path or
unavailable proxy connection slots can still affect connection attempts.

Each successful attempt caches `connection_path.source` and `backend` from the
connected client, so later history can distinguish local/proxy sessions.
The source is a scanner identifier, not necessarily a friendly device name.
HA currently provides the connected scanner through an internal client field;
if that field is unavailable, `source_status` is explicitly `unavailable`.
The integration never guesses from advertisements or pins connection routing.
The latest advertisement source/RSSI may differ from the active connection.

For isolation, test the Pi adapter alone, then the proxy alone, keeping other
apps disconnected from BlueFire. Compare the connection-path history and
GATT errors, not only the latest advertised signal strength.
See [HA Bluetooth routing](https://www.home-assistant.io/connectivity/bluetooth/)
and [ESPHome proxy connection limits](https://esphome.io/components/bluetooth_proxy/).

### Stream recovery and liveness

Isolated framing/checksum errors are logged/counted without immediate disconnect.
The live decoder discards corrupt bytes and requires **two adjacent complete
packets with valid length headers and payload checksums** before resuming a
damaged stream. It preserves intact packets across notification boundaries and
buffers at most **528 bytes**.

Notification size is not a packet boundary: 128-byte values can split a length
header, body, or checksum. Both live decoding paths preserve these fragments and
use the same bounded recovery. Read responses and probe acknowledgements are
collected at notification arrival, independently of queued MQTT publication.
Missing bytes cannot be reconstructed; only intact, validated reports survive
recovery. Raw capture serialization preserves the complete notification value.

Ten framing errors within ten seconds **without recovered packets** trigger
reconnect. Recovering checksum-valid packets resets that error budget; all
framing errors remain counted and logged. This avoids restarting a working
session just because its recoverable errors accumulate. **30 seconds without
any checksum-valid packet** still triggers reconnect, even if malformed
notifications continue.
Startup keeps its per-exchange deadlines and accepts only checksum-verified
responses matching the expected command. Authentication rejection, subscription
rejection before readiness, receive-queue overflow, and actual BLE loss remain
fail-closed. A rejected filter after readiness is logged, counted, and persisted
as incomplete parameter coverage rather than killing other working filters.

An isolated passive-filter restore failure while valid traffic is recent is
returned as an action error and queued for serialized repair. Repair failures
back off up to 60 seconds; they do not themselves disconnect a receiving link.
Diagnostics expose pending PIDs, attempt counts, and errors. Genuine link loss
and the silence watchdog still recover a dead connection. Repairs run before
optional identification. Identity requests are deferred until five seconds
after readiness and are not repeated after successful submission during the
same entry runtime; explicit reads/discovery can refresh them.
If valid traffic resumes while an already-started optional liveness probe fails,
that failed probe is recorded without tearing down the recovered receive stream.

MQTT publishing has a separate bounded worker. It coalesces pending reports to
the latest received value per protocol/controller/parameter, caps the backlog at
128 keys, and drops queued reports older than 30 seconds. Capacity/age drops,
broker failures, and 15-second publication timeouts are visible in counters,
warnings, and incident context; failed publications are not reported as success.
After a failure the worker waits two seconds before its next queued report.
BLE framing, control replies, reads, and receipt timestamps continue independently
of a slow/down broker. Cleanup protects received signals even if their MQTT
publication is still queued. This is not a lossless raw-report archive: intermediate
values can be coalesced, and overload discards oldest pending keys.

Checksum-valid J1587 reports are also validated before publication or telemetry
health updates. Invalid MIDs, value widths, or truncated PID 194 entries are
logged and counted as parse errors. Only the bad report is discarded; valid neighbors
continue, and a malformed fault report is never converted into an empty list.

`receive_stream` shows recovery state/count, recent framing errors, silence
deadline, and checksum-valid packet age. `keepalive` records command-7 requests,
responses, timeouts, consecutive misses, and threshold. See the
[liveness policy](j1708.md#adapter-liveness) before interpreting a missed probe.
Offline analysis remains strict; it does not hide corruption through live
resynchronization.

## Inspect the adapter's GATT inventory

Stop other apps using the adapter and enable its **Bluetooth enabled** switch.
Press **Inspect adapter** on the native BlueFire device, or in **Developer tools
→ Actions**, run
`bluefire.inspect_adapter` and select the BlueFire config entry.

This exclusively owns BLE: it pauses/releases the live session, connects,
enumerates services and characteristic UUIDs/properties, disconnects, and resumes
the receiver. It does **not** read characteristic values, subscribe, authenticate,
or send adapter commands. Compare the inventory with the
[candidate UUIDs](protocol-investigation.md#gatt-services-and-characteristics);
a matching name alone does not establish compatibility.

## Take a standalone notification capture

Press **Capture notifications** on the native BlueFire device for a 20-second
capture, or run `bluefire.capture_notifications` with a **5–60 second**
`duration`. Bluetooth must be enabled.
Unlike a diagnostics download, this action pauses the receiver and opens a
separate passive connection, subscribing to every notify/indicate characteristic.
The response adds subscription failures, MTU, connection time, GATT inventory,
and Bluetooth state before/after.

It does not authenticate or send BlueFire commands, so it may see little or no
telemetry. It releases BLE and resumes normal reception afterward. Use a normal
diagnostic download when you need to observe the authenticated live session
without interrupting it.

## Native diagnostic sensors

These belong to the BlueFire integration device, not the MQTT vehicle device.
Counters are in-memory `total_increasing` values and reset on HA restart.

| Entity | Meaning |
| --- | --- |
| Protocol status | `receiver_enabled` indicates the receiver is enabled |
| Bluetooth connectivity | Connected while the live BLE notification subscriptions are active |
| J1708 telemetry connectivity | Fresh valid J1587 reports over J1708 and an active BLE session; not just startup `ready` or heartbeats |
| J1939 telemetry connectivity | Fresh J1939 data and an active BLE session; J1708 traffic cannot keep it connected |
| Last data seen | Last received BLE notification time, not necessarily valid telemetry |
| Last advertisement | Last passive advertisement; attributes show presence and scanner/proxy |
| Signal strength | Latest RSSI in dBm, unknown if HA reports unavailable; min/max/mean/spread attributes |
| Decode success rate | Decoded packets divided by packets plus framing/parse errors |
| BLE notifications / BLE bytes received | Notification/byte totals; byte sensor disabled by default |
| Decoded packets | Valid framed packets, split into heartbeat and PGN/J1587/OBD reports |
| Framing errors / Parse errors | Invalid framing/checksum/padding or malformed report bodies, with recent messages |
| Unrecognized messages | Unknown commands plus PGNs absent from the catalog |
| Connection errors | Failed live connections, inspections, or captures |
| MQTT messages published / MQTT publish errors | Publisher totals; published-count sensor disabled by default |
| Diagnostic captures | Count and last-capture summary |
| Last error | Most recent error class and message |

RSSI and advertisement information come from HA's passive tracking, without
connecting. Other counters update during reception/capture. Native controller
identification sensors are described in the [J1708 guide](j1708.md#controller-identification).
Connectivity binary sensors poll every 15 seconds and read local receive state,
not MQTT retained messages. Protocol freshness is 60 seconds, or 180 seconds
for J1708 with polling enabled. Native connectivity remains independent of
MQTT publish failures. For obsolete MQTT entities, use the
[manual cleanup preview](mqtt.md#remove-old-entities-without-removing-the-adapter).

## Report a problem

Include the integration version, HA version, adapter model/hardware revision,
firmware, BLE-versus-Classic transport, and the symptom. Attach only reviewed
diagnostics or a sanitized trace, preserving direction, characteristic, order,
and session boundaries where relevant. Never share credentials or raw security
payloads. Use the [issue tracker](https://github.com/cmmtchll/habluefireintegration/issues).
