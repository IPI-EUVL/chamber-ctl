"""Owned finite waveform commands using the acquisition service transport."""
from __future__ import annotations

import json
import queue
import tempfile
import time
import uuid
from pathlib import Path

from ipi_ecs.dds.resources import ResourceRequirement
from euv_acquisition.service import AcquisitionClient


class WaveformBridge:
    def __init__(self, owner, *, client_factory=AcquisitionClient):
        self.owner, self.client_factory = owner, client_factory
        self.requests = queue.Queue()
        self.client = None
        self.borrowed = False
        self.capture_id = None
        self.directory = None
        self.activity_used = False
        self._heartbeat_error = None

    @property
    def has_activity(self):
        return self.activity_used or self.client is not None or not self.requests.empty()

    def bind(self, handle):
        endpoint = handle.add_event_handler(b"waveform_command")
        endpoint.set_resources([ResourceRequirement(b"control", (b"activity",))])
        endpoint.on_called(self._called)
        handle.add_event_handler(b"discover_waveform_instruments").on_called(self._called_discovery)

    def _called_discovery(self, _sender, payload, handle):
        try:
            request = json.loads(payload)
            if not isinstance(request, dict) or set(request) != {"host", "control_port", "artifact_port", "source_kind"}:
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

    def process(self):
        if self.client is not None:
            try:
                self.client.heartbeat_if_due()
                self._heartbeat_error = None
            except Exception as exc:
                detail = str(exc)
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

    def command(self, request, *, progress=None):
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
            if self.owner._run is not None or self.owner._diagnostic is not None:
                raise RuntimeError("Exposure or diagnostic acquisition is already active.")
            address = str(request["host"]), int(request["control_port"])
            artifact = str(request["host"]), int(request["artifact_port"])
            existing = self.owner._capture_client
            self.borrowed = (existing is not None and existing.control_address == address
                             and existing.artifact_address == artifact)
            if existing is not None and existing.control_address == address and not self.borrowed:
                raise ValueError("The selected artifact port differs from the connected acquisition service.")
            candidate = existing if self.borrowed else self.client_factory(address, artifact)
            try:
                if not self.borrowed:
                    candidate.connect()
                status = candidate.command("status", {})
                if not status.get("capabilities", {}).get("finite_waveforms"):
                    raise RuntimeError("Selected service does not support finite multi-channel waveforms; update its acquisition package.")
                kind, identity = status.get("source_kind"), status.get("source_id")
                if kind != request["source_kind"] or (request.get("source_id") and identity != request["source_id"]):
                    raise ValueError(f"Acquisition source mismatch: selected {request['source_kind']}/{request.get('source_id') or '*'}, service reports {kind}/{identity}.")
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
                self.capture_id = recovery_id
                self.directory = Path(tempfile.mkdtemp(prefix="langmuir-waveforms-"))
                return status
            except Exception:
                if not self.borrowed:
                    candidate.close()
                raise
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
            manifest = self.client.fetch_waveform(uuid.UUID(capture_id), self.directory, progress=progress)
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
        host = str(request["host"]).strip()
        ports = [int(request[key]) for key in ("control_port", "artifact_port")]
        if not host or any(not 1 <= port <= 65535 for port in ports):
            raise ValueError("Enter an acquisition host and valid TCP ports before discovery.")
        address, artifact = (host, ports[0]), (host, ports[1])
        existing = self.owner._capture_client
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

    def cleanup(self, *, allow_retained=False):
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
        if self.client is None:
            return
        try:
            self.cleanup()
        except Exception as exc:
            self.owner._log(f"Waveform artifacts retained during shutdown: {exc}", level="ERROR")
        finally:
            if self.client is not None and not self.borrowed:
                self.client.close()
            self.client = None
