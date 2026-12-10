"""Check a client installation without contacting chamber services or devices."""
from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
from pathlib import Path
import sys
import tempfile
import uuid


def check_installation(*, data_path=None, notebook=False, gui=True) -> dict:
    """Exercise the installed data formats and optional frontends in isolation."""
    import numpy as np
    from euv_acquisition.waveforms import WaveformBatch, WaveformCaptureConfig
    from euv_acquisition.waveform_store import read_waveforms, write_waveforms
    from ipi_ecs.db.db_library import Library
    from ipi_ecs.subsystems.experiment_controller import ExperimentReader
    from chamber_ctl.config import load_user_config, resolve_library_path
    from chamber_ctl.data.langmuir import iter_langmuir_waveforms
    from chamber_ctl.langmuir import probe_current_a

    versions = {name: importlib.metadata.version(name) for name in (
        "ipi-chamber-ctl", "ipi-ecs", "ipi-euv-acquisition", "numpy", "h5py",
        "matplotlib", "plotly",
    )}
    result = dict(python=sys.version.split()[0], executable=sys.executable, versions=versions)
    config = WaveformCaptureConfig((1,), 1e6, 4e-6, 0.0, 1, 0.1)
    settings = dict(current_channel=1, current_sign=1, current_waveform_scale=1., sense_resistance_ohm=1000.)
    batch = WaveformBatch({1: np.array([[0., 1., 2., 3.]])}, config.time_seconds,
                          np.array([1], dtype=np.int64), {"probe_configuration": settings})
    with tempfile.TemporaryDirectory(prefix="chamber-install-check-") as temporary:
        # Only this throwaway library is written; the selected Box library is queried read-only.
        library = Library(temporary)
        try:
            entry = library.create_entry("Installation check", "Temporary synthetic waveform")
            entry.set_tag("experiment", "langmuir")
            run_id = uuid.uuid4()
            entry.set_tag("run", run_id.hex)
            waveform = Path(temporary) / entry.get_foldername() / "check.h5"
            write_waveforms(waveform, batch, capture_id=uuid.uuid4(), source_kind="simulated",
                            source_id="installation-check", config=config)
            entry.register_existing_resource(waveform.name, "langmuir_waveforms")
            restored = read_waveforms(waveform)
            np.testing.assert_array_equal(restored.channels[1], batch.channels[1])
            loaded, = iter_langmuir_waveforms(entry)
            np.testing.assert_allclose(probe_current_a(loaded, settings), batch.channels[1] / 1000.)
        finally:
            library.close()
        reader = ExperimentReader(temporary, "langmuir", read_only=True)
        try:
            reader.get_run(run_id)
        finally:
            reader.close()
    result["library_and_waveforms"] = "passed"

    if data_path is not None or load_user_config().get("library_path"):
        path = resolve_library_path(data_path)
        reader = ExperimentReader(str(path), "langmuir", read_only=True)
        try:
            result["library_path"] = str(path)
            result["langmuir_runs"] = reader.count({})
        finally:
            reader.close()

    for module in ("chamber_ctl.data.langmuir_analysis", "chamber_ctl.data.langmuir_conditions"):
        importlib.import_module(module)
    if gui:
        for module in ("central", "experiments_gui", "langmuir_analysis", "acquisition", "source_control",
                       "vacuum", "target_motion", "sample_motion_gui", "dosage", "run_status"):
            importlib.import_module("chamber_ctl.gui." + module)
        import tkinter as tk
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from matplotlib.figure import Figure
        root = tk.Tk()
        try:
            root.withdraw()
            figure = Figure(figsize=(1, 1))
            canvas = FigureCanvasTkAgg(figure, master=root)
            canvas.draw()
            result["tk"] = root.tk.call("info", "patchlevel")
        finally:
            root.destroy()
        result["gui"] = "passed"
    if notebook:
        importlib.import_module("jupyterlab")
        importlib.import_module("ipykernel")
        result["jupyterlab"] = importlib.metadata.version("jupyterlab")
        result["ipykernel"] = importlib.metadata.version("ipykernel")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-path", help="Optional existing experiment library to open read-only.")
    parser.add_argument("--notebook", action="store_true", help="Also verify JupyterLab and ipykernel.")
    parser.add_argument("--no-gui", action="store_true", help="Check numerical APIs without requiring a display.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable results.")
    args = parser.parse_args(argv)
    try:
        result = check_installation(data_path=args.data_path, notebook=args.notebook, gui=not args.no_gui)
    except Exception as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"Installation check failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"ok": True, **result}, indent=2))
    else:
        print("Client installation checks passed.")
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
