"""Owned finite waveform commands using the acquisition service transport."""
from __future__ import annotations

import json
import hashlib
from functools import wraps
import queue
import tempfile
import threading
import time
import uuid
from pathlib import Path

from ipi_ecs.dds.resources import ResourceRequirement
from ipi_ecs.dds.subsystem import StatusItem
from euv_acquisition.service import AcquisitionClient


def _serialized(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._operations:
            return method(self, *args, **kwargs)
    return call


class WaveformBridge:
    def __init__(self, owner, *, client_factory=AcquisitionClient, worker_factory=None):
        self.owner, self.client_factory = owner, client_factory
        self.requests = queue.Queue()
        self.client = None
        self.source_key = None
        self.borrowed = False
        self.capture_id = None
        self.directory = None
        self.activity_used = False
        self._heartbeat_error = None
        self._worker_factory = worker_factory
        self._local_worker = None
        self._local_key = None
        self._local_connection = False
        self.worker_status = None
        self._last_worker_status = None
        self._local_client = None
        self._local_transport_error = None
        self._operations = threading.RLock()
        self._closing = threading.Event()

    def _report_worker(self, status):
        self.worker_status = dict(status)
        key = (status.get("state"), status.get("pid"), status.get("error"))
        if key == self._last_worker_status:
            return
        self._last_worker_status = key
        detail = f"Local waveform worker {status['state']}"
        if self._local_key:
            detail += f": {self._local_key[0]}/{self._local_key[1]}"
        if status.get("error"):
            detail += f"; {status['error']}"
        failed = status["state"] == "failed" or bool(status.get("error"))
        self.owner._log(detail, level="ERROR" if failed else "INFO",
                        event="waveform_worker_state", worker=self.worker_status)
        handle = getattr(self.owner, "_subsystem", None)
        if handle is not None:
            handle.put_status_item(StatusItem(
                StatusItem.STATE_ALARM if failed else StatusItem.STATE_INFO, 20, detail))

    def _start_local_worker(self, key):
        if self._closing.is_set():
            raise RuntimeError("Acquisition subsystem is shutting down.")
        if self._local_client is not None:
            self._local_client.close()
            self._local_client = None
        if self._worker_factory is None:
            from euv_acquisition.managed_worker import ManagedWaveformWorker
            self._worker_factory = ManagedWaveformWorker
        # Spools are durable and belong to this data library, including in simulation.
        # Hash the identity instead of interpreting user-entered IDs as filesystem paths.
        identity = hashlib.sha256(key[1].encode()).hexdigest()[:24]
        spool = Path(self.owner._data_path).parent / "acquisition-spool" / key[0] / identity
        self._local_key = key
        self._report_worker(dict(state="starting", pid=None, error=None))
        try:
            self._local_worker = self._worker_factory(
                backend=key[0], spool=spool, source_id=key[1], log=self.owner._log)
            addresses = self._local_worker.start()
        except Exception as exc:
            self._report_worker(dict(state="failed", pid=None, error=str(exc)))
            raise
        self._local_transport_error = None
        self._report_worker(self._local_worker.status())
        return addresses

    def _connect_local(self, address, artifact):
        if self._local_client is None:
            candidate = self.client_factory(address, artifact)
            try:
                candidate.connect()
                candidate.command("status", {})
            except Exception:
                candidate.close()
                raise
            self._local_client = candidate
        return self._local_client

    def _resolve_endpoint(self, request):
        deployment = request.get("deployment", "remote")
        if deployment not in ("local", "remote"):
            raise ValueError("Select local or remote acquisition deployment.")
        if deployment == "remote":
            return request
        kind = request["source_kind"]
        if kind not in ("mxo", "siglent", "simulated"):
            raise ValueError("Local acquisition supports MXO, Siglent, or simulation; use remote for Red Pitaya.")
        source_id = str(request.get("source_id") or "").strip() or f"{kind}-local"
        key = (kind, source_id)
        primary = getattr(self.owner, "_source_key", None)
        if (primary is not None and primary.source_kind == kind and kind in ("mxo", "siglent")
                and (not request.get("source_id") or primary.source_id == source_id)):
            raise ValueError("This scope is already configured as the primary acquisition service; select remote to share its existing owner.")
        worker = self._local_worker
        if worker is not None and key != self._local_key:
            if worker.status()["state"] != "running":
                raise RuntimeError("Recover the previous local waveform worker before switching sources.")
            probe = self._connect_local(worker.control_address, worker.artifact_address)
            status = probe.command("status", {})
            if (status.get("capture_active") or status.get("session") is not None
                    or status.get("waveform_capture", {}).get("captures")):
                raise RuntimeError("The local scope has active or retained captures; complete recovery before switching sources.")
            probe.close()
            self._local_client = None
            worker.close()
            self._local_worker = worker = None
        if worker is None or worker.status()["state"] != "running" or self._local_transport_error is not None:
            if worker is not None:
                worker.close()
            address, artifact = self._start_local_worker(key)
        else:
            address, artifact = worker.control_address, worker.artifact_address
        self._connect_local(address, artifact)
        return dict(request, host=address[0], control_port=address[1], artifact_port=artifact[1], source_id=source_id)

    def _recover_local_connection(self):
        """Explicitly replace a failed device process, using its original spool/selection."""
        worker = self._local_worker
        if (not self._local_connection or worker is None
                or (worker.status()["state"] == "running" and self._local_transport_error is None)):
            return
        if self.client is not None:
            self.client.close()
        worker.close()
        address, artifact = self._start_local_worker(self._local_key)
        self.client = self._connect_local(address, artifact)

    @property
    def has_activity(self):
        return self.activity_used or self.client is not None or not self.requests.empty()

    def uses_primary(self, primary):
        if primary is None or self.client is None:
            return False
        configured = getattr(self.owner, "_source_key", None)
        same_source = configured is not None and self.source_key == (configured.source_kind, configured.source_id)
        return (self.client is primary or self.client.control_address == primary.control_address or same_source)

    def bind(self, handle):
        endpoint = handle.add_event_handler(b"waveform_command")
        endpoint.set_resources([ResourceRequirement(b"control", (b"activity",))])
        endpoint.on_called(self._called)
        handle.add_event_handler(b"discover_waveform_instruments").on_called(self._called_discovery)

    def _called_discovery(self, _sender, payload, handle):
        try:
            request = json.loads(payload)
            required = {"host", "control_port", "artifact_port", "source_kind"}
            if (not isinstance(request, dict) or not required <= set(request)
                    or set(request) - required - {"deployment", "source_id"}):
                raise ValueError("Instrument discovery requires the acquisition host, ports, and source kind.")
            self.requests.put((dict(request, action="discover"), handle))
            handle.feedback(b"Discovering instruments on the acquisition server.")
        except Exception as exc:
            handle.fail(str(exc).encode())

    def _called(self, _sender, payload, handle):
        try:
            request = json.loads(payload)
            if not isinstance(request, dict) or request.get("action") not in (
                    "open", "start", "status", "fetch", "acknowledge", "recover", "stop", "close"):
                raise ValueError("Unknown waveform command.")
            self.owner._begin_control_request(handle)
            self.requests.put((request, handle))
            handle.feedback(b"Waveform command queued.")
        except Exception as exc:
            handle.fail(str(exc).encode())

    @_serialized
    def process(self):
        if self._closing.is_set():
            return
        if self._local_worker is not None:
            self._report_worker(self._local_worker.status())
        heartbeat_client = self.client or self._local_client
        if heartbeat_client is not None:
            try:
                heartbeat_client.heartbeat_if_due()
                self._heartbeat_error = None
            except Exception as exc:
                detail = str(exc)
                if heartbeat_client is self._local_client:
                    self._local_transport_error = detail
                if detail != self._heartbeat_error:
                    self.owner._log(f"Waveform service heartbeat failed: {detail}", level="ERROR")
                    self._heartbeat_error = detail
                # Process queued stop/recovery/close even when heartbeat traffic
                # fails. A broken transport must not starve its own cleanup.
        try:
            request, handle = self.requests.get_nowait()
        except queue.Empty:
            return
        try:
            if request["action"] != "discover":
                self.owner._check_control_request(handle)
            last_feedback = time.monotonic()
            def progress(received, total):
                nonlocal last_feedback
                now = time.monotonic()
                if received == total or now - last_feedback >= .5:
                    handle.feedback(f"Downloading waveforms: {received / 1e6:.1f} / {total / 1e6:.1f} MB.".encode())
                    last_feedback = now
            value = self.command(request, progress=progress)
            handle.ret(json.dumps(value, allow_nan=False).encode())
        except Exception as exc:
            self.owner._log(f"Finite waveform {request['action']} failed: {exc}", level="ERROR")
            handle.fail(str(exc).encode())

    @_serialized
    def command(self, request, *, progress=None):
        if self._closing.is_set():
            raise RuntimeError("Acquisition subsystem is shutting down.")
        try:
            return self._command(request, progress=progress)
        except (ConnectionError, TimeoutError, OSError) as exc:
            if self._local_connection or request.get("deployment") == "local":
                self._local_transport_error = str(exc)
            raise

    def _command(self, request, *, progress=None):
        action = request["action"]
        if action == "discover":
            return self._discover(request)
        if action == "open":
            # Preserve this through close until the provider releases the claim.
            # Cleanup belongs to this selected endpoint, which may differ from
            # the continuously configured photodiode digitizer.
            self.activity_used = True
            if self.client is not None:
                raise RuntimeError("A waveform session is already open; finish cleanup first.")
            diagnostic = self.owner._diagnostic
            if (self.owner._run is not None or
                    (diagnostic is not None and getattr(diagnostic, "recording", None) is None)):
                raise RuntimeError("Exposure or diagnostic acquisition is already active.")
            request = self._resolve_endpoint(request)
            address = str(request["host"]), int(request["control_port"])
            artifact = str(request["host"]), int(request["artifact_port"])
            existing = self._local_client if request.get("deployment") == "local" else self.owner._capture_client
            self.borrowed = (existing is not None and existing.control_address == address
                             and existing.artifact_address == artifact)
            if existing is not None and existing.control_address == address and not self.borrowed:
                raise ValueError("The selected artifact port differs from the connected acquisition service.")
            candidate = existing if self.borrowed else self.client_factory(address, artifact)
            if diagnostic is not None and (candidate is self.owner._capture_client
                    or address == self.owner._capture_client.control_address):
                raise ValueError("LP waveforms and EUV intensity require separate acquisition instruments.")
            try:
                if not self.borrowed:
                    candidate.connect()
                status = candidate.command("status", {})
                if not status.get("capabilities", {}).get("finite_waveforms"):
                    raise RuntimeError("Selected service does not support finite multi-channel waveforms; update its acquisition package.")
                kind, identity = status.get("source_kind"), status.get("source_id")
                if kind != request["source_kind"] or (request.get("source_id") and identity != request["source_id"]):
                    raise ValueError(f"Acquisition source mismatch: selected {request['source_kind']}/{request.get('source_id') or '*'}, service reports {kind}/{identity}.")
                if diagnostic is not None and (kind, identity) == (diagnostic.source_kind, diagnostic.source_id):
                    raise ValueError("LP waveforms and EUV intensity require separate acquisition instruments.")
                retained = status.get("waveform_capture", {}).get("captures", [])
                recovery_id = request.get("recovery_capture_id")
                if recovery_id is not None:
                    recovery_id = str(uuid.UUID(str(recovery_id)))
                    if not any(item.get("capture_id") == recovery_id for item in retained):
                        raise ValueError("The selected service has no retained capture with that recovery ID.")
                if status.get("capture_active") or status.get("session") is not None or (retained and recovery_id is None):
                    raise RuntimeError("Selected acquisition service has an active or retained capture; complete its recovery before starting a new run.")
                selected = request.get("visa_resource", "").strip()
                if selected and recovery_id is None:
                    if not status.get("capabilities", {}).get("visa_discovery"):
                        raise ValueError("Selected acquisition service cannot select a VISA instrument; update its acquisition package or leave the scope field blank to keep its configured instrument.")
                    candidate.command("waveform_select_instrument", {"resource": selected})
                self.client = candidate
                self.source_key = kind, identity
                self._local_connection = request.get("deployment") == "local"
                self.capture_id = recovery_id
                self.directory = Path(tempfile.mkdtemp(prefix="langmuir-waveforms-"))
                return status
            except Exception:
                if not self.borrowed:
                    candidate.close()
                raise
        if action == "recover":
            self._recover_local_connection()
        if self.client is None:
            if action == "close":
                return {"closed": True}
            raise RuntimeError("Waveform acquisition is not open.")
        if action == "close":
            self.cleanup()
            return {"closed": True}
        capture_id = str(uuid.UUID(request["capture_id"]))
        if action == "start":
            if self.capture_id is not None:
                raise RuntimeError("Previous waveforms have not been saved and acknowledged.")
            # Retain identity even if the start reply is lost: never silently
            # issue another capture or return to continuous acquisition.
            self.capture_id = capture_id
            try:
                return self.client.command("waveform_start", {"capture_id": capture_id,
                    "count": request["count"], "config": request["config"]})
            except Exception:
                # A normal configuration rejection did not start a capture.
                # Clear the tentative identity only after a fresh inventory
                # proves this; a lost transport reply remains a recovery case.
                try:
                    inventory = self.client.command("status", {}).get("waveform_capture")
                    captures = inventory.get("captures") if isinstance(inventory, dict) else None
                    if isinstance(captures, list) and not any(item.get("capture_id") == capture_id for item in captures):
                        self.capture_id = None
                except Exception:
                    pass
                raise
        if self.capture_id != capture_id:
            raise ValueError("Waveform command belongs to another capture.")
        if action == "fetch":
            def downloading(received, total):
                if self._closing.is_set():
                    raise RuntimeError("Waveform download interrupted by subsystem shutdown; artifact remains retained.")
                if progress is not None:
                    progress(received, total)
            manifest = self.client.fetch_waveform(uuid.UUID(capture_id), self.directory, progress=downloading)
            return {"manifest": manifest.to_dict(), "path": str(self.directory / manifest.filename)}
        result = self.client.command("waveform_" + action, {"capture_id": capture_id})
        if action == "acknowledge":
            self.capture_id = None
            for path in self.directory.glob("wave_*.h5"):
                path.unlink()
        return result

    def _discover(self, request):
        # Discovery is read-only and uses the same service connection when one
        # exists. It never takes an activity claim or creates a capture session.
        if self.client is not None or self.owner._run is not None or self.owner._diagnostic is not None:
            raise RuntimeError("Stop acquisition and finish cleanup before discovering scope instruments.")
        request = self._resolve_endpoint(request)
        host = str(request["host"]).strip()
        ports = [int(request[key]) for key in ("control_port", "artifact_port")]
        if not host or any(not 1 <= port <= 65535 for port in ports):
            raise ValueError("Enter an acquisition host and valid TCP ports before discovery.")
        address, artifact = (host, ports[0]), (host, ports[1])
        existing = self._local_client if request.get("deployment") == "local" else self.owner._capture_client
        borrowed = existing is not None and existing.control_address == address
        if borrowed and existing.artifact_address != artifact:
            raise ValueError("The selected waveform port differs from the connected acquisition service.")
        candidate = existing if borrowed else self.client_factory(address, artifact)
        try:
            if not borrowed:
                candidate.connect()
            status = candidate.command("status", {})
            if status.get("source_kind") != request["source_kind"]:
                raise ValueError(f"Acquisition source mismatch: selected {request['source_kind']}, service reports {status.get('source_kind')}.")
            if not status.get("capabilities", {}).get("visa_discovery"):
                raise ValueError("This service does not support VISA discovery. Update its acquisition package; Red Pitaya and simulation do not use VISA.")
            return candidate.command("waveform_instruments", {})
        finally:
            if not borrowed:
                candidate.close()

    @_serialized
    def cleanup(self, *, allow_retained=False):
        try:
            return self._cleanup(allow_retained=allow_retained)
        except (ConnectionError, TimeoutError, OSError) as exc:
            if self._local_connection:
                self._local_transport_error = str(exc)
            raise

    def _cleanup(self, *, allow_retained=False):
        if allow_retained:
            self._recover_local_connection()
        if self.client is None:
            return
        if self.capture_id is not None:
            payload = {"capture_id": self.capture_id}
            self.client.command("waveform_stop", payload)
            deadline = time.monotonic() + 15.0
            state = self.client.command("waveform_status", payload)
            while state.get("state") == "capturing":
                if time.monotonic() >= deadline:
                    raise TimeoutError("Waveform capture did not stop; ownership recovery is required.")
                time.sleep(.05)
                state = self.client.command("waveform_status", payload)
            if allow_retained:
                state = self.client.command("waveform_recover", payload)
            if state.get("manifest") is not None:
                if not allow_retained:
                    raise RuntimeError("Captured waveforms remain unacknowledged; save them before releasing acquisition ownership.")
                if not state.get("cleanup_confirmed", False):
                    state = self.client.command("waveform_recover", payload)
                self.owner._log(f"Retaining waveform capture {self.capture_id} for explicit recovery import.", level="WARNING")
                if not self.borrowed:
                    self.client.close()
                self.client = None
                self.capture_id = None
                # Leave any downloaded file as an additional recovery copy.
                self.directory = None
                return
            if not state.get("cleanup_confirmed", False):
                if not allow_retained:
                    raise RuntimeError("Waveform device cleanup is unconfirmed; explicit recovery is required.")
                state = self.client.command("waveform_recover", payload)
                if state.get("manifest") is not None:
                    return self.cleanup(allow_retained=True)
            self.owner._log(f"Finite capture ended without an artifact: {state.get('error') or state.get('state')}",
                            level="WARNING")
            self.client.command("waveform_acknowledge", payload)
            self.capture_id = None
        if not self.borrowed:
            self.client.close()
        self.client = None
        if self.directory is not None:
            self.directory.rmdir()
            self.directory = None

    def shutdown(self):
        """Stop acquisition on service exit without discarding raw artifacts."""
        self._closing.set()
        with self._operations:
            self._shutdown()

    def _shutdown(self):
        try:
            if self.client is not None:
                self.cleanup()
        except Exception as exc:
            self.owner._log(f"Waveform artifacts retained during shutdown: {exc}", level="ERROR")
        finally:
            if self.client is not None and not self.borrowed:
                self.client.close()
            self.client = None
            if self._local_client is not None:
                self._local_client.close()
                self._local_client = None
            if self._local_worker is not None:
                self._local_worker.close()
                self._report_worker(self._local_worker.status())
