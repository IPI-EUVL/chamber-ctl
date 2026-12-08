"""Experiment-specific browsing shares the existing metadata and export UI."""
import threading
import tkinter as tk
import uuid
from queue import Queue
from types import SimpleNamespace

import pytest

from chamber_ctl.gui import experiments_gui as browser


class Record:
    def __init__(self, **tags):
        self.tags = dict(run=uuid.uuid4().hex, status="completed", **tags)
    def get_name(self): return "850 mTorr"
    def get_description(self): return "LP comparison"
    def get_tags(self): return self.tags
    def get_record(self): return SimpleNamespace(get_timestamp=lambda: 1700000000)
    def get_state(self): pytest.fail("List rows must not read deferred settings or waveform data")
    def get_metadata(self): pytest.fail("List rows must not read metadata files")
    def get_end_metadata(self): pytest.fail("List rows must not read end metadata files")


class Reader:
    instances = []
    def __init__(self, path, exp_name):
        self.path, self.exp_name, self.closed = path, exp_name, False
        self.queries = []
        self.instances.append(self)
    def query_async(self, query):
        result = Queue()
        self.queries.append((query, result))
        return result
    def list_all_async(self): return self.query_async({})
    def read_deferred_details_async(self, record): return Queue()
    def close(self): self.closed = True


