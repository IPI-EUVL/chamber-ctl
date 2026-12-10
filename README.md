# IPI Chamber Control

Remote clients, experiment analysis, and hardware services for the IPI EUV chamber.
The default package includes the central Tk GUI, the writable experiment browser,
and the numerical data API. Hardware dependencies are opt-in.

## Install on an analysis or remote-control computer

On Windows, start with Git and Python 3.11+ installed, including Python's Tcl/Tk
component. Download the `install` directory (or the small **IPI-Client-Setup** ZIP)
and double-click **Setup.cmd**. Keep its four files together. Setup creates a
private virtual environment, obtains the IPI packages from Git, and installs
their third-party dependencies from the Python package index. It uses uv when
available and otherwise installs uv into a private tools environment.

On first setup, select the **datasets directory containing `library.sqlite3`**,
such as the locally synced library on Box. The optional ECS hostname/IP is only
needed for remote chamber operation. If repository access requires authentication,
Git must already have access using the user's normal Git credentials.

Setup creates desktop shortcuts for **IPI LP Notebooks**, **IPI Experiment Browser**,
**IPI Chamber Control**, and **Update IPI Client**. Jupyter uses the environment's **IPI LP analysis**
kernel. The experiment browser retains metadata/tag editing and saving analysis
revisions. Raw LP readers and numerical analysis are available from the same
environment. No manual venv activation, administrator rights, or machine-wide
environment variables are required. Installation and updates require network access.

The default installation folder is `%LOCALAPPDATA%\IPI\ChamberClient`, usually
`C:\Users\YourName\AppData\Local\IPI\ChamberClient`. This is a per-user location;
the installer does not require a `C:\euvl` directory. The Python environment lives
under `environments\client`, and notebooks live separately in `Notebooks`.
An existing installation from the earlier bundled installer reuses its environment.
Setup keeps its update scripts and requirements inside the installation folder,
so the original download can be removed after installation.

Close the client GUIs and Jupyter before updating, then double-click **Update IPI
Client** or rerun **Setup.cmd**. Updates fetch the current Git revisions, reinstall
the IPI packages even when their version numbers are unchanged, and update their
dependencies in the same environment. Saved settings, notebooks and unrelated
additional packages are retained. Ordinary daily launchers do not update packages.
Use `Configure-Library.cmd` in the installation folder to change the library or host.

Client preferences are stored in the platform's user configuration directory as
`chamber-ctl/client.json`. Explicit command arguments take precedence over existing
`EUVL_PATH`/`ECS_HOST` settings, which take precedence over saved preferences.
`EUVL_PATH` remains the **parent** of `datasets` for existing chamber installations;
`--data-path` and saved preferences identify the **datasets directory itself**.
An optional `CHAMBER_CTL_CONFIG` points at a separate preferences file. The public
remote launcher uses the standard ECS service ports.

For an existing Python environment, the package options are:

| Installation | Functionality |
| --- | --- |
| `ipi-chamber-ctl` | Remote GUIs, writable experiment browser, NumPy/HDF5 readers and analysis |
| `ipi-chamber-ctl[notebook]` | Core plus JupyterLab and ipykernel |
| `ipi-chamber-ctl[hardware]` | Core plus serial/VISA, legacy simulator SciPy, and Windows service support |

The Python minimum is 3.11, matching NumPy 2.4's supported interpreters. GUI use
requires a Python build with Tcl/Tk. The Windows installer checks the selected Python.
The physical sample-stage package and vendor runtimes such as LabJack LJM remain
separate device-specific installations; remote clients do not require them.

The standard requirements file can also be used directly in an existing virtual
environment; it contains ordinary Python Git requirements:

```powershell
python -m pip install --upgrade -r install/client-requirements.txt
```

The installer additionally refreshes and reinstalls the IPI packages to pick up
new commits with unchanged package versions. After installing:

```powershell
chamber-setup
chamber-browser --type langmuir
chamber-gui --host 192.168.1.100
chamber-install-check --notebook
```

The setup command can also run without dialogs:

```powershell
chamber-setup --data-path 'C:\Users\YourName\Box\EUVL\datasets' --host 192.168.1.100
```

`chamber-install-check` exercises a temporary synthetic library, HDF5 waveform
round-trip, NumPy current conversion, GUI imports and Tk plotting without contacting
chamber services. If a library is configured, the check opens that library read-only;
this does not change the browser's editing capabilities. `--notebook` additionally
checks JupyterLab/ipykernel, and `--no-gui` permits a headless data-only check.

## Start an LP analysis notebook

Setup places **LP_Data_Quickstart.ipynb** in the installation's `Notebooks`
directory. Open **IPI LP Notebooks**, open that notebook in JupyterLab, and use
the **IPI LP analysis** kernel. Run the cells from the top with Shift+Enter.
The notebook prints its Python executable and resolved library path first.

The walkthrough uses `ExperimentReader` to query and list LP runs, lets you
select one by row or UUID, and uses `iter_langmuir_waveforms` to read a capture.
It exposes ordinary NumPy arrays for sample times, raw channel voltages,
capture timestamps and converted probe current. Recorded voltage waveforms are
available when that channel was captured. It also loads saved chamber pressure
and calibrated EUV intensity into NumPy arrays, with host timestamps, units and
per-observation statuses. These series use a common elapsed-time origin but are
not pulse-aligned; warnings and missing-data gaps remain visible.

The conditions cell uses `load_langmuir_run(...).conditions`, including pressure
fallbacks for older captures. This reads every capture in the selected run and
may download many files from Box; set `LOAD_CONDITIONS = False` to skip that step
and keep the default waveform read to one capture. Optional plots show one
waveform and the pressure/EUV histories. The optional final cell loads all raw
captures into memory, preserving each capture's own time axis.

Leave `DATA_PATH = None` to use the configured library, or set it to an explicit
datasets directory. Edit `QUERY` for name/date/tag filters, then select a run.
The walkthrough reads the library without modifying it. The separate experiment
browser retains its normal editing capabilities. Array rows are waveform records;
a hardware-averaged record can represent multiple contributing pulses.

The template is included in the Python package, so Git updates deliver its latest
version. Setup copies it only when that notebook filename is absent and preserves
any existing copy and your edits. To obtain another fresh copy, choose a different
output directory with `python -m chamber_ctl.cli.examples --output <directory>`
using the client environment's Python.

For an isolated installer test on a development machine, pass both `-InstallDir`
and `-ConfigPath` to give the test its own environment and preferences. Use
`-NoShortcuts -NoLaunch` to avoid replacing the normal desktop shortcuts or opening
Jupyter automatically. `-RequirementsPath` can select local source directories
for testing local chamber/ECS changes. Launch
`Open-LP-Notebooks.cmd` inside that test installation when ready.

## Git sources and installer maintenance

`install/client-requirements.txt` selects the IPI repositories and branches:
chamber and ECS use `main`, acquisition uses `master`, and `segment_bytes` and
`mt_events` use `main`. Push fixes to the selected branches, then run Update IPI
Client on the analysis computer. A new ZIP is not required for ordinary package
fixes. Only committed remote revisions are installed; another computer's local
working-tree changes are never included.

Requirements may use a branch, tag or commit when a different revision is needed.
Advanced setup options include `-InstallDir`,
`-PythonExe`, `-RequirementsPath`, `-DataPath`, `-EcsHost`, `-ConfigPath`,
`-NoShortcuts`, and `-NoLaunch`. A custom requirements file is retained for later
updates. `installed-requirements.txt` records the installed versions and Git commit
IDs for troubleshooting.

