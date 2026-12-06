# IPI Chamber Control

Process-computer control software for the IPI EUV chamber. The package provides
the chamber subsystems, command-line tools, and the central Tk GUI.

## Local simulation

Hardware and simulation use this same checkout. Normal subsystem entry points
and the Windows lifecycle service select physical drivers. The simulation
launcher explicitly selects `Backend.SIMULATION` and supplies simulated
laser/chopper, target-motion, and sample-stage factories to the same controllers.
It starts an analytic acquisition service with the source identity
`simulated/dds-timing-analytic-seed-1`. A failed hardware connection never falls
back to simulation, and no environment variable implicitly changes the backend.

The lifecycle entry point accepts `backend=Backend.HARDWARE` (the default) or
`backend=Backend.SIMULATION`. `get_subsystem_targets()` builds the corresponding
Windows-spawn-compatible entry points without constructing devices. Individual
device subsystems also accept provider factories for tests and other explicit
compositions. Keep the simulation launcher as the normal way to run simulations:
it sets up the separate library and local services as well as selecting devices.

Use the existing Windows DDS and logger services. The launcher checks that the
logger is reachable, DDS supports resources, and no chamber subsystems are
already running. The registered chamber lifecycle Windows service should remain
stopped while the local simulation runs.

```powershell
# Validate backend wiring, existing services, and free capture ports.
& C:\euvl\chamber-ctl\scripts\run_simulation.ps1 -Check

# Start the simulated digitizer, all chamber subsystems, and the central GUI.
& C:\euvl\chamber-ctl\scripts\run_simulation.ps1

# Check ownership and two consecutive synthetic exposures, then shut down.
& C:\euvl\chamber-ctl\scripts\run_simulation.ps1 -SmokeTest
```

Close the GUI or press Ctrl+C in the launcher to stop its simulation processes.
The existing DDS and logger services stay running. `-Headless` omits the GUI.
`-DataRoot C:\path\to\new-simulation` selects another isolated library; an
existing nonempty directory is accepted only if it has this workflow's simulation
marker. Production `EUVL_PATH` and capture-host settings are overridden only in
the simulation processes.

The default root remains `C:\euvl\simulation-data`, preserving the library used
by the former `sim` worktree:

- `datasets` contains saved presets, device settings, calibration profiles, run
  records, and raw waveform artifacts.
- `exposure-settings.json` supplies the initial exposure settings. The initial
  three-second exposure uses a calibration labeled **SIMULATION ONLY**, an
  arbitrary software fixture with no measurement traceability.
- `spool` holds acquisition artifacts until capture persistence releases them.
- `logs` holds component output. Structured logs use the existing logger
  service's configured journal directory.
- `smoke-result.json` records the ownership checks, both run IDs, waveform counts,
  and HDF5 artifact names from the last successful smoke test.

The smoke test verifies that competing activities are rejected, an operator can
coexist with an activity, and releasing that operator leaves the activity intact.
It then runs two exposures, confirms ownership cleanup before the second start,
and reads back both runs' raw waveform HDF5 files. The simulated digitizer follows
the laser controller's DDS timing. The Acquisition GUI's simulator fault controls
can exercise missing triggers and PLL-lock failures through the usual commands.

The local ports are DDS `11750`, logger `11751`, and capture control/artifacts
`11760`/`11761`. For machines without registered services, `-IsolatedServices`
starts its own DDS and logger processes and stops them on exit; all four ports
must be free. Existing Windows services are never stopped to make room.

The Python entry point is `python -m chamber_ctl.simulation`. The PowerShell
wrapper selects this checkout's source paths explicitly. The separate physical
sample-stage service pins Python 3.13; simulation imports its shared client
definitions from source and runs the mock stage in process.

## Chopper controller readback

Laser Sync polls the MC2000B controller once per second by default. Its enable
state, internal target, and reference output frequency come from controller
queries, including changes made at the front panel. Enabling the motor and being
ready for laser synchronization are separate states. Readiness requires fresh
readback, an enabled motor, and a positive measured frequency within the
configured tolerance (inclusive, 2 Hz by default). Unknown or stale observations
cannot enable laser synchronization. A front-panel stop is never automatically
undone by restarting the motor.

**Set Chopper Target** writes the controller's internal setpoint and verifies it
by reading it back. Rejections, timeouts, and disconnected writes are reported
as failures; they are not queued for a later connection. The target editor follows
controller readback unless an edit is in progress. Changing a target while laser
output is active first disables that output; manual changes remain prohibited
during an active exposure.