@pytest.fixture(scope="module")
def tk_host():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def gui(tk_host, monkeypatch):
    Reader.instances = []
    monkeypatch.setattr(browser, "ExperimentReaderThread", Reader)
    monkeypatch.setattr(browser, "DevelopmentMetrics", lambda _path: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(browser.ExperimentsGUI, "_ExperimentsGUI__show_loading_dialog", lambda *_a, **_k: None)
    notices = []
    monkeypatch.setattr(browser.messagebox, "showinfo", lambda *args: notices.append(args))
    monkeypatch.setattr(browser.messagebox, "showerror", lambda *args: notices.append(args))
    root = tk.Toplevel(tk_host)
    root.withdraw()
    app = browser.ExperimentsGUI(root, "datasets", "exposure", own_window=False)
    yield app, root, notices
    app.on_close()
    root.destroy()


def tick(app):
    token = app._ExperimentsGUI__after_id
    if token is not None:
        app.root.after_cancel(token)
    app._ExperimentsGUI__updater()


def switch(app, label):
    app._ExperimentsGUI__type_var.set(label)
    app._ExperimentsGUI__change_type()


def test_type_switch_replaces_type_specific_ui_and_keeps_common_actions(gui):
    app, _root, _notices = gui
    old = Reader.instances[-1]
    switch(app, "Langmuir")
    assert old.closed and Reader.instances[-1].exp_name == "langmuir"
    actions = [widget["text"] for widget in app._ExperimentsGUI__actions_frame.winfo_children()]
    assert actions == ["Export Experiments To...", "Langmuir I–V / waveforms (Selected)"]
    detail = app._ExperimentsGUI__detail_frame
    assert not detail._DetailFrame__metrics_lf.winfo_manager()
    assert detail._DetailFrame__specific_lf.winfo_manager() == "pack"
    switch(app, "Exposure")
    actions = [widget["text"] for widget in app._ExperimentsGUI__actions_frame.winfo_children()]
    assert "Recalculate Selected Dose" in actions
    assert detail._DetailFrame__metrics_lf.winfo_manager() == "pack"
    assert not detail._DetailFrame__specific_lf.winfo_manager()


def test_switch_discards_old_query_and_detail_results(gui):
    app, _root, _notices = gui
    old_query = app._ExperimentsGUI__pending_query
    old_detail = app._ExperimentsGUI__detail_queue = Queue()
    app._ExperimentsGUI__detail_record = Record()
    switch(app, "Langmuir")
    old_query.put(("ok", [Record()]))
    old_detail.put(("err", RuntimeError("old detail")))
    app._ExperimentsGUI__pending_query.put(("ok", []))
    tick(app)
    assert app._ExperimentsGUI__results_frame.get_records() == []
    assert app._ExperimentsGUI__detail_record is None


@pytest.mark.parametrize("pending", ["worker", "result"])
def test_switch_waits_for_running_export_and_unconsumed_results(gui, pending):
    app, _root, notices = gui
    old = Reader.instances[-1]
    if pending == "worker":
        app._ExperimentsGUI__export_worker = SimpleNamespace(is_alive=lambda: True)
    else:
        app._ExperimentsGUI__export_queue.put(("progress", 1, 1, uuid.uuid4()))
    switch(app, "Langmuir")
    assert app._ExperimentsGUI__exp_name == "exposure" and not old.closed
    assert app._ExperimentsGUI__type_var.get() == "Exposure" and notices


def test_langmuir_rows_use_database_tags_without_deferred_reads(tk_host):
    frame = browser.ResultsFrame(tk_host, lambda _record: None, exp_name="langmuir")
    try:
        record = Record(source_kind="mxo", acquisition_mode="sweep", bias_start_v=-150,
                        bias_stop_v=60, waveform_mode="average", captures_per_bias=200, current_channel=1)
        frame.populate([record])
        tree = frame._ResultsFrame__tree
        row = tree.get_children()[0]
        assert tree.set(row, "bias_range") == "-150 to 60"
        assert tree.set(row, "acquisitions") == "200"
        assert tree.set(row, "current_channel") == "1"
        assert "dose" not in tree["displaycolumns"]
        assert frame.get_records() == [record]
    finally:
        frame.destroy()


def test_lp_filter_queries_use_common_and_type_specific_tags(tk_host):
    queries = []
    frame = browser.QueryFrame(tk_host, queries.append, lambda: None, exp_name="langmuir")
    try:
        frame._QueryFrame__name_var.set("850")
        frame._QueryFrame__operator_var.set("Alp")
        values = {"source_kind": "mxo", "waveform_mode": "average", "bias_start_v": "-150"}
        for _label, key, _kind, variable in frame._QueryFrame__filters:
            variable.set(values.get(key, ""))
        frame._QueryFrame__do_search()
        assert queries == [dict(name="850", tags=dict(operator="Alp", source_kind="mxo",
                               waveform_mode="average", bias_start_v={"min": -150.}))]
    finally:
        frame.destroy()


def test_langmuir_selection_does_not_read_development_metrics(gui, monkeypatch):
    app, _root, _notices = gui
    switch(app, "Langmuir")
    monkeypatch.setattr(app, "_ExperimentsGUI__on_read_metrics", lambda *_a, **_k: pytest.fail("Exposure metrics requested"))
    app._ExperimentsGUI__on_selection_changed(Record())
    assert app._ExperimentsGUI__detail_queue is not None


def test_selected_lp_runs_open_one_comparison_viewer(gui, monkeypatch):
    import sys
    app, root, _notices = gui
    switch(app, "Langmuir")
    records, opened = [Record(), Record()], []
    monkeypatch.setitem(sys.modules, "chamber_ctl.gui.langmuir_analysis",
                        SimpleNamespace(show_langmuir_analysis=lambda *args: opened.append(args)))
    monkeypatch.setattr(app._ExperimentsGUI__results_frame, "get_selected_records", lambda: records)
    app._ExperimentsGUI__on_langmuir_analysis()
    assert opened == [(root, "datasets", [uuid.UUID(record.tags["run"]) for record in records])]


def test_close_cancels_ui_polling_and_closes_reader(gui):
    app, _root, _notices = gui
    app.on_close()
    assert app._ExperimentsGUI__after_id is None
    assert app._ExperimentsGUI__closed and Reader.instances[-1].closed


def test_reader_closes_database_on_its_own_thread(monkeypatch):
    events, done = [], threading.Event()
    class Database:
        def __init__(self, *_args): events.append(("open", threading.get_ident()))
        def list_runs(self, **_kwargs): return ["record"]
        def close(self):
            events.append(("close", threading.get_ident()))
            done.set()
    monkeypatch.setattr(browser, "ExperimentReader", Database)
    reader = browser.ExperimentReaderThread("datasets", "langmuir")
    assert reader.list_all_async().get(timeout=2) == ("ok", ["record"])
    reader.close()
    assert done.wait(2)
    assert events[0][1] == events[1][1] != threading.get_ident()


def test_reader_initialization_failure_is_returned_to_query(monkeypatch):
    def unavailable(*_args): raise OSError("Library unavailable")
    monkeypatch.setattr(browser, "ExperimentReader", unavailable)
    reader = browser.ExperimentReaderThread("missing", "langmuir")
    try:
        status, error = reader.list_all_async().get(timeout=2)
        assert status == "err" and str(error) == "Library unavailable"
    finally:
        reader.close()


def test_exposure_filters_keep_numeric_ranges_and_sample_tags(tk_host):
    queries = []
    frame = browser.QueryFrame(tk_host, queries.append, lambda: None)
    try:
        values = {("dose", "min"): "2.5", ("state_time", "min"): "10",
                  ("state_time", "max"): "30", ("sample", "text"): "sample-3"}
        for _label, key, kind, variable in frame._QueryFrame__filters:
            variable.set(values.get((key, kind), ""))
        frame._QueryFrame__do_search()
        assert queries == [{"tags": {"dose": {"min": 2.5}, "state_time": {"min": 10., "max": 30.},
                                    "sample": "sample-3"}}]
    finally:
        frame.destroy()


def test_langmuir_detail_summary_reads_saved_result_and_probe_settings():
    from io import StringIO
    entry = SimpleNamespace(
        list_resources=lambda: [("point-0.h5", "langmuir_waveforms"), ("langmuir_result.json", "langmuir_result")],
        resource=lambda *args: StringIO('{"status":"aborted","captured":1,"reason":"Operator stopped"}'))
    settings = dict(acquisition_mode="single_point", test_bias_v=-20, test_captures=50,
                    source_kind="mxo", source_id="mxo-local", current_channel=2,
                    sense_resistance_ohm=1000, current_sign=-1, current_waveform_scale=1.)
    details = browser._langmuir_details(settings, entry)
    assert details["Requested bias"] == "-20 V"
    assert details["Requested acquisitions / point"] == 50
    assert details["Current channel"] == 2
    assert details["Sense resistance (ohm)"] == 1000
    assert details["Saved waveform batches"] == 1
    assert details["Capture result"] == "aborted"
    assert details["Result reason"] == "Operator stopped"


@pytest.mark.parametrize("label", ["Exposure", "Langmuir"])
def test_initial_layout_shows_both_panes_and_keeps_user_sash(gui, label):
    app, root, _notices = gui
    switch(app, label)
    app._ExperimentsGUI__pending_query.put(("ok", []))
    root.geometry("1200x700")
    root.deiconify()
    root.update()
    pane = app._ExperimentsGUI__paned
    detail = app._ExperimentsGUI__detail_frame
    assert 0.55 < pane.sashpos(0) / pane.winfo_width() < 0.65
    assert app._ExperimentsGUI__left.winfo_width() >= 600
    assert detail.winfo_width() >= 400
    assert detail.winfo_rootx() >= root.winfo_rootx()
    assert detail.winfo_rootx() + detail.winfo_width() <= root.winfo_rootx() + root.winfo_width()
    pane.sashpos(0, 650)
    root.update()
    switch(app, "Langmuir" if label == "Exposure" else "Exposure")
    root.update()
    assert pane.sashpos(0) == 650


def test_detail_values_wrap_within_pane_after_resize(gui):
    app, root, _notices = gui
    switch(app, "Langmuir")
    app._ExperimentsGUI__pending_query.put(("ok", []))
    root.geometry("1200x700")
    root.deiconify()
    root.update()
    detail = app._ExperimentsGUI__detail_frame
    frame = detail._DetailFrame__specific_lf
    reason = "The acquisition stopped before completing the requested bias sweep. " * 4
    browser.DetailFrame._DetailFrame__populate_kv_frame(frame, {
        "Result reason": reason,
        "Pressure / EUV context": "Per-capture pressure and EUV metadata are retained with the raw data. " * 2})
    root.update()
    labels = frame.winfo_children()
    value = labels[1]
    initial_height = value.winfo_reqheight()
    assert initial_height > 40
    for position in (780, 600):
        app._ExperimentsGUI__paned.sashpos(0, position)
        root.update()
        assert app._ExperimentsGUI__paned.sashpos(0) == position
        assert value["text"] == reason
        for label in labels:
            assert label.winfo_rootx() >= frame.winfo_rootx()
            assert label.winfo_rootx() + label.winfo_width() <= frame.winfo_rootx() + frame.winfo_width()
        if position == 780:
            assert value.winfo_reqheight() >= initial_height
