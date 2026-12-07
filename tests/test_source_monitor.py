import uuid

import pytest

from euv_acquisition.health import AcquisitionHealth
from chamber_ctl.subsystems.source_monitor import SourceMonitorBinding, SourcePulseMonitor


def fixture():
    now = [10.0]
    binding = SourceMonitorBinding(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
                                   "simulated", "pulse-monitor")
    monitor = SourcePulseMonitor(binding, clock=lambda: now[0])
    return monitor, now


def observe(monitor, sequence=1, age=0.0, *, session=None, active=True, legacy_loss=False):
    monitor.observe(AcquisitionHealth(active, session or monitor.binding.capture_session_id,
        sequence, age, legacy_loss, legacy_loss, legacy_loss).encode())


def test_blocked_and_warmup_do_not_require_pulse_observations():
    monitor, now = fixture()
    for _ in range(100):
        now[0] += 10
        assert monitor.check(expected=False) is None
    assert monitor.check(expected=True) is None
    now[0] += 5.01
    assert "fresh health" in monitor.check(expected=True)


def test_source_uses_observations_and_ignores_old_recovery_policy_flags():
    monitor, now = fixture()
    assert monitor.check(expected=True) is None
    observe(monitor, legacy_loss=True)
    assert monitor.check(expected=True) is None
    now[0] += 0.26
    observe(monitor, sequence=1, age=0.0)
    assert "reports stopped" in monitor.check(expected=True)


def test_wrong_capture_session_cannot_keep_monitor_alive():
    monitor, now = fixture()
    monitor.check(expected=True)
    observe(monitor)
    assert monitor.check(expected=True) is None
    now[0] += 1.1
    observe(monitor, sequence=2, session=uuid.uuid4())
    assert "fresh health" in monitor.check(expected=True)


def test_health_age_includes_time_since_observation_received():
    monitor, now = fixture()
    monitor.check(expected=True)
    observe(monitor, age=0.1)
    assert monitor.check(expected=True) is None
    now[0] += 0.16
    assert "reports stopped" in monitor.check(expected=True)


def test_transmission_after_blocking_gets_a_new_first_report_grace():
    monitor, now = fixture()
    monitor.check(expected=True)
    observe(monitor)
    assert monitor.check(expected=True) is None
    now[0] += 20
    assert monitor.check(expected=False) is None
    assert monitor.check(expected=True) is None
    now[0] += 0.2
    observe(monitor, sequence=2)
    assert monitor.check(expected=True) is None


def test_stopped_capture_faults_after_monitor_has_seen_reports():
    monitor, now = fixture()
    monitor.check(expected=True)
    observe(monitor)
    monitor.check(expected=True)
    now[0] += 0.1
    observe(monitor, sequence=2, active=False)
    assert "no longer active" in monitor.check(expected=True)


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), True])
def test_invalid_monitor_deadlines_rejected(timeout):
    with pytest.raises(ValueError):
        SourceMonitorBinding(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
                             "simulated", "test", timeout_seconds=timeout)