The MC2000B's `refoutfreq?` reports its selected reference output. In TARGET output
mode this is a synthesized signal, so the application reports measured wheel
frequency and readiness as unavailable. External-reference mode cannot accept an
internal speed target. Input/output combinations using different blade slots also
report unavailable readiness rather than compare incompatible frequencies. The
application does not silently change reference or output modes.

After updating the code, restart the Laser Sync subsystem and GUI together to use
the new readback fields. With laser output disabled, the hardware acceptance check
is to start the chopper at 190 Hz from its front panel, verify ON/at-target and a
190 Hz controller target, change the target through the GUI and verify the front
panel follows, then change it at the front panel and verify the GUI follows. A
front-panel stop should show disabled/coasting before stopping; unplugging the
controller should show UNKNOWN rather than retain an old running state. Automated
tests use simulated serial/VISA devices and do not perform this hardware check.

## Acquisition Diagnostics

The central GUI's **Acquisition** tab displays bounded pulse-window previews
published by the EUV Acquisition Controller. It supports idle-only continuous
and one-shot diagnostic captures, manual flush and stop, and remote simulator
fault controls when the connected acquisition source advertises them.

Each preview includes up to 16 of the latest complete waveforms, with fewer
traces selected when needed to fit the DDS message limit. Selected traces keep
their full sample resolution. This preview limit does not reduce the raw
waveforms saved with an exposure.

For calibrated live dose and dose rate, open **Acquisition → Capture Diagnostics**
and choose the correct stored profile revision from its **Calibration** dropdown.
Use **Refresh** to reload the available profiles. Click **Start Continuous** or
**One Shot** to begin. The diagnostic tab owns this selection independently of
the exposure configuration panel; an exposure does not need to be configured,
started, or queued. The selected profile is bound to the acquisition controller's
configured capture source when the diagnostic starts.

Diagnostic dose accumulates from calibrated pulse reports, and the dose-rate
display uses a 500 ms rolling window. Transmitting time remains zero because a
diagnostic is not an exposure. Choose **Waveforms only (no calibration)** to
inspect pulses without converting them to dose. Waveforms and capture-integrity
monitoring remain available in this mode, while dose and dose rate show
**N/A** and the status says **dose calibration unavailable**. The rate also
becomes unavailable when no fresh pulse arrives within its rolling window.

The selection is kept in the current GUI session; select it again after reopening
the GUI. A diagnostic takes its calibration when it starts. Selection controls
are locked while capture is active or starting; stop the diagnostic before
choosing a different profile for the next capture. Command-line diagnostics
continue to run without a calibration selection.

The same operations are available through DDS from the command line:

```powershell
chamber-ctl acquisition test-start
chamber-ctl acquisition test-flush
chamber-ctl acquisition test-stop
chamber-ctl acquisition test-one-shot
chamber-ctl acquisition simulator-set pll_locked off
chamber-ctl acquisition simulator-restore
```

The chamber controller remains the sole Red Pitaya control client. HDF5
artifacts stay off DDS: experiment snapshots are persisted before their bounded
preview is published, while diagnostic snapshots are previewed, acknowledged,
purged, and deleted. Automatic cleanup is permitted only for sessions whose
persisted capture purpose is `diagnostic`.

Acquisition diagnostics require `ipi-euv-acquisition>=0.1.4` on the Red Pitaya
and process computer. The GUI does not start, stop, deploy, or otherwise manage
the acquisition service.

### Capture integrity

Capture Diagnostics includes a live five-second capture-integrity view. Samples
move from right to left and show capture rate, estimated lost captures per
second, and individual inferred gaps. The rolling window can be set to one, two,
or three seconds; two seconds is the default. Gap markers identify whether the
interval crossed an HDF5 snapshot boundary.

These values are timestamp-inferred estimates, not physical trigger-counter
measurements. The expected capture rate is one half of the configured chopper
frequency. Recorded trigger-disabled intervals split the analysis into separate
segments and are not counted as losses. The data model also accepts future
trigger ordinals and counter epochs so counter hardware can replace inference
without changing the surrounding UI contract.

DDS carries only bounded live telemetry, capped at 60 KiB. Dense failure windows
retain aggregate loss totals but may omit older on-screen gap markers; the GUI
reports the omission count. Full post-exposure cadence data is transported as
the HDF5 experiment resource rather than as a DDS blob. Cadence telemetry is
best effort and a publication failure does not stop an active capture.

Completed native exposures receive a strict `euv_capture_cadence.h5` resource.
Its interactive Plotly view supports zoom, pan, and the same one-, two-, and
three-second windows. Open it with **Open Last Exposure** in Capture Diagnostics
or **Capture Integrity (Selected)** for one selected row in Experiments.