Keep the environment outside the synced data folder. Virtual environments should
be recreated by setup when moving to another computer, rather than copied. To
distribute the installer initially, ZIP the four files in `install`; no wheels,
Python runtime or package release build is required.

## Local simulation

Hardware and simulation use this same checkout. Normal subsystem entry points
and the Windows lifecycle service select physical drivers. The simulation
launcher explicitly selects `Backend.SIMULATION` and supplies simulated
laser/chopper, target-motion, sample-stage, and vacuum factories to the same controllers.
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
It also commands a simulated MFC, verifies flow and pressure response, and returns
its setpoint to zero. It then runs two exposures, confirms ownership cleanup before the second start,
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

## Vacuum controller

The central Tk GUI's **Vacuum** tab displays HPT200 pressure and Alicat flow,
confirmed setpoint and gas. All pressure readouts use **mTorr** and all flow
readouts, ranges and entries use **SCCM**, irrespective of magnitude or the MFC's
configured serial units. Conversion to native command units happens at dispatch.
**Settings…** edits the single chamber pressure target,
pressure/flow limits, alarm margins and PID gains. Source shutdown requests and
acknowledgments are integrated as described below. Gate-valve control and source
pressure startup gating remain future work. No software-accessible foreline
gauge is assumed.

**Enable gas flow** grants permission to send positive flow commands; it does
not open an MFC, restore a previous setpoint, or start pressure regulation.
Gas permission always starts **OFF** and is never saved. At subsystem startup,
the controller requests and verifies zero on every configured MFC. Enable remains
unavailable until all zero setpoints are confirmed. With permission enabled,
apply an individual MFC setpoint or select **Start regulation** to start flow.

**Gas OFF** is an explicit operator override: it immediately inhibits positive
commands, disables regulation and requests zero on **every configured MFC**,
including while the source is running or unknown. It takes priority over
setpoint maintenance. Gas OFF remains available while DDS is connected,
even with stale or missing readings, and is processed before ordinary queued
commands. A serial operation already in progress must finish its bounded I/O;
any positive write crossing Gas OFF is followed by a zero request. The GUI
distinguishes inhibition from confirmed zero setpoints. Unconfirmed stops remain
errors and are retried during polling; they block re-enabling gas. Zero setpoint
confirmation does not assert that measured residual flow is already zero.
Re-enabling gas never restarts regulation or replays queued positive commands.

The PID uses pressure in **mTorr** and output in **sccm**:

- P: sccm/mTorr.
- I: sccm/(mTorr·min); integral updates use actual elapsed seconds divided by 60.
- D: sccm/(mTorr/sec); filtered derivative acts on measured pressure.

The controller uses measured elapsed time, output clamping, anti-windup and
confirmed-command tracking on activation. Duplicate/stale samples do not
advance the integral. The minimum/maximum flow bounds clamp normal PID output;
measured flow is checked independently against those bounds. Emergency zero
bypasses a positive minimum. Alarm margins are measured inward from both range
limits, with inclusive alarm boundaries; errors occur outside the hard limits.
Hard faults publish DDS `StatusItem.STATE_ALARM`; automatic sounds require
pressure regulation to be enabled.

On the initial **Start regulation**, low-pressure errors and near-low-pressure
warnings are temporarily bypassed while the chamber fills. A separate information
status item and both GUIs explicitly show **Building pressure — low-pressure
warning temporarily bypassed**. The bypass has no timeout: it ends when valid
pressure rises strictly above `minimum pressure + pressure alarm margin`.
Later pressure drops trigger normal warnings; changing settings or retrying Start
does not restart the bypass. Stop / protect ends it immediately. Invalid/stale
pressure, overpressure, and flow faults/alarms retain their usual priority.

Once armed, the priority rules are:

| Condition | Action |
| --- | --- |
| Explicit Gas OFF | Inhibit positive commands, disable regulation and verify zero on all MFCs regardless of source state. Request source shutdown if regulation/protection was active; no automatic restart. |
| Brief instrument communication failure with a recent valid sample | Hold the current output and PID history while polling for readback. Show a communication warning, without a new gas-off command or audible fault alarm solely for that missed exchange. |
| Pressure above maximum | Command and verify zero on **all configured MFCs**, alarm, request source shutdown. No fault latch: fresh pressure at/below maximum permits regulation to resume. Other MFCs remain at zero. |
| Pressure missing, stale, invalid or out of time order | Same zero-all priority, including while source runs. Report any unconfirmed zero command. |
| Pressure below minimum or measured flow outside bounds | Error/alarm and shutdown request; continue pressure regulation when usable measurements/actuator control remain available. |
| Pressure or flow reaches an alarm margin | Audible alarm and warning status. |
| Stop / protect with source running or unknown | Continue regulating to the requested pressure setpoint and request shutdown. |
| Stop / protect with fresh matching source safe-stop confirmation | Verify zero, then release PID output ownership. |

Normal regulation and shutdown protection use the same requested pressure
setpoint. Stop / protect retains PID history and continues aiming for that target
until fresh source confirmation allows flow to stop. There is no separate
protective-pressure setting or source-dependent target change. Overpressure,
unavailable pressure and explicit Gas OFF take precedence.

A failed pressure exchange retains its last good value and original timestamp,
with **Last good reading** and the communication error visible in the GUI. It
does not make that observation newer. Recovery is bounded by the smaller of
`stale_after_s` and the pressure controller's `sample_timeout_s` (normally three
seconds). An expired pressure sample still commands zero. Checksum/framing
errors and serial timeouts receive this bounded treatment; a valid device error
or invalid pressure value remains an immediate fault. Regulation cannot be
started using a reading currently awaiting communication recovery.

An MFC write with a lost reply has an unknown outcome: its displayed setpoint is
unavailable until a subsequent read confirms the actual value. The controller
holds while that read is pending, without replaying the write or substituting a
zero command. Persistent loss reaches the existing actuator-unavailable fault
and source-shutdown path. Wrong units, changed gas, or a materially different
acknowledgment remain validation failures rather than communication grace.

Controller exceptions remain latched even after a healthy control tick or a
settings change. **Clear controller fault** in the Vacuum tab explicitly clears
that latch through `pressure_control` with `{"action":"clear_fault"}`. Clearing
requires a fresh healthy control iteration, no active faults, and no pending or
failed settings save. It does not enable gas, restart regulation, or restart the
source. Pressure/flow limit handling retains the recovery behavior in the table
above; the explicit clear action applies to the latched controller fault.

Loss of actuator communication may prevent zero or pressure protection; the
state reports this uncertainty. Closing a GUI or releasing its operator claim
does not stop autonomous regulation. Stopping the entire subsystem/process
ends software control; an independent hardware interlock is needed to act
during a process crash, frozen serial driver or power/network failure.

The controller is a normal lifecycle subsystem with its own `control` resource.
Reads do not claim control. GUI writes use an operator `ResourceSession`, and
queued commands recheck authority before execution. Status and command traffic
use DDS (`state` JSON, protected `set_mfc_setpoint` JSON containing
`channel_id`, native-unit `value`, and `gas_generation` for positive values,
and protected `pressure_control` JSON). The `gas_enable` and `enable` pressure
actions also require the latest `state.control.gas_generation`; `gas_disable`
requires only its action. Generation changes invalidate requests queued before
an OFF/ON cycle. Manual writes
to the regulated inlet are blocked while PID/protection owns it; a pressure
trip blocks all inlet manual writes. Serial work runs off the GUI and DDS callback threads.
Stale, disconnected, or invalid readings become unavailable instead of zero.
Confirmed setpoints change only after verified readback. Failed positive writes
are never replayed on reconnect. Connecting, disconnecting, or closing the GUI does not
implicitly change a hardware flow setpoint.

