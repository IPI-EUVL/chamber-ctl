"""Read-only vacuum observations for Langmuir records and capture context."""
from __future__ import annotations

from collections import deque
import copy
import json
import math
import threading
import time

from ipi_ecs.dds import subsystem, types

from chamber_ctl.subsystems import uuids


class LangmuirTelemetry:
    """Keep a bounded observation stream without blocking the DDS receive thread.

    Call ``drain`` regularly to persist observations, and ``snapshot`` at capture
    boundaries. Publisher timestamps remain provenance; an advancing heartbeat
    and local monotonic receipt time determine whether telemetry is live.
    """
    def __init__(self, handle, *, dds_client=None, clock=time.monotonic, unix_time_ns=time.time_ns,
                 timeout_seconds=3.0, queue_limit=1024):
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("Vacuum observation timeout must be positive and finite.")
        if type(queue_limit) is not int or queue_limit < 1:
            raise ValueError("Vacuum observation queue limit must be a positive integer.")
        self.clock, self.unix_time_ns = clock, unix_time_ns
        self.timeout_seconds = timeout_seconds
        self._lock = threading.RLock()
        self._queue = deque(maxlen=queue_limit)
        self._closed = False
        self._state = None
        self._received = self._received_unix_ns = self._advanced = None
        self._boot = self._sequence = None
        self._retired_boots = set()
        self._error = None
        self._dropped = self._invalid = self._ignored = 0
        self._handle, self._property = handle, None
        self._client = dds_client if dds_client is not None else handle.get_client()
        self._connected = self._client.is_ready()
        self._remove_listener = self._client.add_connection_epoch_listener(
            self._connection, replay_current=True)
        with self._lock:
            self._subscribe()

    def _subscribe(self):
        if self._connected and self._property is None:
            self._property = self._handle.add_remote_kv(uuids.UUID_VACUUM_CONTROLLER,
                subsystem.KVDescriptor(types.ByteTypeSpecifier(), b"state", True, True, False))
            self._property.on_new_data_received(self.observe)

    def _connection(self, event):
        with self._lock:
            if self._closed:
                return
            self._connected = bool(event.ready)
            self._subscribe()
            # A cached value replayed after reconnect must establish a baseline
            # again; its mere arrival does not prove the vacuum worker is alive.
            self._advanced = self._sequence = None
            self._error = None if self._connected else "DDS connection lost."
            self._record("vacuum_connection")

    @staticmethod
    def _decode(payload):
        if isinstance(payload, (list, tuple, bytearray)):
            payload = bytes(payload)
        state = json.loads(payload) if isinstance(payload, (bytes, str)) else payload
        # Also detach mutable input and reject NaN/Infinity anywhere in the state.
        state = json.loads(json.dumps(state, allow_nan=False))
        if not isinstance(state, dict) or state.get("backend") not in ("hardware", "simulation"):
            raise ValueError("Vacuum state must identify its hardware or simulation backend.")
        for key in ("gauges", "mfcs"):
            values = state.get(key)
            if not isinstance(values, list):
                raise ValueError(f"Vacuum state must contain a {key} list.")
            identifiers = set()
            for value in values:
                identifier = value.get("channel_id") if isinstance(value, dict) else None
                if not isinstance(identifier, str) or not identifier or identifier in identifiers:
                    raise ValueError("Vacuum channel identities must be nonempty and unique.")
                identifiers.add(identifier)
        if not isinstance(state.get("control"), dict):
            raise ValueError("Vacuum control state is missing.")
        heartbeat = state.get("heartbeat")
        if (not isinstance(heartbeat, dict) or not isinstance(heartbeat.get("boot_id"), str)
                or not heartbeat["boot_id"] or type(heartbeat.get("sequence")) is not int
                or heartbeat["sequence"] < 0):
            raise ValueError("Vacuum heartbeat is invalid.")
        return state

    def observe(self, payload):
        with self._lock:
            if self._closed:
                return
            try:
                state = self._decode(payload)
            except (TypeError, ValueError, UnicodeError, OverflowError) as exc:
                self._invalid += 1
                self._advanced = None
                self._error = f"Invalid vacuum observation: {exc}"
                self._record("vacuum_error")
                return
            if not self._connected:
                self._ignored += 1
                self._record("vacuum_ignored")
                return
            heartbeat = state["heartbeat"]
            boot, sequence = heartbeat["boot_id"], heartbeat["sequence"]
            if boot in self._retired_boots or (boot == self._boot and self._sequence is not None
                                             and sequence < self._sequence):
                self._ignored += 1
                self._record("vacuum_ignored")
                return
            now = self.clock()
            if boot != self._boot:
                if self._boot is not None:
                    self._retired_boots.add(self._boot)
                self._boot, self._sequence, self._advanced = boot, sequence, None
            elif self._sequence is None:
                self._sequence = sequence
            elif sequence > self._sequence:
                self._sequence, self._advanced = sequence, now
            self._state, self._received, self._received_unix_ns = state, now, self.unix_time_ns()
            self._error = None
            self._record("vacuum_observation")

    def _record(self, kind):
        if len(self._queue) == self._queue.maxlen:
            self._dropped += 1
        self._queue.append(self._snapshot(kind))

    @staticmethod
    def _number(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

    def _snapshot(self, kind="vacuum_snapshot"):
        now, recorded_ns = self.clock(), self.unix_time_ns()
        heartbeat_age = None if self._advanced is None else now - self._advanced
        fresh = bool(self._connected and not self._closed and self._error is None
                     and heartbeat_age is not None and 0 <= heartbeat_age <= self.timeout_seconds)
        reason = "Vacuum telemetry closed." if self._closed else self._error
        if reason is None and not fresh:
            reason = ("No vacuum observation received." if self._state is None else
                      "Waiting for advancing vacuum heartbeat." if self._advanced is None else
                      "Vacuum telemetry is stale.")
        state = copy.deepcopy(self._state)
        if state is not None:
            for key, measurements in (("gauges", ("pressure_mbar",)),
                                      ("mfcs", ("measured_flow", "setpoint"))):
                for channel in state[key]:
                    sample_time = channel.get("last_sample_time")
                    channel["sample_age_seconds"] = (recorded_ns / 1e9 - sample_time
                        if self._number(sample_time) else None)
                    channel["fresh"] = bool(fresh and channel.get("connected") is True
                        and not channel.get("error") and all(self._number(channel.get(name)) for name in measurements))
                    if not channel["fresh"]:
                        for name in measurements:
                            channel[name] = None
            if not fresh or state["control"].get("readings_valid") is False:
                state["control"]["readings_valid"] = False
                for key in ("pressure_mtorr", "flow_sccm", "command_sccm"):
                    state["control"][key] = None
        return dict(schema_version=1, kind=kind, recorded_at_unix_ns=recorded_ns,
            freshness_basis="publisher_channel_status_and_advancing_heartbeat",
            sample_age_basis="receiver_wall_time_minus_publisher_sample_time",
            received_at_unix_ns=self._received_unix_ns,
            receipt_age_seconds=None if self._received is None else now - self._received,
            heartbeat_age_seconds=heartbeat_age, connected=self._connected, fresh=fresh,
            available=self._state is not None, error=reason,
            dropped_observations=self._dropped, invalid_observations=self._invalid,
            ignored_observations=self._ignored, state=state, publisher_state=copy.deepcopy(self._state))

    def snapshot(self):
        with self._lock:
            return self._snapshot()

    def drain(self):
        with self._lock:
            records = list(self._queue)
            self._queue.clear()
            return records

    def begin_run(self):
        """Start a new record stream while retaining current observation health."""
        with self._lock:
            if self._closed:
                raise RuntimeError("Vacuum telemetry is closed.")
            self._queue.clear()
            self._dropped = self._invalid = self._ignored = 0
            self._record("vacuum_run_start")

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._record("vacuum_closed")
        self._remove_listener()
        if self._property is not None:
            self._property.on_new_data_received(None)