## Passive Siglent observer

The Siglent comparison path uses two process-computer sidecars. Start
`euv-acquisition-siglent` first to own the VISA instrument and ports
`11762`/`11763`, then start `chamber-siglent-recorder` before exposure PREINIT.
The recorder subscribes read-only to exposure and laser timing state, attaches
source-qualified artifacts to the run, and publishes display-only `cur_dose`
and `cur_time` values from the exact bound calibration revision. The exposure
GUI shows those values beside the Red Pitaya totals. Siglent sequence-mode
updates arrive after each completed hardware sequence rather than after every
trigger. Interlock and stop decisions remain owned by the Red Pitaya acquisition
controller even when another source supplies the default post-run dose graph.

Configure acquisition sources from the direct exposure or batch editor and mark
exactly one as **Primary**. New runs store the bindings and primary key in the
scalar, versioned JSON tags `source_calibrations` and `primary_source`.
Each binding selects an immutable profile revision for one exact `(source kind,
source ID)` pair. They are not exposure settings, and list order, process start
order, and DDS discovery order have no meaning.

The source editor lists connected acquisition sources advertised through DDS,
along with the deployed Red Pitaya and any source already bound in the current
plan. Use **Other source...** only for offline commissioning. Its calibration
dropdown includes every stored immutable revision; **New...** creates revision
one in the same dataset and selects it immediately.

The deployed Red Pitaya key is `red_pitaya/red-pitaya`. A Siglent recorder uses
`siglent/<--source-id value>`. Both publish `Configured source: kind/id` as an
informational subsystem status item; Siglent observer subsystem UUIDs are also
derived deterministically from that exact key. Two processes claiming the same
logical observer key therefore cannot become separate sources accidentally.

Every completed source keeps its own analysis products. The primary Red Pitaya
uses its native HDF5 analysis. A primary Siglent uses its source-qualified
`captured` product for default dose and graph tags while retaining the exact
`legacy_compensated` product for comparison. The scalar `active_dose_product`
tag records the exact source, algorithm, and analysis resource selected. Old
runs without these tags retain their historical Red Pitaya/default behavior.

The recorder uses a binding only when both its source kind and source ID match
the recorder's configured identity exactly, then loads the exact profile UUID
and revision from the calibration repository. A run tag takes precedence over
a historical embedded-settings binding and the recorder CLI fallback. Configure
the fallback for runs that omit a binding for this recorder:

```powershell
chamber-siglent-recorder `
	--source-id "SDS2HBAX900425" `
	--calibration-profile-id "<profile-uuid>" `
	--calibration-revision 1 `
	--capture-host 127.0.0.1 `
	--dds-host 127.0.0.1
```

The profile revision must already exist in the same experiment dataset used by
the chamber controller. If no matching run or historical binding and no fallback
are present, the recorder logs a warning and deliberately skips the exposure.

The legacy `DummyOscilloscope` and `euv-acquisition-sim` do not implement the
Siglent sequence-batch protocol. For a local observer rehearsal, run the
dedicated service alongside the authoritative simulator:

```powershell
euv-acquisition-siglent-sim `
	--spool C:\temp\euv-siglent-sim-spool

chamber-siglent-recorder `
	--source-id "siglent-simulator" `
	--calibration-profile-id "<profile-uuid>" `
	--calibration-revision 1 `
	--capture-host 127.0.0.1 `
	--dds-host 127.0.0.1