Pressure settings are saved in the experiment library under `EUVL_PATH/datasets`,
in **Vacuum Pressure Controller Save State**, like the laser tuning record.
Saving runs separately from serial control; failures report that settings were
applied but not saved. Physical settings start unconfigured. The settings dialog
requires explicit values and a channel selection before arming.

Older saved settings remain compatible: the retired `safety_pressure_mtorr`
field is ignored when loading, while the main setpoint, gains, limits and alarm
margins are preserved. Subsequent saves omit that field. Both vacuum GUIs display
one pressure setpoint. The DDS `effective_setpoint_mtorr` field remains for
existing consumers and equals the requested setpoint whenever regulating or
maintaining pressure pending source shutdown.

Simulation is selected by the existing simulation launcher and uses the same
controller and GUI. It starts with one chamber gauge and one clearly labelled
simulated MFC with a 20000 SCCM capacity at zero flow. The plant's steady operating
point is **1000 mTorr at 35 SCCM**. Pressure
depends on total standard flow rather than the MFC's full-scale capacity.
Its demonstration settings are 1000 mTorr target,
800–1200 mTorr pressure bounds, 0–70 sccm flow bounds, pressure/flow alarm margins
of 50 mTorr/5 sccm, and P/I/D 0.01575/0.42/0.007875 in the displayed units.
Saved settings take precedence over these defaults. Gas permission and regulation
still start disabled.
Measured flow and pressure respond with a simple deterministic model. This is a software
test fixture, not a calibrated chamber or hydrogen-flow model. It opens no serial
ports and does not load the process computer's physical vacuum settings.

The GUI's **SIMULATION/HARDWARE** label comes from the controller's explicit
`state.backend` field over DDS. The simulation launcher selects the simulated
provider in the lifecycle manager, and that provider reports `simulation`; the
serial provider reports `hardware`. The GUI does not infer simulation from
readings, computer identity, or unavailable instruments.

Physical settings are loaded once at controller startup from
`EUVL_PATH/vacuum-settings.json`. Copy `examples/vacuum-settings.json` there on the
process computer and fill in its actual ports and verified device settings.
Restart **Vacuum Controller** through Lifecycle after changing the file. A
missing file leaves hardware unconfigured; malformed settings report an error.
Neither condition selects simulation. Hardware is still the default backend.

The example describes the process-PC connections verified on 2026-12-06:
HPT200 on COM11, address 13, 9600 baud/8N1, and the **RS232**
MC-20SLPM-D/5M on COM7, ID N, 19200 baud/8N1, firmware 10v02.0-R24, reporting H2.
MFC writes remain disabled, and its ordinary-frame units are unverified. Add a
second gauge with a different numeric address or additional MFCs with unique
letter addresses as they are installed. Do not put both buses on one port.

Before enabling the real MFC:

1. Confirm the process computer's serial port numbers have not changed.
2. Verify firmware support for Alicat `LR`/`LS` (firmware 9v00 or newer), mass-flow
   control, reporting units, and response field layout. This driver intentionally
   rejects unsupported legacy `S` commands. Field indices include the address at
   index 0; the example is the ordinary seven-field gas-controller reply.
3. Verify the selected gas and usable full-scale range for the installed device.
   Its original N2 specification does not establish its current H2 configuration
   or range. The example's `20.0` SLPM is the model's nominal rating, pending this
   check. The driver reads gas and unit/control information; it never changes gas,
   applies an inferred gas conversion, or changes the controller's units.
4. Set `full_scale`, `units`, `unit_code`, `expected_gas`, and layout to those
   verified values. Also set `measurement_units` for the ordinary mass-flow field
   and `frame_setpoint_units` for its setpoint field. These may differ from the
   explicit LS command units. Physical PID requires both, using verified SCCM or
   SLPM (SLPM × 1000 = sccm). Then enable `writes_enabled` and restart the subsystem.
   Every write still checks reported gas and units and verifies the returned
   setpoint. A timeout reports an uncertain result rather than resending it.

`units` / `unit_code` select explicit command units: `SLPM` / `7` or `SCCM` / `12`.
They need not match the instrument's display units. Labelled `LR` and `LS`
readbacks are validated and converted into those command units; ordinary-frame
units still come from the separate commissioned fields above. Invalid replies
identify the operation, configured/reported units, and raw response. Hardware
JSON changes take effect when Vacuum Controller restarts.

An ordinary frame reported in SCCM needs `measurement_units: "SCCM"` and
`frame_setpoint_units: "SCCM"`, even when command units remain `SLPM` / `7`.
A null field preserves the legacy assumption that its units equal the command
units; it does not discover units from the device. That assumption can appear
correct at zero and fail at every nonzero setpoint. Startup logs warn about these
unset fields, and comparison errors include the LS value, raw ordinary-frame
setpoint, configured conversion, and both replies. Explicit frame units are also
required before physical pressure regulation can report ready.

The protocol reference is Alicat's [Serial Primer](https://documents.alicat.com/Alicat-Serial-Primer.pdf).
Read-only commissioning queries for firmware 10v02 are `NLR`, `NLS`,
`NFPF 5 12` (mass-flow full scale in sccm), and multiline `N??D*` (ordinary-frame
field units/layout), each terminated by CR. The standalone instrument checker
supports these with `--mfc-metadata`. Ordinary polling alone cannot establish
flow units. Do not infer the LR reply layout from the firmware version alone:
the process MFC reports limits even though the primer associates them with 10v05+.

