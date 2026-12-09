import queue
import threading
from types import SimpleNamespace

from ipi_ecs.core.completion import Completion
from ipi_ecs.dds.command_watchdog import CommandHeartbeat
from ipi_ecs.dds.magics import OP_OK
from chamber_ctl.interfaces.target_controller_interface import TargetClient
from chamber_ctl.gui.target_motion import TargetControlGUI


def completed(value):
    result = Completion()
    result.call(value)
    return result


def client():
    result = object.__new__(TargetClient)
    fields = dict(activity_session=None, operator_session=None, heartbeat_lock=threading.RLock(),
        heartbeat_nonce=None, heartbeat_sequence=0, heartbeat_last=0.0, heartbeat_pending=False,
        heartbeat_kv=object(), start_event_sender=object(), stop_event_sender=object(),
        logger=SimpleNamespace(log=lambda *args, **kwargs: None))
    for name, value in fields.items():
        setattr(result, "_TargetClient__" + name, value)
    return result


class Session:
    def __init__(self):
        self.effects = []
        self.pending = None

    def get_state(self): return "active"
    def is_active(self): return True
    def acquire(self):
        self.effects.append("acquire")
        return completed(self)
    def set(self, kv, payload):
        self.effects.append(CommandHeartbeat.decode(payload))
        return self.pending if self.pending is not None else completed(OP_OK)
    def call(self, *args, **kwargs):
        self.effects.append("command")
        return SimpleNamespace(after=lambda: completed(object()))
    def release(self, **kwargs):
        self.effects.append("release")
        return completed(self)


def test_target_manual_start_sends_initial_authority_before_start_and_ticks_refresh():
    target = client()
    session = Session()
    target._TargetClient__activity_session = session
    target.start_motion()
    assert session.effects[0] == "acquire"
    assert isinstance(session.effects[1], CommandHeartbeat)
    assert session.effects[1].sequence == 0
    assert session.effects[2] == "command"
    target._TargetClient__heartbeat_last = 0.0
    target.refresh_control_authority()
    assert session.effects[-1].sequence == 1
    assert session.effects[-1].session_id == session.effects[1].session_id
    target.stop_motion()
    assert target._TargetClient__heartbeat_nonce is None
    assert session.effects[-2:] == ["command", "release"]


def test_target_manual_heartbeat_failure_requires_explicit_start():
    target = client()
    session = Session()
    target._TargetClient__activity_session = session
    target.start_motion()
    session.pending = Completion()
    target._TargetClient__heartbeat_last = 0.0
    target.refresh_control_authority()
    count = len(session.effects)
    target._TargetClient__heartbeat_last = 0.0
    target.refresh_control_authority()
    assert len(session.effects) == count
    session.pending.throw(reason=b"expired")
    target.refresh_control_authority()
    assert len(session.effects) == count
    assert target._TargetClient__heartbeat_nonce is None


def test_target_gui_refreshes_authority_from_ui_tick():
    gui = object.__new__(TargetControlGUI)
    calls = []
    gui._TargetControlGUI__ui_queue = queue.Queue()
    gui._TargetControlGUI__run = True
    gui._TargetControlGUI__itf = SimpleNamespace(refresh_control_authority=lambda: calls.append("heartbeat"))
    gui.root = SimpleNamespace(after=lambda *args: calls.append("next tick"))
    gui._TargetControlGUI__ui_tick()
    assert calls == ["heartbeat", "next tick"]