```

The simulator and physical Siglent service share ports `11762`/`11763`, so only
one may run at a time. Both expose the same recorder-facing contract.

## Acquisition watchdog and long exposures

The acquisition watchdog in Laser Sync Controller latches an ALARM with the
original reason, session, and pulse/health ages. Stale acquisition health or a
reported pulse-loss condition commands laser trigger output off and requests the
normal coordinated exposure stop. Acquisition then drains and finalizes its data.
This does not stop the spinning chopper or claim that its beam path has closed.
Output-off acceptance is command status, not an independent optical measurement.

The watchdog retries failed output-disable and stop-delivery operations. A tripped
exposure cannot automatically resume when health returns. Its alarm remains after
stopping and clears at the next exposure preinitialization. The former phase-only
close/reopen protection is no longer used for acquisition faults.

Digitizer arming runs on the acquisition worker, leaving the DDS callback free
to deliver health and stop events during startup. Cancellation is checked before
arming and before reporting successful initialization. A recorded startup took
5.223 seconds and previously starved health delivery long enough to trip the
watchdog before arming completed.

Live dose is accumulated once per pulse. Long-exposure improvements use compact
board polling (acquisition service 0.1.7), discard per-pulse totals after their
snapshot is persisted, consume new reports between artifact imports, and use
bounded indexed cadence calculations. Full recovery inventories and final dose
analysis remain available. Validate with a long 95 Hz diagnostic/exposure after
updating both the board package and process-computer code; local regression and
benchmark results do not replace hardware validation.

### Timing observation queue recovery

The timing archive queue retains trigger/transmission changes rather than every
periodic status heartbeat; latest timing health still refreshes on every message.
Exposure frequency readback jitter does not create redundant archive entries.
The first producer timestamp of each retained transition is preserved.

A real overflow marks that run's timing history incomplete, detaches the failed
queue, and requests a stop. Deferred finalization retains the digitizer spool and
acknowledges the stop even if best-effort stream cleanup also fails. Timing intake
is sealed and checked before final dose promotion or permission to release data.
This addresses the 2026-11-17 incident in which 31 consecutive snapshot imports
occupied the worker for 131 seconds and overflowed its 1,024-entry timing queue.
All 174,452 accepted pulse records were persisted in that incident, but the run
required explicit recovery rather than being treated as successfully finalized.

## Device ownership migration

On the `source-control` branch, Laser Sync (including its chopper controls), target
motion, sample motion, and EUV Acquisition each declare a DDS `control` resource.
The `ipi-ecs` activity policy permits one managed activity and concurrent operator
claims. An exposure, laser diagnostic, continuous target-motion session, or capture
diagnostic holds activity ownership for its lifetime. A second conflicting
procedure is rejected with the ownership reason, including when both originate
from the same GUI subsystem.

Manual corrections use the same device events and KV setters as automation.
Operator claims permit phase, motion, configuration, and stop commands according
to each endpoint's existing validation. Existing device interlocks and exposure
continuation checks still apply. Releasing GUI control leaves another holder's
activity running and does not reset accepted configuration. Starting Laser ON or
Chopper ON while idle creates a GUI activity; making that correction during an
existing activity uses operator authority. The provider checks again at execution
so an operator ON queued behind activity cleanup cannot restart an idle source.

The current `ExperimentClient` lifecycle is a temporary compatibility bridge.
Exposure acquires all four resources before `can_begin`, targets those four
participants explicitly, and retains ownership through cleanup. The source
controller and the replacement exposure sequencing are subsequent migrations;
their device-level experiment subscriptions will be removed as those controllers
take over. Chopper phase remains Laser Sync configuration, not an exposure setting.

Commands queued before cancellation or disconnection must validate their original
authority before touching hardware. Activity release invokes provider cleanup and
does not complete until that work is confirmed. A sample move cannot be forcibly
interrupted by the current stage driver: cleanup waits for queued work and physical
motion to finish, and unavailable or non-draining hardware prevents reuse. Failed
cleanup requires provider recovery. Restarting the affected provider re-registers
its manifest and performs that reconciliation; it does not restart the old run.
Then the exposure controller's `reconcile_exposure_ownership` event verifies that
the old claims are gone before clearing its retained ownership barrier. Acquisition
artifact recovery remains explicit and may still be required separately.

`chamber-ctl acquisition test-start` now stays in the foreground while it holds the
diagnostic activity. Ctrl+C requests Stop and releases ownership. An observed
external stop or terminal diagnostic status also ends that session. One-shot
captures retain ownership until their capture and cleanup complete. GUI windows
release their sessions on close; disconnection revokes their old claims, and a
new explicit start is required for an interrupted activity.

Update the DDS server, `ipi-ecs`, providers, and chamber clients together. Old
clients cannot write protected endpoints without claims. The historical
`chopper.TargetController` entry point forwards to the current protected provider.
The old `OscilloscopeSubsystem` exposure participant explicitly rejects lifecycle
entry because its independent step-dose laser commands cannot share the exposure
controller's activity; its data readers and analysis helpers remain available.
Use EUV Acquisition Controller for primary capture and the Siglent recorder for
observer capture. The standalone Siglent observer's separate acquisition TCP
connection is outside these four DDS resources and still needs its own ownership
integration. Raw instrument connections are likewise outside DDS enforcement.

The migration preserves the existing scheduler automation lease and experiment
submission/stop interfaces. It does not yet introduce a source controller,
Langmuir orchestration, or a new acquisition file format. Focused ownership tests
and local loopback integration tests precede a full simulator rehearsal; neither
substitutes for hardware validation.