The runtime Alicat protocol was checked against the manufacturer's Serial Primer
(February 2023, revision 2) and
[MC operating manual](https://documents.alicat.com/manuals/DOC-MANUAL-9V-MC.pdf):

| Exchange | Response checked by the driver |
| --- | --- |
| `NLS`, `NLS <value> <unit>` | Address, actual setpoint, requested setpoint, unit code, label (primer p. 12). |
| `NLR` | Mass-flow variable 37, validated units, and optional limits. The primer p. 15 describes units before limits; the process MFC returned `N 37 +00000 +20000 12 SCCM`, with limits first. Both explicit layouts are accepted. |
| `N` | Configured ordinary-frame layout; the standard MC fields are pressure, temperature, volume flow, mass flow, setpoint, gas after the address. Units are not included (manual pp. 23–24). |

The captured LR reply is a regression fixture, including full zero-command
confirmation. Limits are converted before applying the configured full-scale cap;
nonfinite/reversed limits and inconsistent units remain invalid. A four-field LR
reply remains supported without pretending it reported instrument limits.
Documented appended status codes are named in errors (for example `HLD`, valve
hold), rather than reported as generic layout faults. Such frames remain rejected;
the driver does not discard device statuses or cancel overrides automatically.
The three exchanges use the configured 8N1 serial connection and CR-terminated
commands. Gas selection, tare, streaming, and device-unit configuration commands
are not part of this runtime driver.

Numeric comparisons use the last decimal place actually returned by the MFC,
converted into command units, with a bounded tolerance. This accommodates a
fractional PID demand being reported at whole-SCCM precision; it does not accept
an arbitrary clamped value. Zero confirmation remains exact.

For commissioned ordinary-frame units, a full normal poll validates `LR`, `LS`
and the ordinary frame. A setpoint change immediately following that poll uses
its validated limits, sends the absolute `LS` command, then reads one independent
ordinary frame to confirm the setpoint, gas and measured flow. This reduces the
write from seven exchanges to two. The full-validation cache lasts at most one
poll interval (also capped by `stale_after_s`); writes never extend it. Expiry
requires full validation, and failures/restarts invalidate the cache. Legacy
profiles without explicit frame units retain the full validation sequence.
Gas OFF retains its independent exact-zero confirmation sequence.

`poll_interval_s` is a start-to-start target, with a new default of **0.2 seconds
(5 Hz)**. Existing JSON values remain authoritative; change an explicit `0.5`
to `0.2` to request 5 Hz, then restart Vacuum Controller. Serial work counts
toward the interval; missed slots are skipped without a burst of catch-up writes.
The GUI displays actual and requested polling rates, and logs report interval
overruns. The attainable rate depends on serial response times and device count;
changing the rate does not change the time-based PID gain units.

HPT200 pressure reads use parameter **740** and retain the exact mantissa/exponent
payload as `pressure_raw` in channel telemetry. Parameter **303** is read every
five seconds for independent gauge-health status. The GUI and logs report the
code, its description and health-readback availability; `Wrn001` identifies
automatic fallback after filament 1 failure. A missing health reply does not
discard a valid pressure reading. No filament, degas, gas-correction or gauge
configuration commands are sent. See the manufacturer's
[HPT200 operating instructions, parameter and LED tables](https://www.shop.buschgroup.com/api/empolis/resource/environment/project1_p/documents/pfeifferSharepointProd/16734-PG0024BEN_D.pdf#page=27).

Vacuum logs use subsystem `Vacuum Controller`. They include startup configuration,
manual setpoint/pressure-command results, channel faults and recovery, gas-off
confirmation, and changes to regulation/source-shutdown state. Setpoint records
include the channel, requested value, and command units. Repeated unchanged
faults and ordinary polling do not produce repeated records; changing fault
details are rate-limited while recovery is reported immediately. Logging failure
does not interrupt a control command or the watchdog.
Serial timeout errors include the port, timeout, request and bounded received
bytes; setpoint validation errors include the requested/returned values and raw
reply. These diagnostics distinguish missing bytes, wrong replies and genuine
setpoint disagreement without logging every normal PID adjustment.

### Local and remote audible alarms

Automatic sounds are quiet whenever pressure regulation is disabled, including
manual-flow operation, Gas OFF and Stop / protect. Visual warnings, errors and
shutdown requests remain visible. The explicit **Test tone** works independently
of regulation so the speaker can still be checked.

While regulation is enabled, the subsystem plays a 1500 Hz sine tone for one
second, then silence for one second (0.5 Hz, 50% duty) for alarms. During initial pressure build-up it instead
beeps at 1000 Hz for 150 ms each second (1 Hz, 15% duty). Any alarm or watchdog
failure overrides this build-up indication. A separate desktop GUI uses the same sounds and normal
ipi-ecs DDS; it needs no instrument connection or operator claim:

```powershell
.\scripts\run_vacuum_alarm.ps1 -Computer 192.168.1.100
# Or, from an installed environment:
python -m chamber_ctl.gui.vacuum_alarm --host 192.168.1.100 --port 11750
```

Enter the process computer's IP/name and select **Connect**. The viewer displays
pressure, pressure setpoint, flow, mode and faults. **Test tone** tests
that computer's audio. Explicit Disconnect disarms that viewer. If the last
trusted, advancing heartbeat reported regulation enabled, loss of DDS or an
advancing control heartbeat sounds the alarm. A confirmed idle controller stays
quiet on loss; stale or duplicate disabled publications cannot silence an active
watchdog. With no trusted initial state, missing heartbeat also times out and
sounds (default 5 seconds). Cached publications cannot refresh the watchdog.
Heartbeats advance only after polling, control calculation and actuation finish.
The local alarm also watches this progress independently of the serial worker.
Windows audio requires a working desktop session/device; a background service
may lack one. Remote audio and operator response should be checked on deployment.

### Source integration contract

The source controller subscribes to vacuum `state.control`, including
`shutdown_requested`, `shutdown_request_id`, `faults`, `mode` and `source_state`.
A request stops an active source session through its ordinary shutdown sequence.
For a laser started through the lower-level manual controls, the source uses an
operator claim and the same laser OFF endpoint to service the request.
The request ID stays stable within an episode. The source publishes a cached
ByteType JSON property named `vacuum_interlock` from `UUID_SOURCE_CONTROLLER`:

```json
{"boot_id":"new-unique-id-at-source-start","sequence":123,"running":false,
 "safe_to_stop_flow":true,"shutdown_request_id":"current-vacuum-request-id"}
```

The sequence advances with completed source decision cycles. Initial or
new-boot state requires another advancing report; reports expire after 3 seconds
using local receive time. Repeated/reordered packets do not refresh it. A safe
stop requires `running=false`, explicit `safe_to_stop_flow=true`, and an
acknowledgement of the current request when one exists. Missing/stale source
state remains unknown and retains protective regulation. An idle source with
unconfirmed laser output is also shown as unknown. Confirmation requires
fresh connected laser-OFF readback and no pending source enabling work; an idle
source state alone is insufficient. It does not depend on an optical sensor or
on target/chopper shutdown confirmation.

Vacuum shutdown requests prevent a new source start until an advancing vacuum
report clears the request. A recovered pressure reading never restarts the source
automatically. A new source run requires an explicit start. The integration does
not add pressure or gas-regulation startup gating: Source ON still uses the
existing target/chopper readiness checks. Both hardware and simulation use this
same request/acknowledgment exchange; the simulator no longer assumes a stopped
source. Isolated vacuum unit tests supply source reports explicitly.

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
internal speed target. For the high-precision 2/100 and 10/100 blades, readiness
accounts for the selected input/output slot ratio. For example, a 9500 Hz outer
reference corresponds to a 950 Hz inner output on the 10/100 blade, or a 190 Hz
inner output on the 2/100 blade. The controller target is converted to the selected
REF OUT ring before comparison. **Output Tolerance (+/- Hz)** in Laser Sync uses
measured output-frequency units (2 Hz by default), so the 2/100 example accepts
188 through 192 Hz. This setting is saved with the other laser settings through
the protected `chopper_output_tolerance_hz` KV; older saved configurations use
the 2 Hz default. The reference-target editor continues to use controller REF IN
units. Status reports measured output, expected output, output tolerance, and
controller target explicitly. Published laser/acquisition timing retains the raw
measured REF OUT value. Changing the blade or
reference/output selection restarts settling. Unsupported dual-frequency output
combinations remain unavailable. The application does not change reference or
output modes.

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

The source controller owns pulse-loss policy. An exposure binds its selected
capture session's neutral health observations before granting beam permission.
The source checks report progress only while transmission is expected, allowing
a first-report grace period. Blocked warmup and the intervals between samples do
not require photodiode pulses. Optional monitor bindings allow another procedure
to use an acquisition source that has no live photodiode monitor.

Missing expected reports or stale monitor health faults the source and stops the
exposure through its normal lifecycle. Acquisition drains and finalizes its data;
it does not decide whether to pause the target or restart the laser. Returning
reports do not restart a faulted source. Output-off acceptance remains command
status, not an independent optical measurement.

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
motion, sample motion, EUV Acquisition, and the source service each declare a DDS `control` resource.
The `ipi-ecs` activity policy permits one managed activity and concurrent operator
claims. An exposure, laser diagnostic, continuous target-motion session, or capture
diagnostic holds activity ownership for its lifetime. A second conflicting
procedure is rejected with the ownership reason, including when both originate
from the same GUI subsystem.

Manual corrections use the same device events and KV setters as automation.
Operator claims permit phase, motion, configuration, and stop commands according
to each endpoint's existing validation. Source policy and exposure continuation
checks govern automated operation. Releasing GUI control leaves another holder's
activity running and does not reset accepted configuration. Starting Laser ON or
Chopper ON while idle creates a GUI activity; making that correction during an
existing activity uses operator authority. The provider checks again at execution
so an operator ON queued behind activity cleanup cannot restart an idle source.

Laser Sync and target motion no longer participate directly in experiment
lifecycle events. Exposure owns a source activity and retains sample motion and
acquisition as its run participants. Generic ECS lifecycle sequences put source
preparation before sample preparation, and beam permission after both run
participants have initialized. A batch automation scope retains the warm source
between runs; a standalone exposure closes its source scope when it finishes.
Chopper phase remains Laser Sync configuration, not an exposure setting.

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
connection is outside these DDS resources and still needs its own ownership
integration. Raw instrument connections are likewise outside DDS enforcement.

The migration preserves the existing scheduler automation lease and experiment
submission/stop interfaces. It does not yet introduce Langmuir orchestration or
a new acquisition file format. Focused ownership tests
and local loopback integration tests precede a full simulator rehearsal; neither
substitutes for hardware validation.

## Source controller

This migration removes the old protected laser/target experiment endpoints and
the acquisition pulse-recovery endpoint. Stop the chamber clients and restart
the existing DDS service once after updating (`Restart-Service -Name
'ipi-ecs-DDSServerService'` from an Administrator PowerShell). DDS intentionally
retains protected endpoint requirements for its current authority epoch, so a
provider restart alone cannot replace these manifests. The logger service does
not need restarting.

The source service sequences the existing target-motion and Laser Sync providers
through their protected DDS commands. It has its own `control` activity resource;
the source holds lower device activity claims while running, and operator claims
still permit direct corrections through the same device endpoints. It does not
know about sample slots or photodiode calibrations. Vacuum shutdown requests are
integrated with source shutdown and status acknowledgments. Pressure and
gas-regulation startup gating remain deferred.

Automated source startup requires a running target profile and a settled chopper before laser
trigger output is enabled. Homing and jogging do not qualify as profile motion.
The blocked/preinitialization phase is established before enabling output, and
laser warmup uses the configured elapsed-time interval. Target pause, loss of
fresh target status, or loss of chopper readiness disables laser output. A source
fault does not restart automatically when its inputs recover.

Target profile motion is monitored throughout startup, including chopper settling
before laser output is enabled. If the profile stops or completes its finite
repetitions, startup aborts immediately and retains that reason through cleanup.
An exhausted profile must be reset or extended before another source start.
Startup status identifies the current wait (target motion, chopper settling,
laser readback or warmup), and timeouts identify the unmet condition. A cleanup
failure is reported separately from the original startup failure.

There is no independent shutter. The blocked phase stops downstream EUV exposure
while the laser continues ablating the target. Thus target motion must continue
while the source is warm and blocked. Neither that phase nor the photodiode can
confirm laser extinction: the photodiode is behind the same chopper. State and
cleanup reports describe device acknowledgments, not an optical measurement.
Normal source shutdown commands laser output off before stopping target motion
and the chopper. Watchdog expiry is deliberately simpler: the laser disables
output and the target independently stops its profile. The chopper can remain
running. There is no cross-device shutdown-confirmation dependency in these
fallbacks; command failures remain visible and ownership cleanup reports them.

Devices do not subscribe to each other's state or implement pulse-loss policy.
Their `control_heartbeat` KV uses the generic ECS `CommandWatchdog` under the
current activity claim, with a 1.5-second local timeout. The source's decision
loop renews these permissions during automated operation. A manual GUI activity
supplies its own permission through the same protected endpoint. Operator claims
can make corrections but cannot renew another activity's watchdog. Heartbeats
never enable hardware or reapply phase settings; an explicit device command is
still required. Expired sessions cannot be revived by delayed heartbeats.

The protected `source_on` event accepts an optional `chopper_frequency_hz` and
returns a new source session ID. The activity
owner uses `source_permit` with JSON `{session_id, run_id, allowed}` to authorize
transmission after warmup. Permission expires unless refreshed, and an old
session cannot authorize a new one. Withdrawal closes the EUV path while keeping
the source running. `source_off` ends the session and cleans up its device claims;
operators can request it without taking activity ownership away from automation.
Repeated permission heartbeats do not rewrite an operator's live phase correction.
The permit response acknowledges the permission update; a caller must wait for
fresh blocked-phase status before moving a sample. Phase-status fields remain
separate from permission, since an operator can also correct phase directly.
An optional `source_monitor` binding identifies the current run, capture session,
provider and source. The controller consumes capture progress observations, not
the acquisition subsystem's former pulse-loss/recovery policy flags.

Laser Sync now has a persistent `chopper_settling_time` setting in seconds and a
matching GUI field. This is the continuous interval of fresh, enabled frequency
readback within the existing tolerance; stale/out-of-tolerance readback or a
disabled chopper resets settling. It is separate from the startup timeout and
laser warmup. The physical default is five seconds; the analytic simulator uses
half a second. Existing saved settings remain compatible.

Exposure holds a source session across an entire batch, withdraws permission
before moving/rearming for another sample, and turns the source off after batch
completion or cancellation. A standalone exposure owns a single-run source
session. High-level laser test controls use that same source API; the isolated
manual device controls continue to use their own activity and ordinary commands.

### Manual source operation

The central GUI's **Source** tab provides a manual source session without an
exposure or sample-motion sequence. **Source ON - warm / block** acquires the
source activity and waits for target motion, chopper settling, and laser warmup.
**Transmit EUV** explicitly permits both downstream paths; **Block EUV** withdraws
that permission while leaving the source warm. **Source OFF / cancel** can stop
startup or a running session. Closing the window stops its owned source session
and waits for bounded cleanup before exiting. A viewer window does not stop
another activity just because it closes; explicit Block/OFF remain available to
the operator during another activity's transmission.

Known issue: simulator testing has produced a GUI hang when closing the window,
requiring Ctrl+C. Full GUI shutdown remains unresolved despite passing isolated
source cancellation and cleanup tests. This checkpoint has not yet been
validated as an integrated system on the chamber hardware.

Command progress and errors appear directly below the Source buttons. A failed
Start retains its explanation after ownership is released; it does not become
an unexplained successful OFF message. Start is disabled as soon as its request
is queued and remains disabled while cleanup is pending. Stop remains available
during startup, and a completed cleanup allows an explicit retry. A GUI update
exception is displayed and retried rather than leaving frozen controls; failed
display updates do not renew transmission permission.

Only the schematic has a black background; surrounding controls use the normal
GUI theme. The schematic displays device reports and inferred chopper phase, with no
optical beam-state sensor. Yellow stripes move down the EUV cone; downstream
stripes stop while blocked, and the laser continues to alternate red/yellow during
ablation. Chopper color and a large text indicator distinguish transmitting,
blocked, and unknown states. Target stripes move only for a running profile; its
border is green while running and red while stopped. The sample has linear and
rotary motion; there is no vertical sample stage. Animation shows activity, not
the actual pulse frequency or target velocity.
Direct phase corrections remain in **Laser / phase settings**. A manually opened
phase without an active transmission permission must be corrected there; the
Source tab's Block button withdraws an existing permission rather than creating
a second device-command path.

For a source check, choose a calibration in the Source panel and press **Start
reading**. **Stop capture** ends that panel's capture. The panel has its own DDS
client, temporary subsystem, event providers, and acquisition activity claim;
it does not borrow publishers from Capture Diagnostics. A second capture owner
is rejected, and closing a passive panel does not stop another client's capture.
Closing an owning panel drains both its capture and source activities.

The photodiode box and reading card show mJ/cm2/min, calculated as 60 times the
acquisition service's calibrated mJ/cm2/s rate. This is a dose rate, not total
optical power. Only fresh telemetry matching the panel's owned session and
acquisition source supplies the reading. Changing the source requires selecting
its calibration again. **View waveforms** opens Capture Diagnostics as a viewer;
the Source panel retains capture ownership. Diagnostic waveform previews are
temporary, not persisted measurement runs. Laser Sync links to this
Source tab; its standalone managed-source controls use the same asynchronous
source client. GUI responsiveness renews transmission permission, and a stalled
or disconnected client cannot silently rearm it.

Vacuum pressure, flow, target, and controller mode are readbacks only in this tab.
They expire with the vacuum worker's advancing heartbeat, and invalid readings
are shown as unavailable. Vacuum shutdown requests are handled by the source
controller and acknowledged back to vacuum; pressure startup gating remains
deferred. Use the Vacuum tab for pressure controls and explicit fault clearing.
After a fault ends a manual source run, use **Source OFF / cancel** to release
that panel's previous session before requesting another **Source ON**.

## Time-resolved Langmuir measurements

The **Langmuir** tab starts an ordinary ECS experiment of type `langmuir`.
For a full sweep, its controller claims its procedure, the source session, and (for hardware)
the acquisition controller. It prepares the instruments with bias OFF, warms
the source, permits EUV transmission, then steps the bias and records every
triggered waveform. Photodiode pulse health is not required for this capture.
Existing source interlocks and vacuum shutdown requests remain active.

Defaults are −150 through +60 V inclusive in 1 V steps, 500 shots per bias,
and 2 s settling after each bias change. The source transmits throughout the
sweep: this measures EUV-induced plasma below the Zr filter. Completion,
cancellation, or failure commands bias zero/output OFF and source OFF. Failed
cleanup remains visible and blocks a new run until **Recover cleanup** succeeds.
This does not resume or repeat an interrupted bias point.

Use **Single point test** to acquire at the entered **Test bias (V)** for the
selected number of acquisitions. This is an instrument check: it claims the LP
and acquisition controls, configures the Keithley, waits for settling, and
captures at that voltage. It neither claims nor starts, monitors, blocks, or
stops the EUV source, including on cancellation, failure, and recovery. It works
with the source controller offline and leaves a separately operated source
unchanged. The configured acquisition trigger still needs an input signal;
the test does not produce laser triggers by starting the source.

The test turns bias output OFF when it ends, saves its waveforms in a distinct
`langmuir` experiment record, and updates the completed-point preview. The sweep
start/stop/step and waveforms-per-bias fields remain unchanged.
**Apply settings / start sweep** returns to the configured full sweep and its
normal source startup/shutdown sequence.

**Saved waveforms** selects **Individual waveforms** (the default, including old
presets) or **Scope average**. In either mode, the acquisition count specifies
triggered acquisitions per bias point; the test count applies to single-point
tests. Individual mode saves every trace. Scope average is available for MXO and
simulation and saves one averaged trace per selected channel, after the requested
number of acquisitions. MXO starts a fresh average for each point, with fast
segmentation disabled, and verifies the scope's actual averaging count before
declaring completion. The live display labels the confirmed contribution count.
Siglent and Red Pitaya continue to support individual traces only.

The **Live waveforms** tab reuses the virtual phosphor display. It replaces
the display only after a complete bias point has been saved and acknowledged;
the previous completed point remains visible without fading while the next
point runs. A cancelled or incomplete point does not replace it. A single-point
test updates it when that point finishes. Select a raw channel, derived probe
current, or derived probe voltage; conversion uses the configuration saved with
that point. Auto/manual vertical limits, pause, and clear affect only the view.
The display identifies the channel used for derived current/voltage and reports
its minimum, maximum, and peak-to-peak values. Constant displayed samples produce
a channel/range warning. Check the selected channels against the actual wiring;
the GUI does not infer or change wiring from a probe's attenuation readback.
Beside the trace controls, **Live EUV intensity** shows the current photodiode
dose rate in mJ/cm²/min, with mJ/cm²/s and the rolling window underneath. This
reading updates independently of the held waveform and is not a bias-point
average. It shows N/A for missing calibration, stale readings, stopped capture,
or an acquisition belonging to another run.

The **EUV intensity and pressure** section controls simultaneous photodiode
recording. **Full sweeps only** is the default; **Sweeps and single-point tests**
also enables it for instrument tests, and **Off** disables it. The photodiode
source is the existing EUV Acquisition Controller's configured source (normally
the Red Pitaya). It must be a different instrument from the LP waveform source.
One LP activity owns both acquisitions, so a separate manual acquisition session
is not needed. The scope transfer runs independently of the photodiode worker,
allowing Pitaya pulse collection to continue during MXO downloads.

Click **Refresh** beside **Intensity calibration** to select an existing library
profile for the displayed photodiode source. A selection is bound to that source;
changing sources requires selecting the matching calibration again. With
**Raw pulse integrals (dose N/A)**, photodiode waveforms and uncalibrated pulse
integrals are still saved. EUV recording is prepared before source startup and
stopped/drained when the sweep ends or is cancelled. Single-point tests continue
to leave source operation alone, including when EUV recording is enabled.

Vacuum observations are recorded for every run without claiming or commanding
the vacuum controller. They include pressure, MFC flow/setpoint and gas identity,
gauge health, and controller state. Missing or stale readings are marked as such;
they do not become zero pressure or interrupt a run merely because telemetry is
unavailable. A storage failure is reported and stops acquisition.

The display receives a bounded preview on the Langmuir controller's own DDS
channel. Its label identifies the run, bias, trace count, sample stride, and
time since receipt. The preview contains up to eight traces from the final
capture batch and may thin samples to fit the DDS message limit. This affects
only the display: every acquired waveform and sample remains in the HDF5 files.
The saved-data reader below provides the complete data for analysis.

The Keithley current-limit field is blank by default. Blank means **read and
preserve the instrument's existing voltage-source current limit**. The actual
readback is saved with the data. An entered value explicitly changes it, in
amperes. The driver preserves terminal selection and output-off mode, verifies
native 2450 SCPI mode, and does not reconnect and replay a voltage after an
uncertain command. Confirm the Keithley is using its native SCPI command set.
Preparation verifies source/measurement functions, current units, and measured
source readback while output is OFF, before a sweep warms the EUV source. The
native `"CURR:DC"` measurement-function reply is accepted. A configuration
mismatch reports the query, expected value, and actual instrument reply.

Current and optional probe-voltage channels are independently selectable.
Defaults use current CH2, voltage CH1, and a positive CH4 trigger. Set voltage
channel to 0 to omit it. Probe ratios default to 50:1 and 10:1; resistance
defaults to 1000 ohm. These ratios describe the wiring. The separate waveform
scale factors describe conversion of exported volts: leave scale at 1 when
the scope already applies probe attenuation, or use the external attenuation
factor for digitizers reporting connector volts. Never multiply an already
compensated scope waveform by its probe ratio a second time.

Raw instrument voltages are saved unchanged. The optional analysis helper
uses `I = current_sign * current_waveform_scale * Vdiff / sense_resistance_ohm`.
The default sign is −1 for the SOP wiring (red differential lead on the SMU
side, black on the probe side), giving positive collected ion current for a
negative resistor drop. Verify the actual leads; changing the sign affects
derived current, not raw waveforms. Acquisition timebase, pretrigger, trigger
level/slope, and timeout are editable. Configure vertical scales, coupling,
and probe recognition on the instrument before running; their readbacks are
included in scope waveform metadata.

### Acquisition services

Update both `ipi-ecs` and `ipi-euv-acquisition` along with chamber-ctl. Generic
finite-waveform transport, instrument adapters, and artifact storage live in
the acquisition package (`C:\euvl\pitaya` in this checkout). The Langmuir
controller does not use the acquisition GUI's publishers. Its protected DDS
bridge uses the acquisition controller's existing TCP client when the selected
endpoint matches; otherwise it connects to the explicitly selected service.

For these local checkouts, install the three updated packages together in the
Python environment used by the process computer:

```powershell
python -m pip install -e C:\euvl\ecs -e 'C:\euvl\pitaya[storage,visa]' -e C:\euvl\chamber-ctl
```

This change requires ipi-ecs 0.1.9 and ipi-euv-acquisition 0.1.11; the chamber
package is 0.1.5. VISA also needs a working backend for the actual instrument
connection, such as the installed NI-VISA runtime.

For an MXO or dedicated Siglent connected to the process computer, select
**local** under **Acquisition location** in the Langmuir tab. The acquisition
subsystem starts its own child worker when discovery or a run first needs it.
There is no separate service command to run. The child owns VISA connections;
the subsystem supervises it and reports startup, failure, and shutdown in its
status and shared logs. Local host/port fields are disabled because the worker
uses automatically allocated loopback ports on the acquisition subsystem's
computer, which can differ from the GUI's computer.

The worker persists across sweeps and stops with the acquisition subsystem.
Its spool is under `EUVL_PATH/acquisition-spool/<backend>/<identity hash>`,
beside the data library, so simulation's separate data root also separates its
spool. A blank local source ID uses `<backend>-local`; a supplied ID is stable
across worker restarts. Worker failure never resumes a capture automatically.
Explicit cleanup/recovery can restart a failed or unresponsive worker against
the same spool and instrument selection. Unacknowledged artifacts remain
available for import and prevent switching sources or instruments. Shutdown
first requests cleanup, then terminates an unresponsive worker after a bounded
wait; the child also exits if its owning subsystem dies.

For Red Pitaya, or an already running service on another computer, select
**remote** and enter its host/ports. Older saved settings without an acquisition
location continue to use their remote endpoint. The standalone scope command
remains available for such deployments:

```powershell
python -m euv_acquisition.waveform_service --backend mxo --source-id mxo4-langmuir --spool C:\euvl\langmuir-spool --control-port 11762 --artifact-port 11763
```

Select the source kind and optionally require the same source ID.
Click **Discover** beside the Keithley and scope fields,
then select the intended instruments from their dropdowns. Keithley discovery
runs on the Langmuir controller's computer; scope discovery runs on the selected
local worker or remote acquisition server. Discovery enumerates VISA resources without querying or
changing instrument settings. It runs asynchronously, reports its host and
errors, and is unavailable during acquisition or instrument cleanup. Manual
entry remains available for resources the installed VISA backend cannot discover.

Selecting a scope in the form takes effect when the run acquires acquisition
ownership. A blank scope field preserves the service's existing selection;
`--visa-resource` remains an optional way to configure it at startup. Standalone
scope services remember selection in their spool directory. A fixed Siglent
pulse service continues to use its startup instrument for both capture modes.
Retained captures must be recovered before selecting another scope.

The scope and Keithley must be accessible to their respective processes through VISA. The optional standalone
service defaults to 11762/11763, separate from the existing dose service.
Restart the acquisition subsystem after updating it so the new protected
waveform command is registered. Existing Windows DDS/logger services are reused.

Siglent is selectable locally or through an existing finite-waveform capable
service; Red Pitaya uses its remote service. Individual mode on MXO and Siglent uses segmented/sequence acquisitions and transfers each
individual channel waveform. Red Pitaya reads both selected ADC channels from
each trigger; it supports channels 1/2 and an external or ADC trigger, with
hardware-supported decimation and buffer sizes. For example, 125 MS/s and a
100 us window fit its 16384-sample buffer. The MXO default 100 MS/s is not a
Red Pitaya rate. Invalid requested capabilities fail instead of resampling or
silently dropping channels. The software adapters do not replace the external
probes/amplifiers needed for that hardware.

Use one acquisition owner per instrument. For a Siglent already served by the
existing pulse daemon, select **remote**, use that daemon's finite interface and stop/release the
observer client before handing its control connection to Langmuir. The daemon
rejects simultaneous continuous and finite capture and retains unacknowledged
waveforms. Running two independent daemons against the same VISA instrument
bypasses that transport ownership boundary.

### Data and simulation

Each run is an ordinary library record under `EUVL_PATH/datasets`, tagged
`experiment=langmuir`. It contains `run.json`, the ECS lifecycle timeline,
`langmuir_captures.jsonl`, `langmuir_result.json`, and uncompressed HDF5 resources
of type `langmuir_waveforms`. Individual captures over 500 shots are transferred
in batches while the bias remains fixed. Scope-average mode transfers one record
per selected channel at each bias. Neither mode applies waveform decimation or
lossy compression. Each file contains the full time axis, per-record
timestamps (with the adapter's timestamp basis documented in metadata), every
selected channel, bias index/value/readback, current limit, probe configuration,
and acquisition source/configuration. Partial completed shots are retained on
timeout or cancellation. A partial average is saved with its actual contribution
count and does not complete the point. The remote spool is acknowledged only after durable
local waveform and index writes.

These files use the acquisition package's multichannel finite-waveform schema,
not the older photodiode snapshot schema. Each `/channels/<channel>` dataset
is a `[records, samples]` voltage array. `/time_seconds` is the common sample time
axis and `/captured_at_unix_ns` contains the record timestamps. File attributes
hold source identity, acquisition configuration, and Langmuir metadata. Use
`iter_langmuir_waveforms` below or `euv_acquisition.waveform_store.read_waveforms`
for a single file.

Waveform metadata and `langmuir_captures.jsonl` record `waveform_mode`,
`averaging_count_requested`, and `averaging_counts_confirmed` (one actual count
per stored record). Individual records contribute one acquisition each. An
averaged record contains only the scope's average; its constituent traces are
not retained. Counts in progress, capture manifests, indices, and results count
stored records, not contributions to an average. Older files without these
fields are individual waveforms. Recovery validates averaging metadata against
the original run settings before acknowledging the retained artifact.

When EUV recording is enabled, the same LP library record also contains the
exposure-style raw photodiode HDF5 snapshots, `euv_intensity_session.json`
(source/session identity and the complete selected calibration),
`euv_intensity_pulses.jsonl` (pulse analysis and calibrated dose/dose rate when
selected), and `euv_intensity_result.json`. `langmuir_pressure.jsonl` records the
vacuum observation stream. Each LP capture's `acquisition_context` includes
before/after pressure observations and EUV session/progress, plus UTC timestamps
bounding the host capture request. These bounds include configuration and data
transfer; they are not exact first/last laser-trigger timestamps. Instrument
timestamps and host receipt times are retained, but the MXO and Pitaya clocks
are not hardware synchronized and this does not claim pulse-by-pulse alignment.

Photodiode snapshots are acknowledged only after durable library persistence.
After a controller restart, use the Acquisition GUI's explicit **Recover orphaned
capture** action to import a retained LP photodiode session into its original run.
The durable run/session association is checked before release; ordinary manual
diagnostics cannot discard a retained LP experiment capture. Finite LP waveform
recovery remains the separate import procedure below.

Existing generic experiment export includes these resources. A Python reader:

```python
from uuid import UUID
from ipi_ecs.subsystems.experiment_controller import ExperimentReader
from chamber_ctl.data.langmuir import iter_langmuir_waveforms
from chamber_ctl.langmuir import probe_current_a

reader = ExperimentReader(r'C:\path\to\datasets', 'langmuir', read_only=True)
record = reader.get_run(UUID('your-run-uuid'))
for batch in iter_langmuir_waveforms(record.get_record()):
    times = batch.time_seconds
    current = probe_current_a(batch, batch.metadata['probe_configuration'])
    bias = batch.metadata['bias_v']
reader.close()
```

The existing simulation workflow registers Langmuir with simulated bias and
waveform providers and keeps the separate simulation library. It never falls
back from a failed hardware connection into simulation. Short sweeps are useful
for local tests; the default full sweep deliberately retains 105500 shots.
Presets saved from the Langmuir tab also use the selected library.

### Browsing and analyzing saved Langmuir runs

In **Experiments**, select **Langmuir** in the experiment-type selector. The
shared browser keeps the name/date/operator filters, metadata editor, tags, and
experiment export. Langmuir adds acquisition-source/mode/bias filters, capture
and probe details, and **Langmuir I–V / waveforms (Selected)**. Select multiple
runs with Ctrl/Shift to compare their curves. Aborted runs remain available:
successfully saved points can be analyzed even if a later point was cancelled.
The viewer distinguishes the LP acquisition result from the generic experiment
lifecycle, which records normal completion as `STOPPED`.

The same browser can run offline without launching chamber services:

```powershell
chamber-ctl browse --type langmuir
chamber-ctl browse --type langmuir --data-path 'C:\path\to\datasets'
```

Without `--data-path`, it uses `EUVL_PATH/datasets`. The directory must already
contain an experiment library. The type selector also provides the existing
exposure analysis tools.

The analysis window contains a selected-bias waveform and overlaid I–V curves.
Change **Center** (microseconds relative to the saved trigger) and **Total
width** (nanoseconds), or click the waveform to move the center. Curves update
automatically after a brief debounce. Select a run and bias to inspect its
waveform, or click an I–V point. Loading happens in a worker; subsequent edits
use cached full-resolution means rather than rereading every waveform.
Box or another cloud provider may download cloud-only waveform files during the
first load. A progress indicator stays active during this read; locally available
files and later time-window changes do not require that download again.

At each commanded bias, the reduction takes the arithmetic mean of saved time
samples inside the inclusive centered window, then combines acquisitions with
their recorded weights. Individual waveforms have weight one; a scope average
has its confirmed contributor count. Current is `voltage * sign * waveform_scale
/ sense_resistance_ohm` using the capture's saved current channel and conversion.
Scope-applied probe attenuation is not applied again. Optional channel, sign,
resistance, and scale overrides affect the derived analysis and are recorded
with it. The horizontal axis is commanded bias voltage.

The initial window is centered at 2.1 µs with a total width of 10 ns. A 10 ns
window in a capture sampled every 10 ns usually contains only one time sample;
this is reported explicitly even if that waveform is already an average of
200 acquisitions. The viewer reports actual sample counts, spacing, saved
records, contributing acquisitions, and partial points. It does not interpolate
or silently substitute a nearby sample. Windows outside the saved range, or
between samples with no sample inside, produce gaps and explanatory warnings.
No uncertainty bars are inferred from scope averages.

Run labels include the median of fresh recorded pressure observations at capture
boundaries. This is context rather than a nominal pressure setting or a claim of
pulse-matched pressure. Original per-capture pressure/EUV observations remain in
the raw acquisition metadata.

The **Pressure / EUV** tab plots the selected runs' saved pressure and calibrated
EUV intensity histories on two shared-time axes, in mTorr and mJ/cm²/min. Each
run uses elapsed host time, allowing runs acquired at different times to be
overlaid. Pressure uses the recorded vacuum observations; intensity uses the
saved calibrated rolling dose rate, converted from per second to per minute.
It is not recalibrated or normalized to match another run.

The selected run and bias also highlight the saved host-side capture interval
on both plots. These boundaries include configuration and waveform transfer;
they are not exact laser-trigger times. Pressure recording and EUV host-receipt
times provide context without assuming synchronized MXO/Pitaya instrument
clocks. Invalid or unavailable observations appear as gaps, and missing or
uncalibrated telemetry is explained in the tab. The I–V analysis remains
available when a run has no auxiliary telemetry. Changing the I–V time window
does not reload or replot these histories; selecting another bias updates its
highlight while preserving the time-axis zoom.

**Save I–V analysis revisions** appends a separate `langmuir_iv_analysis` JSON
resource to each selected run. It records the algorithm version, time window,
conversion overrides, point values/counts/warnings, original completion status,
and raw-input identities and SHA-256 hashes. Raw hashes are checked again before
the revision is written. **Export I–V CSV** includes the selected
curves and their reduction provenance. **Export conditions CSV** saves the
pressure/intensity observations with their units and time basis; **Export active
plot PNG** saves the active plot tab. Merely browsing or adjusting the window does not
write analysis results or change waveforms.

The reusable numerical API is separate from the GUI:

```python
from chamber_ctl.data.langmuir_analysis import (
    LangmuirAnalysisConfig, load_langmuir_run, analyze_langmuir_run,
    waveform_for_bias, export_langmuir_csv,
)

data = load_langmuir_run(r'C:\path\to\datasets', 'your-run-uuid')
config = LangmuirAnalysisConfig(center_seconds=2.1e-6, width_seconds=10e-9)
result = analyze_langmuir_run(data, config)
traces = waveform_for_bias(data, bias_index=0, config=config)
export_langmuir_csv('langmuir_iv.csv', result)
```

### Hardware validation and capture recovery

Hardware adapters have fake-instrument protocol tests and the complete workflow
has simulator tests. Actual MXO/Keithley operation still needs a chamber test.
An abrupt controller/process power loss cannot establish that the SMU received
OFF; software cleanup confirmation only applies while its instrument connection
is functioning. Retained remote artifacts survive client loss and require
explicit recovery rather than automatic disposal.

Each hardware capture also gets a durable entry in
`langmuir_capture_intents.jsonl` **before** acquisition is requested. After a
process interruption, identify the run UUID and capture UUID from that file and
use the explicit import command below. It adopts that exact retained capture,
checks its recorded bias association, saves its waveforms into the original run,
then acknowledges the remote artifact. It never starts another acquisition or
changes the original failed run into a successful one:

```powershell
python -m chamber_ctl.cli.langmuir_recovery --run-id <run-uuid> --capture-id <capture-uuid>
```

The acquisition controller and the original waveform service/spool must be
available. Stop active acquisition first. Without a matching persisted intent,
the import refuses to guess which bias produced the retained waveforms.
