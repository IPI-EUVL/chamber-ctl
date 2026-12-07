import multiprocessing
import uuid
import time
from functools import partial

from ipi_ecs.subsystems.lifecycle_manager import LifecycleManager

from chamber_ctl.backends import Backend, SIMULATED_CAPTURE_SOURCE
from chamber_ctl.subsystems import batch_controller, euv_acquisition_controller, exposure_controller, target_controller, laser, sample_motion, experiment_sequencer, development_metrics_bridge
import chamber_ctl.subsystems.uuids as uuids
from chamber_ctl.subsystems import source_controller, vacuum
from chamber_ctl.subsystems import langmuir_controller


def get_subsystem_targets(backend: Backend = Backend.HARDWARE):
    """Build spawn-compatible entry points without constructing any devices."""
    backend = Backend(backend)
    targets = {
        uuids.UUID_EXPOSURE_CONTROLLER: exposure_controller.main,
        uuids.UUID_LANGMUIR_CONTROLLER: langmuir_controller.main,
        uuids.UUID_TARGET_CONTROLLER: target_controller.main,
        uuids.UUID_EUV_ACQUISITION_CONTROLLER: euv_acquisition_controller.main,
        uuids.UUID_LASER_CONTROLLER: laser.main,
        uuids.UUID_SOURCE_CONTROLLER: source_controller.main,
        uuids.UUID_VACUUM_CONTROLLER: vacuum.main,
        uuids.UUID_SAMPLE_MOTION_CONTROLLER: sample_motion.main,
        uuids.UUID_EXPERIMENT_QUEUE_CONTROLLER: experiment_sequencer.main,
        uuids.UUID_EXPOSURE_BATCH_CONTROLLER: batch_controller.main,
        uuids.UUID_DEVELOPMENT_METRICS_CONTROLLER: development_metrics_bridge.main,
    }
    if backend == Backend.SIMULATION:
        targets.update({
            uuids.UUID_LANGMUIR_CONTROLLER: partial(langmuir_controller.main, backend=Backend.SIMULATION),
            uuids.UUID_SOURCE_CONTROLLER: partial(
                source_controller.main, backend=Backend.SIMULATION,
            ),
            uuids.UUID_VACUUM_CONTROLLER: partial(
                vacuum.main, provider_factory=vacuum.create_simulated_provider,
            ),
            uuids.UUID_LASER_CONTROLLER: partial(
                laser.main, sync_factory=laser.create_simulated_provider,
                defaults=laser.LaserDefaults(target_phase=10.0, skew_rate=20.0,
                                             laser_warmup_time=1.0, chopper_startup_time=0.5,
                                             chopper_settling_time=0.5),
            ),
            uuids.UUID_TARGET_CONTROLLER: partial(
                target_controller.main, motion_factory=target_controller.create_simulated_provider,
            ),
            uuids.UUID_SAMPLE_MOTION_CONTROLLER: partial(
                sample_motion.main, stage_factory=sample_motion.create_simulated_provider,
            ),
            uuids.UUID_EUV_ACQUISITION_CONTROLLER: partial(
                euv_acquisition_controller.main, source_key=SIMULATED_CAPTURE_SOURCE,
            ),
        })
    return targets


def main(stop_event: "multiprocessing.Event", *, backend: Backend = Backend.HARDWARE):
    targets = get_subsystem_targets(backend)
    m_client = LifecycleManager(uuids.UUID_LIFECYCLE_MANAGER)
    for subsystem_uuid, target in targets.items():
        m_client.add_subsystem(subsystem_uuid, target)

    try:
        while m_client.ok() and not (stop_event is not None and stop_event.is_set()):
            time.sleep(1)

    except KeyboardInterrupt:
        pass
    finally:
        m_client.close()

    return 0


if __name__ == "__main__":
    main(None)
