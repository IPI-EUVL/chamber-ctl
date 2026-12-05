"""Legacy entry points must not create alternate mutable device providers."""
from types import SimpleNamespace
import uuid

from chamber_ctl.subsystems import chopper, target_controller
from chamber_ctl.subsystems.oscilloscope import OscilloscopeSubsystem


def test_legacy_target_controller_export_uses_the_current_provider():
    assert chopper.TargetController is target_controller.TargetController


def test_legacy_scope_lifecycle_explicitly_rejects_without_hardware_access():
    class Endpoint:
        def on_called(self, callback):
            self.callback = callback
            return self
        def on_get(self, callback): return self
        def set_type(self, value): return self

    endpoints = {}

    def add_event(name):
        endpoint = Endpoint()
        endpoints[name] = endpoint
        return endpoint

    subsystem = object.__new__(OscilloscopeSubsystem)
    handle = SimpleNamespace(add_event_handler=add_event, add_kv_handler=lambda _name: Endpoint())
    subsystem._OscilloscopeSubsystem__setup_legacy_lifecycle(handle)
    assert set(endpoints) == {b"can_begin_exposure", b"preinit_exposure", b"init_exposure", b"stopped_exposure"}
    for endpoint in endpoints.values():
        reasons = []
        endpoint.callback(uuid.uuid4(), b"", SimpleNamespace(fail=reasons.append))
        assert reasons == [OscilloscopeSubsystem.OWNERSHIP_MIGRATION_REASON]
