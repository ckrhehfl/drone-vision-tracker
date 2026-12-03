"""Hardware-free GUI logic checks; imports no Tk, camera or ML runtime."""

import json
import queue
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.camera_gui import (
    MAX_AGE_S,
    CameraGUI,
    CameraSession,
    YoloReacquisition,
    choose_target,
    color_mask,
    create_manual_tracker,
    list_cameras,
    match_features,
    match_region,
    match_template,
    observation_for_preview,
    overlap,
    put_latest,
    restore_detection,
    search_tiles,
    selection_box,
    target_crop,
    template_sizes,
    track_motion,
    tracker_detection,
    verify_appearance,
)
from tools.tracking_metrics import SessionMetrics, performance_text


def test_camera_names_use_avfoundation_order_and_transport_without_capture(monkeypatch):
    import tools.camera_gui as gui

    data = [
        {"id": "001", "name": "USB Webcam", "transport": 0x75736220},
        {"id": "020", "name": "MacBook 카메라", "transport": 0x626C746E},
        {"id": "030", "name": "iPhone 카메라", "transport": 0},
    ]

    def run(args, **kwargs):
        assert args[:4] == ["/usr/bin/osascript", "-l", "JavaScript", "-e"]
        assert "devicesWithMediaType('vide')" in args[4]
        assert "devicesWithMediaType('muxx')" in args[4]
        assert "sortDescriptorWithKeyAscending('uniqueID', true)" in args[4]
        assert "startRunning" not in args[4] and "AVCaptureSession" not in args[4]
        assert kwargs == {"capture_output": True, "text": True, "check": True, "timeout": 3}
        return SimpleNamespace(stdout=json.dumps(data))

    monkeypatch.setattr(gui.sys, "platform", "darwin")
    monkeypatch.setattr(gui.subprocess, "run", run)
    cameras = list_cameras()
    assert [d["index"] for d in cameras] == [0, 1, 2]
    assert [d["id"] for d in cameras] == ["001", "020", "030"]
    assert [d["builtin"] for d in cameras] == [False, True, False]
    assert [d["kind"] for d in cameras] == ["USB 카메라", "Mac 내장 카메라", "외장 카메라"]
    monkeypatch.setattr(gui.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="[]"))
    assert list_cameras() == []


@pytest.mark.parametrize(
    "failure",
    [
        OSError("unavailable"),
        subprocess.TimeoutExpired("metadata", 3),
        subprocess.CalledProcessError(1, "metadata"),
        "invalid json",
        "{}",
        '[{"id": "x", "name": "camera", "transport": true}]',
        '[{"id": 5, "name": "camera", "transport": 0}]',
    ],
)
def test_camera_listing_failure_is_explicit_and_never_guesses_index_zero(monkeypatch, failure):
    import tools.camera_gui as gui

    def run(*args, **kwargs):
        if isinstance(failure, Exception):
            raise failure
        return SimpleNamespace(stdout=failure)

    monkeypatch.setattr(gui.sys, "platform", "darwin")
    monkeypatch.setattr(gui.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="카메라 목록을 읽지 못했습니다"):
        list_cameras()


def test_other_platforms_keep_existing_number_selection_without_probing(monkeypatch):
    import tools.camera_gui as gui

    monkeypatch.setattr(gui.sys, "platform", "linux")
    monkeypatch.setattr(gui.subprocess, "run", lambda *a, **kw: pytest.fail("must not probe"))
    cameras = list_cameras()
    assert [d["index"] for d in cameras] == list(range(10))
    assert [d["id"] for d in cameras] == [str(i) for i in range(10)]
    assert all(not d["builtin"] for d in cameras)


@pytest.mark.parametrize("record_limit", [0, 6000])
def test_camera_capture_flips_rows_once_for_preview_and_tracking(monkeypatch, record_limit):
    monkeypatch.setattr("tools.tracking_metrics.MAX_RECORDS", record_limit)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    session = CameraSession(0, None, 0.65, "cpu", flip_vertical=True)
    original = SimpleNamespace(shape=(2, 2, 3), rows=((1, 2), (3, 4)))
    samples, flips = [], []
    session.collector = SimpleNamespace(
        submit=lambda frame_id, _, frame: samples.append((frame_id, frame)), close=lambda: None
    )

    def read():
        session.stop.set()
        return True, original

    def flip(frame, axis):
        flips.append((frame, axis))
        return SimpleNamespace(shape=frame.shape, rows=frame.rows[::-1])

    capture = SimpleNamespace(
        isOpened=lambda: True, read=read, set=lambda *args: None, release=lambda: None
    )
    monkeypatch.setitem(
        sys.modules,
        "cv2",
        SimpleNamespace(
            VideoCapture=lambda *a: capture,
            CAP_ANY=0,
            CAP_AVFOUNDATION=1,
            CAP_PROP_FRAME_WIDTH=2,
            CAP_PROP_FRAME_HEIGHT=3,
            CAP_PROP_FPS=4,
            flip=flip,
        ),
    )
    session.capture()
    preview, tracked = session.previews.get_nowait(), session.frames.get_nowait()
    assert session.errors.empty() and flips == [(original, 0)]
    assert tracked == (*preview, 1) and preview[1].rows == ((3, 4), (1, 2))
    assert samples == [(1, original)] and original.rows == ((1, 2), (3, 4))
    assert len(session.metrics.frames) == min(record_limit, 1)


@pytest.fixture
def camera_controls():
    class Control:
        def __init__(self, value=""):
            self.value, self.options = value, {}

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

        def configure(self, **kwargs):
            self.options.update(kwargs)

        def cget(self, key):
            return self.options.get(key)

    app = CameraGUI.__new__(CameraGUI)
    app.recording_page = SimpleNamespace(
        worker=None,
        stop=lambda: None,
        poll=lambda: None,
        update_controls=lambda: None,
        frame=SimpleNamespace(grid_remove=lambda: None),
    )
    app.footer, app.state_badge = Control(), Control()
    app.dashboard_widgets = ()
    app.background_appearances = ()
    app.closing = False
    app.camera_results = queue.Queue(maxsize=1)
    app.scanning_cameras = False
    app.video_thread = None
    app.video_cancel = threading.Event()
    app.video_results = queue.Queue(maxsize=1)
    app.metrics = None
    app.label_editor = None
    app.training_window = None
    app.session, app.cameras, app.frame, app.result = None, {}, None, None
    app.settings_widgets, app.source_buttons = [], []
    app.mode_buttons = []
    app.panel_view = SimpleNamespace(yview_moveto=lambda value: None)
    app.panel_layout = None
    app.video_path = None
    app.display_offset, app.display_scale = (0, 0), 1.0
    app.render_key = None
    app.panel_scroll_until = app.next_scroll_preview = 0.0
    app.panel_scroll_held = False
    app.pan_window = None
    app.selected_camera_name = None
    app.drag_start = None
    app.next_poll = 0.0
    app.coreml_overridden = False
    app.has_drone_model = False
    for name in (
        "camera",
        "status",
        "camera_select",
        "camera_mode_select",
        "refresh_button",
        "start_button",
        "performance",
        "save_metrics_button",
        "evaluate_button",
        "collect_button",
        "video_button",
        "test_video_button",
        "pause_button",
        "stop_button",
        "clear_button",
        "run_state",
        "observation_state",
        "actual_resolution",
        "processing_time",
        "observed",
        "preview_badge",
        "video_name",
        "heading",
        "advanced_summary",
        "flip_check",
        "recording_label",
    ):
        setattr(app, name, Control())
    for name, value in (
        ("mode", "수동 지정"),
        ("threshold", "0.65"),
        ("model", ""),
        ("device", "cpu"),
        ("use_coreml", False),
        ("resolution", "1080p · 60fps"),
        ("preview_fps", "60"),
        ("source", "camera"),
        ("flip_vertical", False),
        ("save_with_video", False),
        ("video_flip_vertical", False),
        ("page", "tracking"),
    ):
        setattr(app, name, Control(value))
    app.canvas = SimpleNamespace(
        delete=lambda *args: None,
        focus_set=lambda: None,
        update_idletasks=lambda: None,
        winfo_width=lambda: 640,
        winfo_height=lambda: 480,
        create_text=lambda *args, **kwargs: None,
    )
    return app


@pytest.mark.parametrize("choose_folder", [True, False])
def test_tracking_recording_uses_the_selected_folder_or_cancels_start(
    camera_controls, monkeypatch, tmp_path, choose_folder
):
    from unittest.mock import Mock

    app = camera_controls
    app.cameras["USB"] = {"index": 2, "name": "USB"}
    app.camera.set("USB")
    app.save_with_video.set(True)
    start = Mock(return_value=SimpleNamespace(metrics=SessionMetrics()))
    folder = Mock(return_value=str(tmp_path) if choose_folder else "")
    monkeypatch.setattr("tools.camera_gui.CameraSession", start)
    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(messagebox=None, filedialog=SimpleNamespace(askdirectory=folder)),
    )
    app.start_selected()
    folder.assert_called_once()
    if choose_folder:
        assert start.call_args.kwargs["recording_parent"] == str(tmp_path)
        assert app.recording_label.get() == "영상·측정 녹화 중"
    else:
        start.assert_not_called()
        assert app.session is None


def test_panel_layout_updates_only_when_panel_dimensions_change(camera_controls):
    from unittest.mock import Mock, call

    app = camera_controls
    app.panel_view.bbox = Mock(return_value=(0, 0, 368, 1100))
    app.panel_view.configure = Mock()
    panel = SimpleNamespace(winfo_reqwidth=Mock(return_value=368))

    app.update_panel_layout(panel)
    for _ in range(4):
        app.update_panel_layout(panel)
    panel.winfo_reqwidth.return_value = 390
    app.update_panel_layout(panel)
    app.panel_view.bbox.return_value = (0, 0, 390, 1430)
    app.update_panel_layout(panel)

    assert app.panel_view.configure.call_args_list == [
        call(width=368, scrollregion=(0, 0, 368, 1100)),
        call(width=390, scrollregion=(0, 0, 368, 1100)),
        call(width=390, scrollregion=(0, 0, 390, 1430)),
    ]


@pytest.mark.parametrize("mode,expected", [("수동 지정", "0.65"), ("YOLO 자동 검출", "0.25")])
def test_mode_change_applies_appropriate_quality_threshold(camera_controls, mode, expected):
    camera_controls.mode.set(mode)
    camera_controls.change_mode()
    assert camera_controls.threshold.get() == expected


def test_camera_picker_defaults_to_mac_and_preserves_usb_identity(camera_controls):
    usb = {"id": "usb", "name": "Webcam", "index": 0, "builtin": False, "kind": "USB 카메라"}
    twin = dict(usb, id="twin", index=1)
    mac = dict(usb, id="mac", name="MacBook 카메라", index=2, builtin=True, kind="Mac 내장 카메라")
    app = camera_controls

    def finish_listing(devices):
        app.camera_results.put_nowait((devices, None))
        app.finish_camera_refresh()

    finish_listing([usb, twin, mac])
    assert app.cameras[app.camera.get()]["id"] == "mac"
    assert tuple(app.cameras) == app.camera_select.options["values"]
    assert "USB 카메라 · Webcam (2)" in app.cameras
    app.camera.set("USB 카메라 · Webcam (2)")
    finish_listing([dict(mac, index=0), dict(twin, name="Renamed Webcam", index=1)])
    assert app.cameras[app.camera.get()]["id"] == "twin"
    assert app.camera.get() == "USB 카메라 · Renamed Webcam"
    finish_listing([mac])
    assert app.cameras[app.camera.get()]["id"] == "mac"
    finish_listing([])
    assert app.cameras == {} and app.camera.get() == "연결된 카메라 없음"
    assert app.start_button.options["state"] == "disabled"
    assert "연결된 카메라가 없습니다" in app.status.get()


def test_camera_refresh_waits_off_ui_thread_without_blocking_video(monkeypatch, camera_controls):
    import tools.camera_gui as gui

    app = camera_controls
    started, finished = threading.Event(), threading.Event()
    calls = []
    camera = {"id": "usb", "name": "Mock", "index": 0, "builtin": False, "kind": "USB"}

    def listing():
        calls.append(threading.get_ident())
        started.set()
        finished.wait(2)
        return [camera]

    monkeypatch.setattr(gui, "list_cameras", listing)
    app.status.set("입력을 선택하고 추적을 시작하세요.")
    app.refresh_cameras()
    try:
        assert started.wait(1) and len(calls) == 1 and calls[0] != threading.get_ident()
        assert app.scanning_cameras and app.cameras == {} and app.camera_results.empty()
        assert (
            app.start_button.options["state"] == app.refresh_button.options["state"] == "disabled"
        )
        assert app.refresh_button.options["text"] == "조회 중…"
        app.refresh_cameras()
        app.source.set("video")
        app.update_input_controls()
        assert app.status.get() == "입력을 선택하고 추적을 시작하세요."
        app.video_path = Path("local.mp4")
        app.update_input_controls()
        assert app.start_button.options["state"] == "normal"
        app.status.set("동영상 선택 완료")
    finally:
        finished.set()
    result = app.camera_results.get(timeout=1)
    app.camera_results.put_nowait(result)
    app.finish_camera_refresh()
    assert len(calls) == 1 and not app.scanning_cameras
    assert app.camera_select.options["state"] == "readonly"
    assert app.refresh_button.options["text"] == "↻ 새로고침"
    assert app.cameras[app.camera.get()] is camera and app.status.get() == "동영상 선택 완료"
    app.session = object()
    app.refresh_cameras()
    assert not app.scanning_cameras


@pytest.mark.parametrize("device", ["mps", "cpu", "cuda"])
@pytest.mark.parametrize("fps", ["30", "60"])
@pytest.mark.parametrize(
    ("mode", "resolution", "capture_fps"),
    [("1080p · 60fps", (1920, 1080), 60), ("4K · 30fps", (3840, 2160), 30)],
)
def test_camera_start_passes_selected_identity_and_locks_menu(
    monkeypatch, camera_controls, device, fps, mode, resolution, capture_fps
):
    import tools.camera_gui as gui

    camera = {"id": "usb", "index": 7, "name": "Webcam"}
    app, calls, errors = camera_controls, [], []
    app.device.set(device)
    app.use_coreml.set(True)  # A model-free session keeps its feature tracker device.
    app.resolution.set(mode)
    app.preview_fps.set(fps)
    app.cameras["USB 카메라 · Webcam"] = camera
    app.camera.set("USB 카메라 · Webcam")
    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(messagebox=SimpleNamespace(showerror=lambda *a: errors.append(a))),
    )

    def start(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(stop=threading.Event(), metrics=SessionMetrics())

    monkeypatch.setattr(gui, "CameraSession", start)
    app.start()
    assert calls == [
        (
            (camera, None, 0.65, device, resolution),
            {
                "capture_fps": capture_fps,
                "recording_parent": None,
                "manual_detector_path": None,
                "video_path": None,
                "flip_vertical": False,
                "background_appearances": (),
                "coreml_fallback_device": None,
            },
        )
    ]
    assert errors == []
    assert app.metrics.settings["preview_target_fps"] == int(fps)
    assert all(
        widget.options["state"] == "disabled"
        for widget in (
            app.camera_select,
            app.camera_mode_select,
            app.refresh_button,
            app.start_button,
        )
    )
    assert "USB 카메라 · Webcam 연결 중" in app.status.get()
    app.start()
    assert len(calls) == 1
    app.session = None
    app.camera.set("disconnected")
    app.start()
    assert len(calls) == 1 and len(errors) == 1
    assert "연결된 카메라를 선택" in errors[0][1]
    app.camera.set("USB 카메라 · Webcam")
    app.closing = True
    app.start()
    assert len(calls) == 1 and len(errors) == 1


@pytest.mark.parametrize("fps", ["0", "-30", "120", "invalid"])
def test_invalid_preview_fps_never_starts_capture(monkeypatch, camera_controls, fps):
    import tools.camera_gui as gui

    app, errors = camera_controls, []
    app.cameras["test"] = {"id": "test"}
    app.camera.set("test")
    app.preview_fps.set(fps)
    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(messagebox=SimpleNamespace(showerror=lambda *a: errors.append(a))),
    )
    monkeypatch.setattr(gui, "CameraSession", lambda *a: pytest.fail("Invalid FPS opens no input"))
    app.start()
    assert app.session is None and "30 또는 60" in errors[0][1]


@pytest.mark.parametrize("alive", [False, True])
def test_close_stops_workers_before_destroying_window(camera_controls, alive):
    app, destroyed, callbacks = camera_controls, [], []
    stop_calls = []
    session = SimpleNamespace(stop=threading.Event(), alive=lambda: alive, finish=lambda: None)

    def request_stop():
        stop_calls.append(True)
        session.stop.set()

    session.request_stop = request_stop
    app.session = session
    app.root = SimpleNamespace(
        destroy=lambda: destroyed.append(True),
        after=lambda delay, callback: callbacks.append((delay, callback)),
    )
    app.close()
    assert app.closing and session.stop.is_set()
    if alive:
        assert callbacks == [(50, app.finish_close)] and not destroyed
        app.close()
        assert len(callbacks) == 1
        session.alive = lambda: False
        callbacks[0][1]()
    else:
        assert not callbacks
    assert destroyed == stop_calls == [True]


@pytest.mark.parametrize("poll_first", [True, False])
def test_close_reports_paired_recording_write_error_once_before_destroy(
    camera_controls, monkeypatch, poll_first
):
    from unittest.mock import Mock

    app = camera_controls
    app.closing = True
    app.root = Mock()
    app.metrics = SessionMetrics(
        {"tracking_recording": {"error": "저장 공간 부족", "directory": "로컬 녹화 폴더"}}
    )
    session = app.session = SimpleNamespace(
        metrics=app.metrics,
        collector=None,
        alive=lambda: False,
        finish=Mock(),
        errors=queue.Queue(),
        stop=threading.Event(),
    )
    session.stop.set()
    calls = []
    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(
            messagebox=SimpleNamespace(showwarning=lambda title, msg, **kw: calls.append(msg))
        ),
    )
    app.root.destroy.side_effect = lambda: calls.append("창 닫음")
    if poll_first:
        app.poll()
    app.finish_close()
    session.finish.assert_called_once()
    assert len(calls) == 2 and "저장 공간 부족" in calls[0] and "로컬 녹화 폴더" in calls[0]
    assert calls[1] == "창 닫음"


def test_export_cannot_overwrite_the_full_paired_measurement(
    camera_controls, monkeypatch, tmp_path
):
    app = camera_controls
    app.metrics = SessionMetrics({"tracking_recording": {"directory": str(tmp_path)}})
    full = tmp_path / "measurement.json"
    full.write_bytes(b'{"frames":[{"frame_id":6001,"video_frame":5999}]}')
    original = full.read_bytes()
    (tmp_path / "review.html").touch()
    alias = tmp_path / "same.json"
    alias.hardlink_to(full)
    mixed_case = tmp_path / "Measurement.json"
    if not mixed_case.exists():
        mixed_case.hardlink_to(full)
    other_folder = tmp_path / "export"
    other_folder.mkdir()
    external_alias = other_folder / "summary.json"
    external_alias.hardlink_to(full)
    choices = iter([full, alias, full, alias, mixed_case, external_alias])
    errors = []
    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(
            filedialog=SimpleNamespace(asksaveasfilename=lambda **kw: str(next(choices))),
            messagebox=SimpleNamespace(showerror=lambda title, msg: errors.append(msg)),
        ),
    )
    app.save_metrics()
    app.save_metrics()
    assert not errors and full.read_bytes() == original
    app.metrics = SessionMetrics()
    for _ in range(3):
        app.save_metrics()
    assert len(errors) == 3 and full.read_bytes() == original
    app.save_metrics()
    assert len(errors) == 3 and full.read_bytes() == original
    assert not external_alias.samefile(full)
    assert json.loads(external_alias.read_text())["session_id"] == app.metrics.session_id


def test_camera_picker_disables_start_on_listing_error(monkeypatch, camera_controls):
    import tools.camera_gui as gui

    def unavailable():
        raise RuntimeError("카메라 목록을 읽지 못했습니다")

    monkeypatch.setattr(gui, "list_cameras", unavailable)
    app = camera_controls
    app.read_camera_list(app.camera_results)
    app.finish_camera_refresh()
    assert app.cameras == {} and app.camera_select.options["values"] == ()
    assert app.camera.get() == "카메라 목록 조회 실패"
    assert app.start_button.options["state"] == "disabled"
    assert app.status.get() == "카메라 목록을 읽지 못했습니다"


def test_close_cancel_applies_camera_lookup_finished_during_save_prompt(camera_controls):
    app = camera_controls
    camera = {"id": "usb", "name": "Mock", "index": 0, "builtin": False, "kind": "USB"}
    app.scanning_cameras = True
    app.update_input_controls()

    def cancel_close():
        app.camera_results.put_nowait(([camera], None))
        app.finish_camera_refresh()
        return False

    app.label_editor = SimpleNamespace(
        window=SimpleNamespace(winfo_exists=lambda: True),
        request_close=cancel_close,
    )
    app.close()
    assert not app.closing
    app.finish_camera_refresh()

    assert app.cameras[app.camera.get()] == camera
    assert not app.scanning_cameras
    assert app.camera_select.cget("state") == "readonly"
    assert app.refresh_button.cget("state") == "normal"
    assert app.refresh_button.cget("text") == "↻ 새로고침"
    assert app.start_button.cget("state") == "normal"


def test_close_does_not_wait_for_camera_lookup_or_apply_its_late_result(camera_controls):
    app = camera_controls
    destroyed = []
    app.root = SimpleNamespace(destroy=lambda: destroyed.append(True))
    app.scanning_cameras = True
    app.close()
    assert app.closing and destroyed == [True]
    app.camera_results.put_nowait(([], "이미 창을 닫은 뒤 도착"))
    app.finish_camera_refresh()
    assert not app.scanning_cameras and app.status.get() == ""
    assert not app.camera_select.options


@pytest.mark.parametrize("state", ["renumbered", "removed", "race", "unavailable"])
def test_capture_resolves_selected_id_and_rejects_connection_changes(monkeypatch, state):
    import tools.camera_gui as gui

    selected = {"id": "mac", "index": 0}
    devices = [{"id": "usb", "index": 0}, {"id": "mac", "index": 1}]
    opens, released, reads, listings = [], [], [], []

    def listing():
        listings.append(True)
        if state == "removed" or (state == "race" and len(listings) > 1):
            return devices[:1]
        return devices

    def read():
        reads.append(True)
        return False, None

    camera = SimpleNamespace(
        isOpened=lambda: state != "unavailable",
        set=lambda *args: None,
        read=read,
        release=lambda: released.append(True),
    )

    def open_camera(index, backend):
        opens.append((index, backend))
        return camera

    monkeypatch.setattr(gui.sys, "platform", "darwin")
    monkeypatch.setattr(gui, "list_cameras", listing)
    monkeypatch.setitem(
        sys.modules,
        "cv2",
        SimpleNamespace(
            CAP_AVFOUNDATION=1,
            CAP_ANY=0,
            CAP_PROP_FRAME_WIDTH=3,
            CAP_PROP_FRAME_HEIGHT=4,
            CAP_PROP_FPS=5,
            VideoCapture=open_camera,
        ),
    )
    session = CameraSession.__new__(CameraSession)
    session.collector = None
    session.collection_lock = threading.Lock()
    session.metrics = SessionMetrics({"requested_fps": 60})
    session.camera, session.resolution = selected, (1920, 1080)
    session.stop, session.errors = threading.Event(), queue.Queue()
    session.serial_write_lock = threading.Lock()
    session.capture()
    assert session.stop.is_set()
    error = session.errors.get_nowait()
    assert opens == ([] if state == "removed" else [(1, 1)])
    assert released == ([] if state == "removed" else [True])
    assert len(reads) == (1 if state == "renumbered" else 0)
    assert (
        "영상이 끊겼습니다"
        if state == "renumbered"
        else "연결되어 있지 않습니다"
        if state == "removed"
        else "목록이 바뀌었습니다"
        if state == "race"
        else "열 수 없습니다"
    ) in error


@pytest.fixture
def manual_appearance(monkeypatch):
    import tools.camera_gui as gui

    monkeypatch.setattr(gui, "color_signature", lambda image: "signature")
    monkeypatch.setattr(gui, "color_mask", lambda *args: SimpleNamespace(any=lambda: True))
    monkeypatch.setattr(gui, "verify_appearance", lambda frame, detection, signature: detection)
    monkeypatch.setattr(gui, "match_features", lambda *args: None)


def test_latest_frame_and_selection_bounds():
    channel = queue.Queue(maxsize=1)
    assert put_latest(channel, "old") is False
    assert put_latest(channel, "new") is True
    assert channel.get_nowait() == "new"
    assert selection_box((80, 70), (-5, -6), 100, 100) == (0, 0, 80, 70)
    assert selection_box((0, 0), (500, 500), 100, 100) == (0, 0, 100, 100)
    assert selection_box((0, 0), (4, 4), 100, 100) is None


def test_single_target_does_not_jump_on_loss():
    original = (10, 10, 30, 30, 0.8)
    nearby = (12, 12, 32, 32, 0.7)
    other = (70, 70, 90, 90, 0.99)
    assert choose_target([original, other], None) == other
    assert choose_target([nearby, other], original[:4]) == nearby
    assert choose_target([other], original[:4]) is None
    assert choose_target([], None) is None
    assert overlap((0, 0, 0, 0), (0, 0, 0, 0)) == 0


def test_single_target_prefers_matching_box_over_confident_background_growth():
    previous = (270, 922, 518, 1059)
    drone = (272, 901, 520, 1061, 0.39)
    background = (260, 864, 606, 1064, 0.52)
    assert choose_target([background, drone], previous) == drone
    previous = drone[:4]
    expanded_background = (0, 0, 1080, 1359, 0.99)
    assert choose_target([expanded_background], previous) is None
    assert choose_target([(277, 899, 507, 1049, 0.3)], previous) is not None
    assert choose_target([(260, 890, 540, 1080, 0.7)], previous) is not None


@pytest.mark.parametrize(
    "times,confirmed",
    [
        ((0.2, 0.3, 0.4), True),
        ((0.2, 0.49, 0.69), True),
        ((0.2, 0.49, 0.71), False),
        ((0.2, 0.2, 0.3), False),
        ((0.2, 0.15, 0.25), False),
    ],
)
def test_yolo_reacquisition_requires_three_new_frames_within_half_second(times, confirmed):
    target = YoloReacquisition()
    box = (10, 10, 30, 30, 0.8)
    assert target.observe(box, 0) == (None, "재획득 확인 중 (1/3)")
    assert target.observe(box, 0.05) == (None, "재획득 확인 중 (2/3)")
    assert target.observe(box, 0.10) == (box, "YOLO")
    target.confirmed_box = box[:4]
    assert target.observe(None, 0.15) == (None, "재검색")
    for observed in times:
        detection, method = target.observe(box, observed)
    assert detection == (box if confirmed else None)
    assert (method == "재획득") == confirmed
    assert target.required != confirmed


def test_yolo_reacquisition_discards_missing_changed_and_expired_candidates():
    target = YoloReacquisition()
    box, other = (10, 10, 30, 30, 0.8), (70, 70, 90, 90, 0.99)
    target.lose()
    target.observe(box, 0.1)
    assert target.observe(other, 0.2) == (None, "재획득 확인 중 (1/3)")
    assert target.observe(other, 0.3) == (None, "재획득 확인 중 (2/3)")
    assert target.observe(None, 0.4) == (None, "재검색")
    assert target.candidate is None
    target.observe(other, 0.5)
    assert target.candidate_for(1.01) is None
    assert target.observe(other, 1.02) == (None, "재획득 확인 중 (1/3)")


def test_yolo_requires_a_strong_frame_to_acquire_but_keeps_a_weak_track(run_yolo_frames):
    panel = (60, 12, 83, 34, 0.46)
    faint = (16, 72, 36, 91, 0.27)
    strong = (*faint[:4], 0.50)
    frames = [[panel]] * 6 + [[faint], [strong], [faint], [faint], []] + [[faint]] * 3
    frames.extend([[strong], [faint], [faint]])
    results, measurements = run_yolo_frames([(i * 0.04, boxes) for i, boxes in enumerate(frames)])

    assert [row[2] for row in results] == [None] * 8 + [faint, faint] + [None] * 6 + [faint]
    assert measurements[5]["yolo"]["stage"] == measurements[13]["yolo"]["stage"] == "filtered"
    assert results[-1][5] == "재획득"


def test_yolo_preserves_a_higher_user_threshold_during_acquisition_and_tracking(run_yolo_frames):
    box = (16, 72, 36, 91, 0.8)
    weak = (*box[:4], 0.60)
    boxes = [weak] * 3 + [box] * 4 + [weak]
    results, _ = run_yolo_frames([(i * 0.04, [b]) for i, b in enumerate(boxes)], threshold=0.70)
    assert [row[2] for row in results] == [None] * 5 + [box, box, None]


@pytest.mark.parametrize("interruption", ["different_box", "expired"])
def test_yolo_strong_score_expires_with_its_candidate(interruption):
    target = YoloReacquisition()
    strong = (10, 10, 30, 30, 0.80)
    faint = (70, 70, 90, 90, 0.35) if interruption == "different_box" else (*strong[:4], 0.35)
    start = 0.1 if interruption == "different_box" else 0.6
    target.observe(strong, 0.0)
    for i in range(3):
        assert target.observe(faint, start + i * 0.05)[0] is None
    assert target.required and target.candidate is None


def test_yolo_repeated_large_background_cannot_replace_confirmed_target(run_yolo_frames):
    box, background, returned = (
        (10, 10, 30, 30, 0.9),
        (0, 0, 100, 100, 0.99),
        (70, 70, 90, 90, 0.8),
    )
    records, _ = run_yolo_frames(
        [
            (0, [box]),
            (0.1, []),
            (2.01, [background]),
            (2.1, [background]),
            (2.2, [background]),
            (2.3, [background, returned]),
            (2.4, [returned]),
            (2.5, [returned]),
        ],
        establish=True,
    )
    assert [r[2] for r in records] == [box, None, None, None, None, None, None, returned]
    assert all(r[5] == "재검색" for r in records[2:5])


@pytest.mark.parametrize("score,found", [(0.8, True), (0.2, False), (float("nan"), False)])
def test_template_threshold(monkeypatch, score, found):
    cv = SimpleNamespace(
        INTER_AREA=3,
        INTER_LINEAR=1,
        resize=lambda source, size, interpolation: SimpleNamespace(
            shape=(size[1], size[0]), std=lambda: 20
        ),
        TM_CCOEFF_NORMED=5,
        matchTemplate=lambda *args: None,
        minMaxLoc=lambda scores: (0, score, (0, 0), (4, 6)),
    )
    monkeypatch.setitem(sys.modules, "cv2", cv)
    frame = SimpleNamespace(shape=(100, 100))
    template = SimpleNamespace(shape=(12, 20), std=lambda: 20)
    result = match_template(frame, template, 0.65)
    assert (result is not None) == found
    if found:
        assert result == (4, 6, 24, 18, 0.8)
    assert match_template(SimpleNamespace(shape=(5, 5)), template, 0.65) is None


def test_camera_failure_releases_device(monkeypatch):
    released = []
    camera = SimpleNamespace(
        isOpened=lambda: True,
        set=lambda *args: None,
        read=lambda: (False, None),
        release=lambda: released.append(True),
    )
    cv = SimpleNamespace(
        CAP_AVFOUNDATION=1,
        CAP_ANY=0,
        CAP_PROP_FRAME_WIDTH=3,
        CAP_PROP_FRAME_HEIGHT=4,
        CAP_PROP_FPS=5,
        VideoCapture=lambda *args: camera,
    )
    monkeypatch.setitem(sys.modules, "cv2", cv)
    session = CameraSession.__new__(CameraSession)
    session.collector = None
    session.collection_lock = threading.Lock()
    session.metrics = SessionMetrics({"requested_fps": 60})
    session.camera = 0
    session.resolution = (1920, 1080)
    session.stop = threading.Event()
    session.errors = queue.Queue()
    session.frames = queue.Queue(maxsize=1)
    session.serial_write_lock = threading.Lock()
    session.capture()
    assert session.stop.is_set()
    assert "영상이 끊겼습니다" in session.errors.get_nowait()
    assert released == [True]


def test_scale_sizes_keep_aspect_and_fit_small_targets():
    sizes = template_sizes((80, 100), (480, 640))
    assert sizes[0] == (100, 80)
    assert (10, 8) in sizes
    assert (200, 160) in sizes
    assert len(sizes) == len(set(sizes))
    assert all(8 <= w <= 640 and 8 <= h <= 480 for w, h in sizes)
    assert all(abs(w / 100 - h / 80) <= 1 / 80 for w, h in sizes)
    assert template_sizes((80, 100), (7, 640)) == []
    assert template_sizes((80, 100), (40, 50))  # Original too large, smaller copy fits.


def test_scaled_match_uses_best_size_and_rejects_flat_template(monkeypatch):
    cv = SimpleNamespace(
        INTER_AREA=3,
        INTER_LINEAR=1,
        TM_CCOEFF_NORMED=5,
        resize=lambda source, size, interpolation: SimpleNamespace(
            shape=(size[1], size[0]), std=source.std
        ),
        matchTemplate=lambda frame, sample, method: sample.shape,
        minMaxLoc=lambda shape: (0, 0.95 if shape == (8, 10) else 0.2, (0, 0), (30, 40)),
    )
    monkeypatch.setitem(sys.modules, "cv2", cv)
    frame = SimpleNamespace(shape=(480, 640))
    template = SimpleNamespace(shape=(80, 100), std=lambda: 20)
    assert match_template(frame, template, 0.65) == (30, 40, 40, 48, 0.95)
    template.std = lambda: 0
    assert match_template(frame, template, 0.65) is None


def test_scale_refinement_can_recover_a_match_below_coarse_threshold(monkeypatch):
    cv = SimpleNamespace(
        INTER_AREA=3,
        INTER_LINEAR=1,
        TM_CCOEFF_NORMED=5,
        resize=lambda source, size, interpolation: SimpleNamespace(
            shape=(size[1], size[0]), std=lambda: 20
        ),
        matchTemplate=lambda frame, sample, method: sample.shape,
        minMaxLoc=lambda shape: (
            0,
            0.95 if shape == (40, 50) else 0.5 if shape == (41, 51) else 0.2,
            (0, 0),
            (30, 40),
        ),
    )
    monkeypatch.setitem(sys.modules, "cv2", cv)
    assert match_template(
        SimpleNamespace(shape=(480, 640)),
        SimpleNamespace(shape=(80, 100), std=lambda: 20),
        0.65,
    ) == (30, 40, 80, 80, 0.95)


def test_exact_template_match_skips_expensive_scale_search(monkeypatch):
    calls = []
    cv = SimpleNamespace(
        INTER_AREA=3,
        INTER_LINEAR=1,
        TM_CCOEFF_NORMED=5,
        matchTemplate=lambda frame, sample, method: calls.append(sample.shape),
        minMaxLoc=lambda scores: (0, 0.96, (0, 0), (30, 40)),
    )
    monkeypatch.setitem(sys.modules, "cv2", cv)
    assert match_template(
        SimpleNamespace(shape=(1080, 1920)),
        SimpleNamespace(shape=(500, 300), std=lambda: 20),
        0.65,
    ) == (30, 40, 330, 540, 0.96)
    assert calls == [(500, 300)]


def test_fast_matching_uses_one_native_scale_even_below_early_return_score(monkeypatch):
    calls = []
    monkeypatch.setitem(
        sys.modules,
        "cv2",
        SimpleNamespace(
            TM_CCOEFF_NORMED=5,
            matchTemplate=lambda frame, sample, method: calls.append(sample.shape),
            minMaxLoc=lambda scores: (0, 0.85, (0, 0), (30, 40)),
        ),
    )
    result = match_template(
        SimpleNamespace(shape=(1080, 1920)),
        SimpleNamespace(shape=(80, 100), std=lambda: 20),
        0.8,
        fast=True,
    )
    assert result == (30, 40, 130, 120, 0.85)
    assert calls == [(80, 100)]


@pytest.mark.parametrize("device", ["cpu", "mps", "cuda"])
def test_manual_model_requires_pinned_hash_and_never_downloads(monkeypatch, tmp_path, device):
    import hashlib

    import tools.camera_gui as gui

    path = tmp_path / "local.onnx"
    monkeypatch.setattr(gui, "MANUAL_MODEL", path)
    assert create_manual_tracker(0.65, device) is None
    path.write_bytes(b"invalid")
    with pytest.raises(ValueError, match="해시"):
        create_manual_tracker(0.65, device)
    monkeypatch.setattr(gui, "MANUAL_MODEL_SHA256", hashlib.sha256(b"invalid").hexdigest())
    params = SimpleNamespace()
    calls = []
    monkeypatch.setitem(
        sys.modules,
        "tools.manual_vit",
        SimpleNamespace(
            TorchVitTracker=lambda p, threshold, selected: calls.append((p, threshold, selected))
            or "gpu-tracker"
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "cv2",
        SimpleNamespace(
            TrackerVit_Params=lambda: params,
            TrackerVit_create=lambda p: calls.append(p) or "tracker",
        ),
    )
    if device in ("mps", "cuda"):
        assert create_manual_tracker(0.65, device) == "gpu-tracker"
        assert calls == [(path, 0.65, device)]
    else:
        assert create_manual_tracker(0.65, device) == "tracker"
        assert params.net == str(path) and params.tracking_score_threshold == 0.65
        assert calls == [params]


@pytest.mark.parametrize(
    "ok,box,score,expected",
    [
        (True, (10, 20, 30, 40), 0.8, (10, 20, 40, 60, 0.8)),
        (False, (10, 20, 30, 40), 0.9, None),
        (True, (10, 20, 30, 40), 0.4, None),
        (True, (10, 20, 30, 40), float("nan"), None),
        (True, (10, 20, -30, 40), 0.8, None),
        (True, (10, 20, 7, 40), 0.8, None),
        (True, (float("nan"), 20, 30, 40), 0.8, None),
        (True, (1900, 20, 30, 40), 0.8, (1900, 20, 1920, 60, 0.8)),
        (True, (1950, 20, 30, 40), 0.8, None),
    ],
)
def test_learned_tracker_requires_a_valid_observation(ok, box, score, expected):
    tracker = SimpleNamespace(update=lambda frame: (ok, box), getTrackingScore=lambda: score)
    assert tracker_detection(tracker, SimpleNamespace(shape=(1080, 1920)), 0.65) == expected


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "turn",
        "few",
        "missing",
        "drift",
        "outliers",
        "cluster",
        "scale",
        "scale_y",
        "reflection",
        "shear",
        "nan",
        "edge",
    ],
)
def test_motion_requires_consistent_distributed_features(monkeypatch, failure):
    class Array(list):
        def reshape(self, *args):
            return self

        def ravel(self):
            return self

        def tolist(self):
            return list(self)

        def __getitem__(self, index):
            return (
                Array(list.__getitem__(self, i) for i in index)
                if isinstance(index, list)
                else super().__getitem__(index)
            )

        def __iadd__(self, offset):
            self[:] = [(x + offset[0], y + offset[1]) for x, y in self]
            return self

    class Image:
        shape = (1080, 1920, 3)

        def __getitem__(self, slices):
            return self

    points = [
        (10, 10),
        (150, 10),
        (10, 150),
        (150, 150),
        (80, 60),
        (60, 80),
        (100, 100),
        (120, 130),
    ]
    if failure == "few":
        points = points[:5]
    if failure == "cluster":
        points = [(20 + i, 20 + i) for i in range(8)]
    calls = []

    def flow(before, frame, features, unused, **kwargs):
        calls.append(features)
        if failure == "missing":
            return None, None, None
        dx = 10 if len(calls) == 1 else -10
        dy = 5 if len(calls) == 1 else (-1 if failure == "drift" else -5)
        return Array((x + dx, y + dy) for x, y in features), Array([1] * len(features)), None

    matrix = [[1, 0, 10], [0, 1, 5]]
    if failure == "turn":
        matrix = [[0.8, 0, 70], [0, 1.1, -25]]
    if failure == "scale":
        matrix = [[1.5, 0, 10], [0, 1.5, 5]]
    if failure == "scale_y":
        matrix[1][1] = 1.5
    if failure == "reflection":
        matrix[1][1] = -1
    if failure == "shear":
        matrix[0][1] = 0.6
    if failure == "nan":
        matrix[0][2] = float("nan")
    if failure == "edge":
        matrix[0][2] = -1000
    cv = SimpleNamespace(
        COLOR_BGR2GRAY=6,
        RANSAC=8,
        cvtColor=lambda image, code: image,
        goodFeaturesToTrack=lambda *args, **kwargs: Array(points),
        calcOpticalFlowPyrLK=flow,
        estimateAffine2D=lambda *args, **kwargs: (
            Array(matrix),
            Array(
                [1] * (4 if failure == "outliers" else len(points))
                + [0] * (4 if failure == "outliers" else 0)
            ),
        ),
    )
    monkeypatch.setitem(sys.modules, "cv2", cv)
    result = track_motion(Image(), Image(), (200, 200, 400, 400), 0.65)
    expected = (210, 205, 410, 405, 1.0) if failure is None else None
    if failure == "turn":
        expected = (230, 195, 390, 415, 1.0)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)


@pytest.mark.parametrize("reset", ["clear", "geometry"])
@pytest.mark.parametrize("recovered", [False, True])
def test_manual_worker_motion_recovery_and_reset(monkeypatch, manual_appearance, reset, recovered):
    import time

    import tools.camera_gui as gui

    session = CameraSession.__new__(CameraSession)
    session.collector = None
    session.collection_lock = threading.Lock()
    session.metrics = SessionMetrics()
    session.model_path, session.threshold, session.device = None, 0.65, "cpu"
    session.stop = threading.Event()
    session.errors, session.selections = queue.Queue(), queue.Queue(maxsize=1)
    session.results = queue.Queue(maxsize=1)

    class Frame:
        def __init__(self, shape):
            self.shape = shape

        def __getitem__(self, slices):
            return "patch"

    selected = Frame((1080, 1920, 3))
    box = (800, 200, 1100, 700)
    session.selections.put(("template", box, selected, time.monotonic()))
    frames, motion_calls, searches, records = [], [], [], []

    def get(timeout):
        shape = (480, 640, 3) if reset == "geometry" and len(frames) >= 2 else (1080, 1920, 3)
        frame = Frame(shape)
        frames.append(frame)
        if len(frames) == 3 and reset == "clear":
            session.selections.put(None)
        if len(frames) == 4:
            session.stop.set()
        return time.monotonic(), frame, len(frames)

    def motion(before, current, previous, threshold):
        motion_calls.append((before, current, previous))
        return (*box, 0.9) if len(motion_calls) == 1 else None

    def search(*args, **kwargs):
        searches.append((args, kwargs))
        if recovered and kwargs.get("fast") and args[3] == (0, 0, 1920, 1080):
            return (1500, 800, 1800, 1080, 0.95)
        return None

    monkeypatch.setattr(gui, "track_motion", motion)
    monkeypatch.setattr(gui, "create_manual_tracker", lambda threshold, device: None)
    monkeypatch.setattr(gui, "match_region", search)
    monkeypatch.setattr(gui, "put_latest", lambda channel, record: records.append(record) or False)
    monkeypatch.setitem(
        sys.modules,
        "cv2",
        SimpleNamespace(
            COLOR_BGR2GRAY=6, cvtColor=lambda image, code: SimpleNamespace(std=lambda: 20)
        ),
    )
    session.frames = SimpleNamespace(get=get)
    session.process()
    assert session.errors.empty(), list(session.errors.queue)
    assert motion_calls == [(selected, frames[0], box), (frames[0], frames[1], box)]
    assert len(searches) == (2 if recovered else 3)
    assert searches[0][1] == {"fast": True, "unique": False}
    assert searches[1][1] == {"fast": True, "unique": True}
    assert searches[1][0][2:4] == (0.8, (0, 0, 1920, 1080))
    if not recovered:
        assert searches[2][0][3] == target_crop(box, (1080, 1920))
    assert records[0][2] == (*box, 0.9)
    assert records[0][5] == "특징점"
    if recovered:
        assert records[1][2] == (1500, 800, 1800, 1080, 0.95)
        assert records[1][4:] == ((0, 0, 1920, 1080), "빠른 재검색")
    else:
        assert records[1][2] is None
    assert all(record[2] is None for record in records[2:])


@pytest.mark.parametrize("reset", ["clear", "geometry"])
@pytest.mark.parametrize("device", ["cpu", "mps", "cuda"])
def test_manual_worker_uses_vit_and_clears_its_state(monkeypatch, manual_appearance, reset, device):
    import time

    import tools.camera_gui as gui

    initializations, observations, frames, records = [], [], [], []

    class Frame:
        def __init__(self, shape):
            self.shape = shape

        def __getitem__(self, slices):
            return SimpleNamespace(std=lambda: 20)

    tracker = SimpleNamespace(init=lambda frame, box: initializations.append((frame, box)))
    session = CameraSession.__new__(CameraSession)
    session.collector = None
    session.collection_lock = threading.Lock()
    session.metrics = SessionMetrics()
    session.model_path, session.threshold, session.device = None, 0.65, device
    session.stop = threading.Event()
    session.errors, session.selections = queue.Queue(), queue.Queue(maxsize=1)
    session.results = queue.Queue(maxsize=1)
    selected = Frame((1080, 1920, 3))
    session.selections.put(("template", (800, 200, 1100, 700), selected, time.monotonic()))

    def get(timeout):
        shape = (480, 640, 3) if reset == "geometry" and frames else (1080, 1920, 3)
        frame = Frame(shape)
        frames.append(frame)
        if len(frames) == 2:
            if reset == "clear":
                session.selections.put(None)
            session.stop.set()
        return time.monotonic(), frame, len(frames)

    def detection(current_tracker, frame, threshold):
        observations.append((current_tracker, frame, threshold))
        return (900, 200, 1200, 700, 0.9)

    def create_tracker(threshold, selected_device):
        assert (threshold, selected_device) == (0.65, device)
        return tracker

    monkeypatch.setattr(gui, "create_manual_tracker", create_tracker)
    monkeypatch.setattr(gui, "track_motion", lambda *args: None)
    monkeypatch.setattr(gui, "tracker_detection", detection)
    monkeypatch.setattr(gui, "put_latest", lambda channel, record: records.append(record) or False)
    monkeypatch.setitem(
        sys.modules, "cv2", SimpleNamespace(COLOR_BGR2GRAY=6, cvtColor=lambda image, code: image)
    )
    session.frames = SimpleNamespace(get=get)
    session.process()
    assert session.errors.empty(), list(session.errors.queue)
    assert session.manual_engine == f"특징점 CPU + ViT {device.upper()}"
    assert initializations == [(selected, (800, 200, 300, 500))]
    assert observations == [(tracker, frames[0], 0.65)]
    assert records[0][5] == "ViT"
    assert records[0][2] == (900, 200, 1200, 700, 0.9)
    assert records[1][2] is None


@pytest.mark.parametrize("return_pose", ["initial", "recent", "features"])
@pytest.mark.parametrize("reset", ["clear", "geometry"])
@pytest.mark.parametrize("confirmation", ["flow", "template"])
def test_manual_worker_reacquires_after_leaving_frame(
    monkeypatch, manual_appearance, return_pose, reset, confirmation
):
    import tools.camera_gui as gui

    clock = SimpleNamespace(now=10.0)
    initial, recent = (SimpleNamespace(std=lambda: 20) for _ in range(2))

    class Frame:
        def __init__(self, name, shape=(1080, 1920, 3)):
            self.name, self.shape = name, shape

        def __getitem__(self, slices):
            return recent

    frames = [
        Frame(name) for name in ("pose", "absent", "absent", "return", "confirm", "move", "reset")
    ]
    if reset == "geometry":
        frames[-1].shape = (480, 640, 3)
    selected = Frame("selected")
    original_box, returned_box = (100, 100, 200, 180), (1700, 900, 1800, 980)
    records, searches, motions, initializations, feature_searches = [], [], [], [], []
    motor_boxes = []
    tracker = SimpleNamespace(init=lambda frame, box: initializations.append((frame, box)))
    session = CameraSession.__new__(CameraSession)
    session.collector = None
    session.collection_lock = threading.Lock()
    session.metrics = SessionMetrics()
    session.model_path, session.threshold, session.device = None, 0.65, "cpu"
    session.stop = threading.Event()
    session.errors, session.selections = queue.Queue(), queue.Queue(maxsize=1)
    session.results = queue.Queue(maxsize=1)
    session.pan_tilt = SimpleNamespace(
        update=lambda at, shape, box, **kwargs: motor_boxes.append(box),
        hold=lambda *, publish: publish(),
        stop=lambda: None,
    )
    session.selections.put((initial, original_box, selected, clock.now))
    remaining = iter(zip((10.1, 10.2, 13.0, 13.1, 13.2, 13.3, 13.4), frames, strict=True))

    def get(timeout):
        clock.now, frame = next(remaining)
        if frame.name == "reset":
            if reset == "clear":
                session.selections.put(None)
            session.stop.set()
        return clock.now, frame, frames.index(frame) + 1

    def motion(before, frame, box, threshold):
        motions.append((before, frame))
        if frame.name == "pose":
            return (*original_box, 0.9)
        if frame.name == "move" or (frame.name == "confirm" and confirmation == "flow"):
            return (*returned_box, 0.9)
        return None

    def search(frame, sample, threshold, region, **kwargs):
        searches.append((frame, sample, threshold, region, kwargs))
        if frame.name == "confirm" and confirmation == "template" and kwargs.get("fast"):
            return (*returned_box, 0.95)
        wanted = initial if return_pose == "initial" else recent
        if (
            return_pose != "features"
            and frame.name == "return"
            and sample is wanted
            and kwargs.get("fast")
        ):
            return (*returned_box, 0.95)
        return None

    def features(frame, sample, threshold, mask, frame_features):
        feature_searches.append((frame, sample, frame_features))
        return (
            (*returned_box, 0.95)
            if return_pose == "features" and frame.name == "return" and sample is initial
            else None
        )

    monkeypatch.setattr(gui, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(gui, "create_manual_tracker", lambda threshold, device: tracker)
    monkeypatch.setattr(gui, "track_motion", motion)
    monkeypatch.setattr(gui, "tracker_detection", lambda *args: None)
    monkeypatch.setattr(gui, "match_region", search)
    monkeypatch.setattr(gui, "match_features", features)
    monkeypatch.setattr(gui, "put_latest", lambda channel, record: records.append(record) or False)
    monkeypatch.setitem(
        sys.modules, "cv2", SimpleNamespace(COLOR_BGR2GRAY=6, cvtColor=lambda image, code: image)
    )
    session.frames = SimpleNamespace(get=get)
    session.process()
    assert session.errors.empty(), list(session.errors.queue)
    assert records[1][2] is records[2][2] is records[6][2] is None
    assert records[1][5] == records[2][5] == "재검색"
    assert records[3][2] is None and records[3][5] == "재획득 확인 중"
    assert records[4][2] == (*returned_box, 0.9 if confirmation == "flow" else 0.95)
    assert records[4][5] == "재획득"
    assert records[5][5] == "특징점"
    assert motor_boxes == [original_box, None, None, None, None, None]
    assert session.manual_target_lost
    assert motions == [
        (selected, frames[0]),
        (frames[0], frames[1]),
        (frames[3], frames[4]),
        (frames[4], frames[5]),
    ]
    assert [frame for frame, box in initializations] == [selected, frames[0], frames[4], frames[5]]
    returning = [call for call in searches if call[0] is frames[3]]
    assert all(
        call[2:] == (0.8, (0, 0, 1920, 1080), {"fast": True, "unique": True}) for call in returning
    )
    assert not any(call[0] is frames[6] for call in searches)
    first_miss, second_miss = (
        [(sample, cache) for frame, sample, cache in feature_searches if frame is absent]
        for absent in frames[1:3]
    )
    for attempts in (first_miss, second_miss):
        assert [sample for sample, cache in attempts] == [initial, recent]
        assert attempts[0][1] is attempts[1][1]
    assert first_miss[0][1] is not second_miss[0][1]
    if return_pose == "features":
        assert [sample for frame, sample, cache in feature_searches if frame is frames[3]] == [
            initial
        ]


@pytest.mark.parametrize("invalid", ["edge", "flat", "stale"])
def test_manual_worker_does_not_remember_invalid_appearance(
    monkeypatch, manual_appearance, invalid
):
    import tools.camera_gui as gui

    clock = SimpleNamespace(now=10.0)
    initial = SimpleNamespace(std=lambda: 20)
    patch = SimpleNamespace(std=lambda: 4 if invalid == "flat" else 20)

    class Frame:
        shape = (1080, 1920, 3)

        def __getitem__(self, slices):
            return patch

    frames = [Frame() for _ in range(4)]
    box = (0 if invalid == "edge" else 100, 100, 200, 180)
    samples, records = [], []
    session = CameraSession.__new__(CameraSession)
    session.collector = None
    session.collection_lock = threading.Lock()
    session.metrics = SessionMetrics()
    session.model_path, session.threshold, session.device = None, 0.65, "cpu"
    session.stop = threading.Event()
    session.errors, session.selections = queue.Queue(), queue.Queue(maxsize=1)
    session.results = queue.Queue(maxsize=1)
    session.selections.put((initial, box, Frame(), clock.now))
    remaining = iter(zip((10.1, 13.0, 13.1, 13.2), frames, strict=True))

    def get(timeout):
        clock.now, frame = next(remaining)
        if frame is frames[-1]:
            session.stop.set()
        return clock.now, frame, frames.index(frame) + 1

    def motion(before, frame, previous, threshold):
        if frame is frames[-1]:
            return (1700, 900, 1800, 980, 0.9)
        if invalid == "stale" and frame is frames[0]:
            clock.now += 0.6
        return (*box, 0.9)

    def search(frame, sample, threshold, region, **kwargs):
        samples.append(sample)
        if frame is frames[2] and sample is initial and kwargs.get("fast"):
            return (1700, 900, 1800, 980, 0.95)
        return None

    monkeypatch.setattr(gui, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(gui, "create_manual_tracker", lambda threshold, device: None)
    monkeypatch.setattr(gui, "track_motion", motion)
    monkeypatch.setattr(gui, "match_region", search)
    monkeypatch.setattr(gui, "put_latest", lambda channel, record: records.append(record) or False)
    monkeypatch.setitem(
        sys.modules, "cv2", SimpleNamespace(COLOR_BGR2GRAY=6, cvtColor=lambda image, code: image)
    )
    session.frames = SimpleNamespace(get=get)
    session.process()
    assert session.errors.empty(), list(session.errors.queue)
    assert all(sample is initial for sample in samples)
    assert records[1][2] is None
    assert records[2][2] is None and records[2][5] == "재획득 확인 중"
    assert records[3][2] == (1700, 900, 1800, 980, 0.9)
    assert records[3][5] == "재획득"
    if invalid == "stale":
        assert records[0][2] is None


@pytest.mark.parametrize("runner_up,found", [(0.7, True), (0.9, False), (float("nan"), False)])
def test_recovery_rejects_ambiguous_template_peaks(monkeypatch, runner_up, found):
    masked = []

    class Scores:
        def __setitem__(self, region, value):
            masked.append((region, value))

    peaks = iter([(0, 0.95, (0, 0), (4, 6)), (0, runner_up, (0, 0), (60, 60))])
    monkeypatch.setitem(
        sys.modules,
        "cv2",
        SimpleNamespace(
            TM_CCOEFF_NORMED=5,
            matchTemplate=lambda *args: Scores(),
            minMaxLoc=lambda scores: next(peaks),
        ),
    )
    result = match_template(
        SimpleNamespace(shape=(100, 100)),
        SimpleNamespace(shape=(12, 20), std=lambda: 20),
        0.8,
        fast=True,
        unique=True,
    )
    assert (result is not None) == found
    assert masked == [((slice(0, 13), slice(0, 15)), -1)]


@pytest.mark.parametrize(
    "distance,accepted",
    [(0.2, True), (0.45, True), (0.46, False), (-1, False), (float("nan"), False)],
)
def test_color_anchor_rejects_background_and_invalid_distance(monkeypatch, distance, accepted):
    import tools.camera_gui as gui

    class Frame:
        def __getitem__(self, slices):
            assert slices == (slice(20, 80), slice(10, 50))
            return "patch"

    monkeypatch.setattr(
        gui, "color_signature", lambda image: SimpleNamespace(reshape=lambda *args: image)
    )

    def compare(anchor, current, metric):
        assert (anchor, current, metric) == ("anchor", "patch", 3)
        return distance

    monkeypatch.setitem(
        sys.modules, "cv2", SimpleNamespace(HISTCMP_BHATTACHARYYA=3, compareHist=compare)
    )
    detection = (10, 20, 50, 80, 0.95)
    anchor = SimpleNamespace(reshape=lambda *args: "anchor")
    assert verify_appearance(Frame(), detection, anchor) == (detection if accepted else None)
    assert verify_appearance(Frame(), None, "anchor") is None


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "turn",
        "few",
        "descriptors",
        "scene_descriptors",
        "ambiguous",
        "duplicate",
        "outliers",
        "cluster",
        "scale",
        "scale_y",
        "reflection",
        "shear",
        "nan",
        "outside",
    ],
)
def test_global_features_require_unique_distributed_geometry(monkeypatch, failure):
    class Array(list):
        def tolist(self):
            return list(self)

        def ravel(self):
            return self

    points = [(20, 20), (80, 20), (20, 80), (80, 80), (40, 50), (50, 40), (60, 60), (70, 70)]
    if failure == "cluster":
        points = [(20 + i, 20 + i) for i in range(8)]
    keys = [SimpleNamespace(pt=p) for p in points]
    calls, conversions = [], []

    def detect(image, mask):
        calls.append(mask)
        if failure == "descriptors" or (failure == "scene_descriptors" and mask is not None):
            return keys, None
        return keys, "descriptors"

    def convert(image, code):
        conversions.append((image, code))
        return image

    pairs = [
        [
            SimpleNamespace(
                queryIdx=i,
                trainIdx=0 if failure == "duplicate" else i,
                distance=19 if failure == "ambiguous" else 10,
            ),
            SimpleNamespace(distance=20),
        ]
        for i in range(8)
    ]
    if failure == "few":
        pairs = pairs[:7]
    matrix = [[0, -1, 300], [1, 0, 200]]
    if failure == "turn":
        matrix = [[0.5, 0, 300], [0, 1.2, 200]]
    if failure == "scale":
        matrix = [[3, 0, 300], [0, 3, 200]]
    if failure == "scale_y":
        matrix = [[1, 0, 300], [0, 3, 200]]
    if failure == "reflection":
        matrix = [[1, 0, 300], [0, -1, 200]]
    if failure == "shear":
        matrix = [[1, 0.6, 300], [0, 1, 200]]
    if failure == "nan":
        matrix[0][2] = float("nan")
    if failure == "outside":
        matrix[0][2] = 2000
    cv = SimpleNamespace(
        COLOR_BGR2GRAY=6,
        COLOR_BGR2HSV=40,
        NORM_HAMMING=6,
        THRESH_BINARY=0,
        RANSAC=8,
        ORB_create=lambda **kwargs: SimpleNamespace(detectAndCompute=detect),
        cvtColor=convert,
        calcBackProject=lambda *args: "projection",
        threshold=lambda *args: (1, "color mask"),
        BFMatcher=lambda norm: SimpleNamespace(knnMatch=lambda *args, **kwargs: pairs),
        KeyPoint_convert=lambda keys: Array(k.pt for k in keys),
        estimateAffine2D=lambda *args, **kwargs: (
            Array(matrix),
            Array([1] * 7 + [0] if failure == "outliers" else [1] * 8),
        ),
    )
    monkeypatch.setitem(sys.modules, "cv2", cv)
    frame = SimpleNamespace(shape=(600, 1000))
    frame_features = []
    expected = (200, 200, 300, 300, 1.0) if failure is None else None
    if failure == "turn":
        expected = (300, 200, 350, 320, 1.0)
    for _ in range(2):
        result = match_features(
            frame, SimpleNamespace(shape=(100, 100)), 0.65, "color mask", frame_features
        )
        if expected is None:
            assert result is None
        else:
            assert result == pytest.approx(expected)
    if failure == "descriptors":
        assert calls == [None, None]
        assert not conversions
    else:
        assert calls == [None, "color mask", None]
        assert conversions == [(frame, cv.COLOR_BGR2GRAY)]
    assert match_features(None, SimpleNamespace(shape=(20, 20)), 0.65, "color mask") is None


@pytest.mark.parametrize("gap", [0.1, 0.6])
def test_manual_worker_rejects_background_and_unconfirmed_or_expired_candidate(
    monkeypatch, manual_appearance, gap
):
    import tools.camera_gui as gui

    clock = SimpleNamespace(now=10.0)
    patch = SimpleNamespace(std=lambda: 20)

    class Frame:
        shape = (1080, 1920, 3)

        def __init__(self, name):
            self.name = name

        def __getitem__(self, slices):
            return patch

    frames = [
        Frame(name) for name in ("background", "spike", "background", "return", "confirm", "clear")
    ]
    selected = Frame("selected")
    records, initializations, anchors = [], [], []
    tracker = SimpleNamespace(init=lambda frame, box: initializations.append(frame))
    background, target = (100, 100, 200, 180, 0.99), (1700, 900, 1800, 980, 0.95)
    session = CameraSession.__new__(CameraSession)
    session.collector = None
    session.collection_lock = threading.Lock()
    session.metrics = SessionMetrics()
    session.model_path, session.threshold, session.device = None, 0.65, "cpu"
    session.stop = threading.Event()
    session.errors, session.selections = queue.Queue(), queue.Queue(maxsize=1)
    session.results = queue.Queue(maxsize=1)
    session.selections.put((patch, background[:4], selected, clock.now))
    remaining = iter(zip((10.1, 10.2, 10.3, 13.0, 13.0 + gap, 13.1 + gap), frames, strict=True))

    def get(timeout):
        clock.now, frame = next(remaining)
        if frame.name == "clear":
            session.selections.put(None)
            session.stop.set()
        return clock.now, frame, frames.index(frame) + 1

    def search(frame, sample, threshold, region, **kwargs):
        assert sample is patch
        return target if frame.name in ("spike", "return", "confirm") else background

    def verify(frame, detection, signature):
        anchors.append(signature)
        return detection if detection is not None and detection[0] > 500 else None

    monkeypatch.setattr(gui, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(gui, "create_manual_tracker", lambda threshold, device: tracker)
    monkeypatch.setattr(
        gui,
        "track_motion",
        lambda before, frame, *args: target if frame.name == "confirm" else background,
    )
    monkeypatch.setattr(gui, "tracker_detection", lambda *args: background)
    monkeypatch.setattr(gui, "verify_appearance", verify)
    monkeypatch.setattr(gui, "match_region", search)
    monkeypatch.setattr(gui, "put_latest", lambda channel, record: records.append(record) or False)
    monkeypatch.setitem(
        sys.modules, "cv2", SimpleNamespace(COLOR_BGR2GRAY=6, cvtColor=lambda image, code: image)
    )
    session.frames = SimpleNamespace(get=get)
    session.process()
    assert session.errors.empty(), list(session.errors.queue)
    assert all(record[2] is None for record in records[:4])
    assert records[1][5] == records[3][5] == "재획득 확인 중"
    assert records[0][5] == records[2][5] == "재검색"
    assert all(anchor == "signature" for anchor in anchors)
    assert initializations == ([selected, frames[4]] if gap < MAX_AGE_S else [selected])
    assert records[4][2] == (target if gap < MAX_AGE_S else None)
    assert records[5][2] is None


@pytest.mark.parametrize("value,present", [(0, False), (128, True)])
def test_search_mask_handles_achromatic_histograms(monkeypatch, value, present):
    class Signature:
        def sum(self, axis):
            return SimpleNamespace(shape=(12, 4) if axis == 2 else (4,))

    def project(images, channels, histogram, ranges, scale):
        assert len(histogram.shape) == len(channels) <= 2
        return 255 if channels == [0, 1] or images[0] == 128 else 0

    monkeypatch.setitem(
        sys.modules,
        "cv2",
        SimpleNamespace(
            COLOR_BGR2HSV=40,
            THRESH_BINARY=0,
            cvtColor=lambda image, code: image,
            calcBackProject=project,
            threshold=lambda image, *args: (1, image > 1),
            bitwise_and=lambda hs, value: hs and value,
        ),
    )
    assert color_mask(value, Signature()) is present


def test_manual_worker_skips_search_when_target_colors_are_absent(monkeypatch, manual_appearance):
    import tools.camera_gui as gui

    class Frame:
        shape = (1080, 1920, 3)

        def __getitem__(self, slices):
            return "patch"

    session = CameraSession.__new__(CameraSession)
    session.collector = None
    session.collection_lock = threading.Lock()
    session.metrics = SessionMetrics()
    session.model_path, session.threshold, session.device = None, 0.65, "cpu"
    session.stop = threading.Event()
    session.errors, session.selections = queue.Queue(), queue.Queue(maxsize=1)
    session.results = queue.Queue(maxsize=1)
    session.selections.put(("template", (100, 100, 200, 180), Frame(), 10.0))

    def get(timeout):
        session.stop.set()
        return 10.1, Frame(), 1

    def unexpected(*args, **kwargs):
        raise AssertionError("background-only frame must not run broad appearance search")

    monkeypatch.setattr(gui, "time", SimpleNamespace(monotonic=lambda: 10.1))
    monkeypatch.setattr(gui, "create_manual_tracker", lambda threshold, device: None)
    monkeypatch.setattr(gui, "track_motion", lambda *args: None)
    monkeypatch.setattr(gui, "color_mask", lambda *args: SimpleNamespace(any=lambda: False))
    monkeypatch.setattr(gui, "match_region", unexpected)
    monkeypatch.setattr(gui, "match_features", unexpected)
    session.frames = SimpleNamespace(get=get)
    session.process()
    assert session.errors.empty(), list(session.errors.queue)
    record = session.results.get_nowait()
    assert record[2] is None and record[5] == "재검색"


@pytest.mark.parametrize("fps_accepted", [True, False])
@pytest.mark.parametrize(("resolution", "fps"), [((3840, 2160), 30), ((1920, 1080), 60)])
def test_camera_publishes_preview_without_waiting_for_worker(
    monkeypatch, fps_accepted, resolution, fps
):
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    session = CameraSession(0, None, 0.65, "cpu", resolution, capture_fps=fps)
    readings = iter([SimpleNamespace(name=f"frame-{i}", shape=(480, 640, 3)) for i in (1, 2, 3)])
    requests = []

    def read():
        frame = next(readings)
        if frame.name == "frame-3":
            session.stop.set()
        return True, frame

    cv = SimpleNamespace(
        CAP_AVFOUNDATION=1,
        CAP_ANY=0,
        CAP_PROP_FRAME_WIDTH=3,
        CAP_PROP_FRAME_HEIGHT=4,
        CAP_PROP_FPS=5,
        VideoCapture=lambda *args: SimpleNamespace(
            isOpened=lambda: True,
            set=lambda *args: requests.append(args) or fps_accepted,
            read=read,
            release=lambda: None,
        ),
    )
    monkeypatch.setitem(sys.modules, "cv2", cv)
    session.capture()  # No processing worker has even started.
    assert session.results.empty()
    assert session.previews.get_nowait()[1].name == "frame-3"
    assert session.frames.get_nowait()[1].name == "frame-3"
    assert session.errors.empty()
    assert requests == [(3, resolution[0]), (4, resolution[1]), (5, fps)]
    assert session.metrics.settings["requested_fps"] == fps
    assert all(
        (row["width"], row["height"]) == (640, 480) for row in session.metrics.frames.values()
    )
    summary = session.metrics.snapshot()
    assert summary["counts"]["capture"] == 3
    assert summary["counts"]["tracking_replaced"] == 2
    assert summary["counts"]["preview_replaced"] == 2
    assert summary["counts"].get("process", 0) == 0


def test_worker_records_stale_skips_and_completed_missing_observations(monkeypatch):
    import tools.camera_gui as gui

    now = [0.0]
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(gui, "create_manual_tracker", lambda *args: None)
    session = CameraSession.__new__(CameraSession)
    session.collector = None
    session.collection_lock = threading.Lock()
    session.metrics = SessionMetrics()
    session.model_path, session.device, session.threshold = None, "cpu", 0.65
    session.stop = threading.Event()
    session.results, session.selections, session.errors = (
        queue.Queue(),
        queue.Queue(),
        queue.Queue(),
    )
    frame = SimpleNamespace(shape=(100, 100, 3))
    pending = [(0.1, frame), (1.0, frame)]
    pending = [(at, img, session.metrics.capture(at, img.shape)) for at, img in pending]
    now[0] = 1.0

    def get(timeout):
        record = pending.pop(0)
        if not pending:
            session.stop.set()
        return record

    session.frames = SimpleNamespace(get=get)
    session.process()
    assert session.errors.empty(), list(session.errors.queue)
    assert session.metrics.snapshot()["counts"]["stale_input"] == 1
    assert session.metrics.snapshot()["counts"]["process"] == 1
    rows = session.metrics.report()["frames"]
    assert not rows[0]["processed"] and rows[0]["box"] is None
    assert rows[1]["processed"] and rows[1]["box"] is None


def test_preview_expires_old_or_mismatched_observations():
    old_result = (10.0, (480, 640), (20, 20, 40, 40, 0.9), 0.18)
    assert observation_for_preview(old_result, 10.1, (480, 640), 10.2) == old_result
    assert observation_for_preview(old_result, 10.1, (480, 640), 10.6) is None
    assert observation_for_preview(old_result, 10.1, (720, 1280), 10.2) is None
    assert observation_for_preview(old_result, 9.9, (480, 640), 10.2) is None
    assert observation_for_preview(None, 10.1, (480, 640), 10.2) is None


def test_manual_tracking_uses_frame_capture_time_for_motor_freshness(
    monkeypatch, manual_appearance
):
    from unittest.mock import MagicMock, Mock

    import tools.camera_gui as gui
    from tools.vision_motors import MotorProfile

    now = [10.0]
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    session = CameraSession(0, None, 0.65, "cpu", flip_vertical=True)
    profile = MotorProfile(tilt_direction=-1, tilt_rate=2, tilt_only=True)
    controller = profile.controller((247, 205), flip_vertical=True)
    session.pan_tilt = controller
    box = (15, 10, 35, 30, 0.9)
    frame, sample = MagicMock(shape=(100, 100, 3)), SimpleNamespace(std=lambda: 20)
    frame.__getitem__.return_value = sample
    monkeypatch.setitem(
        sys.modules, "cv2", SimpleNamespace(COLOR_BGR2GRAY=6, cvtColor=lambda image, code: image)
    )
    session.selections.put((sample, box[:4], frame, now[0]))
    monkeypatch.setattr(gui, "create_manual_tracker", lambda *args: None)
    monkeypatch.setattr(gui, "track_motion", Mock(side_effect=[box, box, box, None]))
    monkeypatch.setattr(gui, "color_mask", lambda *args: None)
    rows = iter([(10.01, 0.01), (10.06, 0.01), (10.11, 0.12), (10.26, 0.01)])
    commands = []

    def get(timeout):
        try:
            captured, age = next(rows)
        except StopIteration:
            session.stop.set()
            raise queue.Empty from None
        now[0] = captured + age
        return captured, frame, session.metrics.capture(captured, frame.shape)

    def publish(channel, result):
        commands.append((result[2], controller.snapshot()))
        return False

    session.frames = SimpleNamespace(get=get)
    monkeypatch.setattr(gui, "put_latest", publish)
    session.process()
    assert session.errors.empty(), list(session.errors.queue)
    assert [observed for observed, _ in commands] == [box, box, box, None]
    assert [command.state for _, command in commands] == ["HOLD", "TRACK", "HOLD", "HOLD"]
    assert commands[1][1].tilt_deg < commands[0][1].tilt_deg
    assert all(command.pan_deg == commands[0][1].pan_deg for _, command in commands)


def test_manual_loss_and_serial_dispatch_publish_in_lock_order(monkeypatch):
    from tools.pan_tilt import PanTiltController

    session = CameraSession.__new__(CameraSession)
    session.manual_target_lost = False
    controller = session.pan_tilt = PanTiltController.simulated()
    for captured in (0.0, 0.05):
        controller.update(captured, (100, 100), (20, 10, 40, 30))
    ready, hold_waiting = threading.Event(), threading.Event()
    original_hold = controller.hold

    def hold(**kwargs):
        hold_waiting.set()
        return original_hold(**kwargs)

    def lose_target():
        if ready.wait(2):
            session.lose_manual_target()

    def authorize(*_):
        ready.set()
        assert hold_waiting.wait(2)
        assert not session.manual_target_lost
        return True

    monkeypatch.setattr(controller, "hold", hold)
    worker = threading.Thread(target=lose_target)
    worker.start()
    try:
        assert controller.dispatch_tracking(authorize, lambda: not session.manual_target_lost)
    finally:
        worker.join(timeout=2)
    assert not worker.is_alive() and session.manual_target_lost
    assert controller.snapshot().state == "HOLD"
    assert not controller.dispatch_tracking(lambda *_: True, lambda: pytest.fail("sent after loss"))


def test_gui_rejects_late_results_after_clear_and_accepts_fresh_results(
    monkeypatch, camera_controls
):
    import tools.camera_gui as gui

    app = camera_controls
    app.result, app.selection_time, app.drag_start = None, 0.0, None
    app.root = SimpleNamespace(after=lambda *args: None)
    session = SimpleNamespace(
        model_path=None,
        collector=None,
        metrics=SessionMetrics(),
        errors=queue.Queue(),
        results=queue.Queue(maxsize=1),
        previews=queue.Queue(maxsize=1),
        selections=queue.Queue(maxsize=1),
        stop=threading.Event(),
    )
    app.session = session
    stopped = []
    app.motor_panel = SimpleNamespace(
        stop_tilt_tracking=lambda: stopped.append(True), poll=lambda: None
    )
    monkeypatch.setattr(gui.time, "monotonic", lambda: 10.0)
    monkeypatch.setitem(sys.modules, "cv2", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "PIL", SimpleNamespace(Image=None, ImageTk=None))
    app.clear()
    assert session.manual_displayed_at is None and stopped == [True]
    assert session.selections.get_nowait() is None
    monkeypatch.setattr(gui.time, "monotonic", lambda: 10.2)
    old_result = (9.9, (480, 640), (20, 20, 40, 40, 0.9), 0.02)
    session.results.put_nowait(old_result)
    app.poll()
    assert app.result is None
    fresh_result = (10.1, *old_result[1:])
    session.results.put_nowait(fresh_result)
    app.poll()
    assert app.result == fresh_result


def test_gui_saves_metadata_and_evaluates_complete_truth(monkeypatch, camera_controls, tmp_path):
    import tools.camera_gui as gui

    now = [0.0]
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    app = camera_controls
    app.metrics = SessionMetrics()
    app.metrics.capture(0.1, (100, 100))
    app.metrics.processed(1, 0.1, 0.11, 0.12, (10, 10, 30, 30, 0.9), "ViT")
    now[0] = 0.2
    app.metrics.finish()
    record_path, truth_path = tmp_path / "measurement.json", tmp_path / "truth.json"
    truth = {
        "schema_version": 1,
        "session_id": app.metrics.session_id,
        "frames": [{"frame_id": 1, "box": [10, 10, 30, 30]}],
    }
    truth_path.write_text(json.dumps(truth))
    errors, summaries = [], []
    dialogs = SimpleNamespace(
        asksaveasfilename=lambda **kwargs: str(record_path),
        askopenfilename=lambda **kwargs: str(truth_path),
    )
    messages = SimpleNamespace(
        showerror=lambda *a: errors.append(a), showinfo=lambda *a: summaries.append(a)
    )
    monkeypatch.setitem(
        sys.modules, "tkinter", SimpleNamespace(filedialog=dialogs, messagebox=messages)
    )
    app.save_metrics()
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["status"] == "completed" and record["frames"][0]["box"] == [10, 10, 30, 30]
    assert "frame" not in record["frames"][0]  # No image arrays are serialized.
    app.evaluate_metrics()

    assert not errors and "100.0%" in summaries[0][1]
    truth["frames"] = []
    truth_path.write_text(json.dumps(truth))
    app.evaluate_metrics()
    assert len(errors) == 1 and "모든 frame_id" in errors[0][1]
    dialogs.asksaveasfilename = lambda **kwargs: str(tmp_path)  # Unwritable as a file.
    app.save_metrics()
    assert len(errors) == 2 and errors[-1][0] == "측정 저장 실패"
    dialogs.asksaveasfilename = lambda **kwargs: ""
    app.save_metrics()
    assert len(errors) == 2
    app.session = object()
    dialogs.askopenfilename = lambda **kwargs: pytest.fail("Cannot evaluate a running session")
    app.evaluate_metrics()


def test_opt_in_collection_dialog_and_finish_on_exit(monkeypatch, camera_controls, tmp_path):
    import tools.camera_gui as gui

    app, dialogs, errors, finishes = camera_controls, [], [], []
    session = CameraSession.__new__(CameraSession)
    session.stop, session.collector = threading.Event(), None
    session.collection_lock = threading.Lock()
    session.metrics = SessionMetrics()
    session.metrics.capture(session.metrics.started + 0.01, (100, 100))
    session.alive = lambda: False
    session.serial_write_lock = threading.Lock()
    app.session = session

    def collector(path, metrics):
        path.mkdir()
        return SimpleNamespace(root=path, error=None)

    monkeypatch.setattr(gui, "FrameCollector", collector)
    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(
            filedialog=SimpleNamespace(askdirectory=lambda **kw: dialogs.pop()),
            messagebox=SimpleNamespace(showerror=lambda *a: errors.append(a)),
        ),
    )
    dialogs.append("")
    app.collect_frames()
    assert session.collector is None
    dialogs.append(str(tmp_path))
    app.collect_frames()
    assert app.collect_button.options["state"] == "disabled" and session.collector
    dialogs.append(str(tmp_path))
    app.collect_frames()
    assert len(errors) == 1  # The second start cannot replace existing data.
    app.root = SimpleNamespace(destroy=lambda: finishes.append(True))
    app.close()
    path = session.collector.root / "measurement.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["status"] == "completed" and record["session_id"] == session.metrics.session_id
    assert record["settings"]["collection_path"] == str(session.collector.root)
    assert session.stop.is_set() and finishes == [True]
    original = path.read_bytes()
    session.finish()
    assert path.read_bytes() == original
    app.collect_frames()  # A stopped session cannot reopen the dialog.


@pytest.mark.parametrize("failure", [False, True])
def test_import_video_without_camera_and_notify_after_worker(
    monkeypatch, camera_controls, tmp_path, failure
):
    import tools.camera_gui as gui
    import tools.video_frames as video_frames

    app, errors, notices, calls = camera_controls, [], [], []
    monkeypatch.setattr(gui, "list_cameras", lambda: [])
    monkeypatch.setattr(
        gui, "CameraSession", lambda *a: pytest.fail("Video import opens no camera")
    )
    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(
            filedialog=SimpleNamespace(
                askopenfilename=lambda **kwargs: "외부 영상.mp4",
                askdirectory=lambda **kwargs: str(tmp_path),
            ),
            messagebox=SimpleNamespace(
                showerror=lambda *a: errors.append(a), showinfo=lambda *a: notices.append(a)
            ),
        ),
    )

    def extract(video, output, *, cancel, recorded_flip_vertical):
        assert recorded_flip_vertical is None
        calls.append((video, output, cancel))
        if failure:
            raise ValueError("unsupported codec")
        return {"samples": [1, 2, 3]}

    monkeypatch.setattr(video_frames, "extract_video", extract)
    app.import_video()
    worker = app.video_thread
    worker.join(2)
    assert not worker.is_alive()
    app.start()  # Import stays exclusive until its completion is consumed on the UI thread.
    assert app.session is None and app.video_button.options["state"] == "disabled"
    app.finish_video_import()
    assert app.video_thread is None and app.video_button.options["state"] == "normal"
    assert calls[0][0] == "외부 영상.mp4" and calls[0][1].parent == tmp_path
    assert calls[0][2] is app.video_cancel
    assert bool(errors) == failure and bool(notices) != failure
    if not failure:
        assert "annotations.json" in notices[0][1] and "3장" in app.status.get()
    app.finish_video_import()  # Empty completion queue is harmless.


@pytest.mark.parametrize("cancel_at", ["video", "directory"])
def test_cancel_video_file_dialog_does_not_start_worker(monkeypatch, camera_controls, cancel_at):
    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(
            filedialog=SimpleNamespace(
                askopenfilename=lambda **kwargs: "" if cancel_at == "video" else "video.mp4",
                askdirectory=lambda **kwargs: "",
            )
        ),
    )
    camera_controls.import_video()
    assert camera_controls.video_thread is None


def test_close_cancels_video_and_waits_for_worker(camera_controls):
    app, callbacks, destroyed = camera_controls, [], []
    worker = SimpleNamespace(is_alive=lambda: True)
    app.video_thread = worker
    app.root = SimpleNamespace(
        after=lambda delay, callback: callbacks.append((delay, callback)),
        destroy=lambda: destroyed.append(True),
    )
    app.close()
    assert app.video_cancel.is_set() and callbacks == [(50, app.finish_close)] and not destroyed
    worker.is_alive = lambda: False
    callbacks[0][1]()
    assert destroyed == [True]


@pytest.mark.parametrize("box", [(0, 0, 20, 20), (950, 530, 970, 550), (1890, 1050, 1920, 1080)])
def test_native_crop_stays_in_frame_and_contains_target(box):
    x1, y1, x2, y2 = target_crop(box, (1080, 1920))
    assert 0 <= x1 <= box[0] < box[2] <= x2 <= 1920
    assert 0 <= y1 <= box[1] < box[3] <= y2 <= 1080
    assert (x2 - x1, y2 - y1) == (640, 640)
    assert target_crop((10, 10, 30, 30), (100, 120)) == (0, 0, 120, 100)


@pytest.mark.parametrize(("width", "height"), [(1920, 1080), (3840, 2160)])
def test_search_tiles_cover_camera_edges_and_overlap(width, height):
    tiles = search_tiles((height, width))
    for x in range(0, width, 80):
        for y in range(0, height, 80):
            assert any(x1 <= x < x2 and y1 <= y < y2 for x1, y1, x2, y2 in tiles)
    assert (width - 640, height - 640, width, height) in tiles
    assert all(x2 - x1 == 640 and y2 - y1 == 640 for x1, y1, x2, y2 in tiles)
    assert overlap(tiles[0], tiles[1]) > 0
    assert search_tiles((480, 640)) == [(0, 0, 640, 480)]


def test_detection_coordinates_return_to_original_pixels():
    region = (1000, 300, 1640, 940)
    assert restore_detection((10, 20, 30, 40, 0.8), region, (640, 640)) == (
        1010,
        320,
        1030,
        340,
        0.8,
    )
    assert restore_detection((10, 20, 30, 40, 0.8), region, (320, 320)) == (
        1020,
        340,
        1060,
        380,
        0.8,
    )
    assert restore_detection(None, region, (640, 640)) is None


@pytest.mark.parametrize("flipped", [False, True])
def test_4k_manual_crop_recovers_native_pixels_near_frame_edge(flipped):
    cv = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    from tools.camera_gui import source_box

    frame = np.zeros((2160, 3840, 3), dtype=np.uint8)
    patch = np.random.default_rng(173).integers(20, 235, (20, 24), dtype=np.uint8)
    box = (3772, 2106, 3796, 2126)
    left, top, right, bottom = box
    frame[top:bottom, left:right] = patch[:, :, None]
    if flipped:
        frame, patch = cv.flip(frame, 0), cv.flip(patch, 0)
    region = target_crop(source_box(box, 2160, flipped), frame.shape)
    detected = match_region(frame, patch, 0.9, region, fast=True)
    assert detected and source_box(detected, 2160, flipped)[:4] == box


def test_region_matching_preserves_far_crop_pixels_and_maps_broad_search(monkeypatch):
    import tools.camera_gui as gui

    class Image:
        def __init__(self, shape):
            self.shape = shape

        def __getitem__(self, slices):
            y, x = slices
            return Image((y.stop - y.start, x.stop - x.start, 3))

    resizes, searches = [], []

    def resize(image, size, interpolation):
        resizes.append(size)
        return Image((size[1], size[0]))

    monkeypatch.setitem(
        sys.modules,
        "cv2",
        SimpleNamespace(
            COLOR_BGR2GRAY=6,
            INTER_AREA=3,
            cvtColor=lambda image, code: Image(image.shape[:2]),
            resize=resize,
        ),
    )

    def match(gray, template, threshold):
        searches.append((gray.shape, template.shape))
        return (10, 20, 30, 40, 0.8)

    monkeypatch.setattr(gui, "match_template", match)
    frame, template = Image((1080, 1920, 3)), Image((80, 100))
    assert match_region(frame, template, 0.65, (1000, 300, 1640, 940)) == (
        1010,
        320,
        1030,
        340,
        0.8,
    )
    assert searches == [((640, 640), (80, 100))]
    assert not resizes
    assert match_region(frame, template, 0.65, (0, 0, 1920, 1080)) == (20, 40, 60, 80, 0.8)
    assert searches[-1] == ((540, 960), (40, 50))


@pytest.mark.parametrize("device", ["cuda", "mps"])
def test_yolo_unavailable_gpu_stops_before_model_loading(monkeypatch, device):
    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(
            cuda=SimpleNamespace(is_available=lambda: False),
            backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False)),
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "ultralytics",
        SimpleNamespace(YOLO=lambda path: pytest.fail("Unavailable GPU must not load the model")),
    )
    session = CameraSession.__new__(CameraSession)
    session.model_path, session.device = "trusted-local.pt", device
    session.serial_write_lock = threading.Lock()
    session.metrics, session.errors, session.stop = (
        SessionMetrics(),
        queue.Queue(),
        threading.Event(),
    )
    session.process()
    assert session.stop.is_set()
    assert device.upper() in session.errors.get_nowait()
    assert session.metrics.error and device.upper() in session.metrics.error


@pytest.mark.parametrize(
    ("device", "coreml_failure", "fallback"),
    [
        ("mps", None, None),
        ("cpu", None, None),
        ("cuda", None, None),
        ("coreml", None, None),
        ("coreml", "load", "mps"),
        ("coreml", "predict", "mps"),
        ("coreml", "predict", None),
    ],
)
@pytest.mark.parametrize(("height", "width"), [(1080, 1920), (2160, 3840)])
def test_yolo_switches_to_native_crop_and_keeps_camera_coordinates(
    monkeypatch, device, coreml_failure, fallback, height, width
):
    monkeypatch.setattr("tools.camera_gui.yolo_appearance", lambda *_: None)
    captured = 10.0
    monkeypatch.setattr("tools.camera_gui.time.monotonic", lambda: captured)

    class Frame:
        def __init__(self, shape, offset=(0, 0)):
            self.shape, self.offset = shape, offset

        def __getitem__(self, slices):
            y, x = slices
            return Frame((y.stop - y.start, x.stop - x.start, 3), (x.start, y.start))

    calls = []

    def predict(crop, **kwargs):
        assert kwargs["device"] == ("0" if device == "cuda" else fallback or device)
        calls.append(crop.shape[:2])
        x, y = crop.offset
        coords = [[width - 40 - x, height - 40 - y, width - 20 - x, height - 20 - y]]

        def tensor(values):
            return SimpleNamespace(cpu=lambda: SimpleNamespace(tolist=lambda: values))

        return [SimpleNamespace(boxes=SimpleNamespace(xyxy=tensor(coords), conf=tensor([0.9])))]

    detector = SimpleNamespace(task="detect", names={0: "drone"}, predict=predict)

    def pytorch_detector(path):
        assert device != "coreml" or fallback is not None
        return detector

    def fail_coreml(*args, **kwargs):
        raise RuntimeError("Core ML runtime unavailable")

    def coreml_detector(path):
        if coreml_failure == "load":
            fail_coreml()
        if coreml_failure == "predict":
            return SimpleNamespace(task="detect", names={0: "drone"}, predict=fail_coreml)
        return detector

    monkeypatch.setattr("tools.coreml_detector.CoreMLDetector", coreml_detector)
    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(
            cuda=SimpleNamespace(is_available=lambda: True),
            backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: True)),
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "ultralytics",
        SimpleNamespace(YOLO=pytorch_detector),
    )
    session = CameraSession.__new__(CameraSession)
    session.collector = None
    session.collection_lock = threading.Lock()
    session.metrics = SessionMetrics()
    session.model_path, session.threshold, session.device = "trusted-local.pt", 0.25, device
    session.coreml_fallback_device = fallback
    session.background_appearances = ()
    session.serial_write_lock = threading.Lock()
    session.stop = threading.Event()
    session.errors, session.selections = queue.Queue(), queue.Queue(maxsize=1)
    session.results = queue.Queue(maxsize=1)
    count = 0

    def get(timeout):
        nonlocal captured, count
        count += 1
        captured += 1 / 30
        if count == 4:
            session.stop.set()
        return captured, Frame((height, width, 3)), count

    session.frames = SimpleNamespace(get=get)
    session.process()
    if coreml_failure and fallback is None:
        assert "Core ML runtime unavailable" in session.errors.get_nowait()
        assert session.stop.is_set() and calls == []
        return
    assert session.errors.empty(), list(session.errors.queue)
    if fallback:
        assert session.metrics.settings["device"] == fallback
        assert session.metrics.settings["coreml_fallback"] == "Core ML runtime unavailable"
    assert calls == [(height, width)] + [(640, 640)] * 3
    result = session.results.get_nowait()
    assert result[1] == (height, width)
    assert result[2] == (width - 40, height - 40, width - 20, height - 20, 0.9)
    assert result[4] == (width - 640, height - 640, width, height)


@pytest.fixture
def run_yolo_frames(monkeypatch):
    import tools.camera_gui as gui

    clock, records = SimpleNamespace(now=10.0), []
    monkeypatch.setattr(gui, "yolo_appearance", lambda *_: None)

    class Frame:
        def __init__(self, shape, boxes, offset=(0, 0)):
            self.shape, self.boxes, self.offset = shape, boxes, offset

        def __getitem__(self, slices):
            y, x = slices
            return Frame((y.stop - y.start, x.stop - x.start, 3), self.boxes, (x.start, y.start))

    def run(
        rows,
        *,
        video=False,
        device="cpu",
        threshold=0.25,
        commands=None,
        while_predicting=None,
        summary=None,
        flip_vertical=False,
        controller=None,
        establish=False,
        detections_in_region=None,
        background_appearances=(),
        designations=None,
        manual_locks=None,
        selection_age=0.0,
    ):
        clock.now = 10.0
        records.clear()
        lead_in = 0
        if establish:
            # Establish the first target before the samples checked by loss and control tests.
            observed, boxes, *options = rows[0]
            shape = options[1] if len(options) > 1 else (100, 100, 3)
            lead_in = 2
            delay = 0.001 if video else 0
            rows = [
                (observed, boxes, delay, shape),
                (observed + 0.025, boxes, delay, shape),
                *((at + 0.05, *rest) for at, *rest in rows),
            ]
        # Drive the real session wiring with fake frames and no capture worker.
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", lambda self: None)
            session = CameraSession(
                0,
                "trusted-local.pt" if designations is None else None,
                threshold,
                device,
                video_path="mock.mp4" if video else None,
                flip_vertical=flip_vertical,
                background_appearances=background_appearances,
                manual_detector_path="trusted-local.pt" if designations is not None else None,
            )
        if controller is not None:
            session.pan_tilt = controller
        index, delay = 0, 0.0
        predicting, resume = threading.Event(), threading.Event()

        def get(timeout):
            nonlocal index, delay
            row = rows[index]
            observed, boxes = row[:2]
            delay = row[2] if len(row) > 2 else 0.0
            shape = row[3] if len(row) > 3 else (100, 100, 3)
            captured = clock.now if video else 10.0 + observed
            clock.now = max(clock.now, captured)
            if len(row) > 4:
                clock.now += row[4]  # Age this input before inference.
            session.video_timestamp, session.video_progress = observed, (observed, index + 1)
            frame_id = session.metrics.capture(
                captured, shape, **({"video_time_s": observed} if video else {})
            )
            frame = Frame(shape, boxes)
            if designations is not None and index in designations:
                selection = designations[index]
                session.requested_box = selection
                session.selections.put(
                    None
                    if selection is None
                    else ("template", selection, frame, captured - selection_age)
                )
            index += 1
            if index == len(rows):
                session.stop.set()
            return captured, frame, frame_id

        def predict(frame, **kwargs):
            assert kwargs["device"] == ("0" if device == "cuda" else device)
            if while_predicting is not None and index == lead_in + 3:
                predicting.set()
                assert resume.wait(3), "Timed out waiting for the mock output check"
            clock.now += delay
            x, y = frame.offset
            boxes = detections_in_region(frame) if detections_in_region else frame.boxes
            boxes = [box for box in boxes if box[4] > kwargs["conf"]]
            coords = [[b[0] - x, b[1] - y, b[2] - x, b[3] - y] for b in boxes]

            def tensor(values):
                return SimpleNamespace(cpu=lambda: SimpleNamespace(tolist=lambda: values))

            return [
                SimpleNamespace(
                    boxes=SimpleNamespace(xyxy=tensor(coords), conf=tensor([b[4] for b in boxes]))
                )
            ]

        monkeypatch.setitem(
            sys.modules,
            "ultralytics",
            SimpleNamespace(
                YOLO=lambda _: SimpleNamespace(task="detect", names={0: "drone"}, predict=predict)
            ),
        )
        session.frames = SimpleNamespace(get=get)

        def publish(channel, item):
            if index > lead_in:
                records.append(item)
                if manual_locks is not None:
                    manual_locks.append(session.manual_target_lost)
                if commands is not None:
                    commands.append(session.pan_tilt.transport.latest)
            return False

        monkeypatch.setattr(gui, "put_latest", publish)
        if while_predicting is None:
            session.process()
        else:
            worker = threading.Thread(target=session.process, daemon=True)
            worker.start()
            try:
                assert predicting.wait(3), "Worker did not reach the blocked inference"
                while_predicting(session, clock)
            finally:
                resume.set()
                worker.join(timeout=3)
            assert not worker.is_alive()
        assert session.errors.empty(), list(session.errors.queue)
        report = session.metrics.report()
        if summary is not None:
            summary.update(report["performance"])
        return list(records), report["frames"][lead_in:]

    monkeypatch.setattr(gui.time, "monotonic", lambda: clock.now)
    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(
            cuda=SimpleNamespace(is_available=lambda: True),
            backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: True)),
        ),
    )
    return run


def test_drag_uses_yolo_only_for_designated_drone_and_keeps_loss_latched(
    monkeypatch, run_yolo_frames
):
    import tools.camera_gui as gui

    first = (10, 12, 32, 38, 0.72)
    other = (63, 64, 87, 92, 0.97)
    returned = (67, 16, 89, 42, 0.71)
    empty = []
    rows = [
        (0, [other]),
        (0.05, [first, other]),
        (0.10, [first, other]),
        (0.15, [first, other]),
        (0.20, empty),
        (2.6, [other]),
        (2.65, [other]),
        (2.70, [other]),
        (2.75, [returned, other]),
        (2.80, [returned, other]),
        (2.85, [returned, other]),
        (2.90, [returned, other]),
        (2.95, [other]),
        (3, [other]),
        (3.05, [other]),
        (3.10, [other]),
        (3.15, [other], 0, (200, 200, 3)),
    ]
    seen = []

    def in_region(frame):
        seen.append(frame.boxes)
        return frame.boxes

    monkeypatch.setattr(gui, "drone_shape", lambda *_: None)
    monkeypatch.setattr(gui, "color_signature", lambda _patch: "colors")
    monkeypatch.setattr(gui, "verify_appearance", lambda _f, box, _s: box)
    monkeypatch.setattr(gui, "yolo_appearance", lambda *_: "reference")
    monkeypatch.setattr(gui, "same_yolo_appearance", lambda _f, box, _s, **_kw: box == returned)
    locks = []
    records, frames = run_yolo_frames(
        rows,
        designations={1: first[:4], 11: None, 13: other[:4]},
        detections_in_region=in_region,
        manual_locks=locks,
    )
    assert [r[2] for r in records] == [
        None,
        None,
        None,
        first,
        None,
        None,
        None,
        None,
        None,
        None,
        returned,
        None,
        None,
        None,
        None,
        other,
        None,
    ]
    assert [records[i][5] for i in (0, 11, 12, 16)] == ["지정 대기"] * 4
    assert frames[0].get("yolo") is None and len(seen) < len(rows)
    assert locks[3] is False and all(locks[4:13]) and locks[15] is False and locks[16]


def test_manual_detector_uses_selected_weights_coreml_and_keeps_drag_controls(
    monkeypatch, camera_controls, tmp_path
):
    from unittest.mock import Mock

    import tools.camera_gui as gui

    app = camera_controls
    camera = {"id": "usb", "name": "external", "index": 0}
    app.cameras["camera"] = camera
    app.camera.set("camera")
    weights = tmp_path / "drone.pt"
    weights.touch()
    app.model.set(str(weights))
    app.device.set("mps")
    start = Mock(return_value=SimpleNamespace(metrics=SessionMetrics()))
    backgrounds = Mock(return_value=("reference",))
    monkeypatch.setattr(gui, "coreml_ready", lambda _: True)
    monkeypatch.setattr(gui, "CameraSession", start)
    monkeypatch.setattr(gui, "camera_backgrounds", backgrounds)
    monkeypatch.setitem(sys.modules, "tkinter", SimpleNamespace(messagebox=None))
    app.model_changed()
    app.start_selected()
    assert start.call_args.args[:4] == (camera, None, 0.25, "coreml")
    assert start.call_args.kwargs["manual_detector_path"] == str(weights)
    assert start.call_args.kwargs["coreml_fallback_device"] == "mps"
    assert start.call_args.kwargs["background_appearances"] == ("reference",)
    assert app.clear_button.options["state"] == "normal"
    backgrounds.assert_called_once_with(camera, str(weights), False)


def test_designated_drone_rejects_ambiguous_reentry_and_accepts_nested_boxes():
    import tools.camera_gui as gui

    cv = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    patch = np.random.default_rng(12).integers(0, 255, (32, 32, 3), np.uint8)
    frame = np.zeros((80, 180, 3), np.uint8)
    a, b, c = ((x, 20, x + 32, 52, 0.8) for x in (10, 70, 120))
    for x1, y1, x2, y2, _ in (a, b, c):
        frame[y1:y2, x1:x2] = patch
    yolo = gui.DesignatedDrone(frame, a[:4])
    nested = (9, 19, 43, 53, 0.95)
    shifted = (12, 21, 44, 53, 0.85)
    whole, crop = (0, 0, 180, 80), (5, 5, 110, 75)
    assert yolo.select_from_views({a: [whole], nested: [crop], c: [whole]}, a[:4], None, frame) == a
    assert yolo.select_from_views({a: [whole], shifted: [crop]}, a[:4], None, frame) == a
    assert yolo.select_from_views({a: [whole], shifted: [whole]}, a[:4], None, frame) is None
    assert yolo.select_from_views({a: [whole], nested: [whole]}, a[:4], None, frame) is None
    yolo.remember(a, frame.shape, gui.yolo_appearance(frame, a))
    yolo.lose()
    assert yolo.select_from_views({b: [whole], c: [whole]}, None, None, frame) is None
    assert yolo.ambiguous
    assert yolo.select_from_views({b: [whole]}, None, None, frame) == b
    assert yolo.select_from_views({b: [whole], c: [crop]}, None, b[:4], frame) is None
    assert yolo.ambiguous
    frame[20:52, 70:102] = cv.cvtColor(patch, cv.COLOR_BGR2HSV)
    frame[20:52, 70:102, 1:] = 0
    assert yolo.select_from_views({b: [whole]}, None, None, frame) is None


@pytest.mark.parametrize("return_time", [0.25, 2.5])
def test_designated_small_drone_can_return_in_a_different_native_tile(
    monkeypatch, run_yolo_frames, return_time
):
    import tools.camera_gui as gui

    shape = (1080, 1920, 3)
    first, returned = (170, 110, 196, 132, 0.75), (1670, 900, 1696, 922, 0.72)
    rows = [(i * 0.04, [first], 0, shape) for i in range(3)]
    rows.append((0.12, [], 0, shape))
    rows.extend((return_time + i * 0.04, [returned], 0, shape) for i in range(30))

    def in_tile(frame):
        x, y = frame.offset
        h, w = frame.shape[:2]
        return [
            b
            for b in frame.boxes
            if frame.shape[:2] != shape[:2] and x < b[0] < b[2] < x + w and y < b[1] < b[3] < y + h
        ]

    monkeypatch.setattr(gui, "drone_shape", lambda *_: None)
    monkeypatch.setattr(gui, "color_signature", lambda _: "colors")
    monkeypatch.setattr(gui, "verify_appearance", lambda _f, b, _s: b)
    monkeypatch.setattr(gui, "yolo_appearance", lambda *_: "reference")
    monkeypatch.setattr(gui, "same_yolo_appearance", lambda _f, b, _s: b == returned)
    locks = []
    records, _ = run_yolo_frames(
        rows, designations={0: first[:4]}, detections_in_region=in_tile, manual_locks=locks
    )
    assert records[2][2] == first and records[-1][2] == returned
    assert any(row[5] == "재획득" for row in records[4:]) and all(locks[3:])


@pytest.mark.parametrize("views", ["both", "crop-shows-both", "separate", "whole-shows-both"])
def test_lookalike_appearing_during_confirmation_blocks_reacquisition(
    monkeypatch, run_yolo_frames, views
):
    import tools.camera_gui as gui

    a, b = (8, 10, 32, 36, 0.70), (64, 61, 90, 87, 0.98)
    shape = (1080, 1920, 3)
    scenes = [[a], [a], [a], [], [b], [a, b], [a, b], [a], [a], [a]]

    def in_view(frame):
        if len(frame.boxes) != 2 or views == "both":
            return frame.boxes
        if frame.shape[:2] == shape[:2]:
            return [a, b] if views == "whole-shows-both" else [b]
        return [a] if views == "separate" else [b] if views == "whole-shows-both" else [a, b]

    monkeypatch.setattr(gui, "drone_shape", lambda *_: None)
    monkeypatch.setattr(gui, "color_signature", lambda _: "colors")
    monkeypatch.setattr(gui, "verify_appearance", lambda _f, box, _s: box)
    monkeypatch.setattr(gui, "yolo_appearance", lambda *_: "same")
    monkeypatch.setattr(gui, "same_yolo_appearance", lambda *_: True)
    locks = []
    rows, _ = run_yolo_frames(
        [(i * 0.04, boxes, 0, shape) for i, boxes in enumerate(scenes)],
        designations={0: a[:4]},
        detections_in_region=in_view,
        manual_locks=locks,
    )
    assert [row[2] for row in rows] == [None, None, a, None, None, None, None, None, None, a]
    assert all(locks[3:])


@pytest.mark.parametrize("lead_frames", [1, 4], ids=["confirming", "already-tracking"])
@pytest.mark.parametrize(
    ("whole_view", "crop_view"),
    [
        ("both", "lookalike"),
        ("original", "lookalike"),
        ("both", "middle"),
        ("middle", "both"),
        ("close pair", "middle"),
        ("middle", "close pair"),
        ("original", "middle"),
        ("nested pair", "middle"),
        ("repeat", "empty"),
        ("empty", "repeat"),
    ],
)
def test_crossing_small_drones_hold_manual_motor_until_redrawn(
    monkeypatch, run_yolo_frames, whole_view, crop_view, lead_frames
):
    import tools.camera_gui as gui

    shape = (1080, 1920, 3)
    first = (300, 300, 340, 340, 0.82)
    original = (300, 291, 340, 331, 0.78)
    lookalike = (300, 309, 340, 349, 0.93)
    crossing, redraw = lead_frames, lead_frames + 5
    scenes = [[first]] * lead_frames + [[original, lookalike]] + [[original]] * 9
    candidates = {
        "original": [original],
        "lookalike": [lookalike],
        "both": [original, lookalike],
        "middle": [first],
        "close pair": [original, first],
        "nested pair": [first, (299, 299, 341, 341, 0.90)],
        "repeat": [first, first],
        "empty": [],
    }

    def in_view(frame):
        if len(frame.boxes) != 2:
            return frame.boxes
        return candidates[whole_view if frame.shape[:2] == shape[:2] else crop_view]

    monkeypatch.setattr(gui, "drone_shape", lambda *_: None)
    monkeypatch.setattr(gui, "color_signature", lambda _: "matching colors")
    monkeypatch.setattr(gui, "verify_appearance", lambda _f, box, _s: box)
    monkeypatch.setattr(gui, "yolo_appearance", lambda *_: "same")
    monkeypatch.setattr(gui, "same_yolo_appearance", lambda *_: True)
    controller = gui.PanTiltController.simulated()
    controller.track_pan = False
    commands, locks = [], []
    rows, _ = run_yolo_frames(
        [(i * 0.04, boxes, 0, shape) for i, boxes in enumerate(scenes)],
        designations={0: first[:4], redraw: original[:4]},
        detections_in_region=in_view,
        controller=controller,
        commands=commands,
        manual_locks=locks,
    )
    before = commands[crossing - 1]
    assert before.state == ("TRACK" if lead_frames == 4 else "HOLD")
    assert rows[crossing][2] is None and all(locks[crossing:redraw])
    assert rows[redraw - 2][2] == rows[redraw - 1][2] == original
    assert all(
        cmd.state == "HOLD" and cmd.tilt_deg == before.tilt_deg for cmd in commands[crossing:redraw]
    )
    assert rows[redraw + 3][2] == original
    assert not locks[redraw + 3] and commands[redraw + 3].state == "TRACK"


def test_designated_yolo_discards_expired_drag_and_inflight_clear(monkeypatch, run_yolo_frames):
    import tools.camera_gui as gui

    box = (10, 12, 32, 38, 0.82)
    rows = [(i / 20, [box]) for i in range(5)]
    records, _ = run_yolo_frames(
        rows,
        designations={0: box[:4]},
        selection_age=0.6,
        detections_in_region=lambda _: pytest.fail("Expired drag ran inference"),
    )
    assert all(record[5] == "지정 대기" for record in records)

    def clear(session, _clock):
        assert session.model_path is None and session.pan_tilt is None
        assert session.metrics.settings["mode"] == "manual"
        session.requested_box = None
        session.manual_target_lost = True
        session.selections.put(None)

    monkeypatch.setattr(gui, "drone_shape", lambda *_: None)
    monkeypatch.setattr(gui, "color_signature", lambda _: "colors")
    monkeypatch.setattr(gui, "verify_appearance", lambda _f, b, _s: b)
    records, _ = run_yolo_frames(rows, designations={0: box[:4]}, while_predicting=clear)
    assert all(record[2] is None for record in records)
    assert all(record[5] == "지정 대기" for record in records[2:])


def test_yolo_does_not_anchor_a_one_frame_startup_detection(run_yolo_frames):
    noise, drone = (50, 50, 70, 70, 0.9), (1200, 900, 1360, 1030, 0.8)
    shape = (1080, 1920, 3)
    commands = []
    records, _ = run_yolo_frames(
        [(0.04 * i, boxes, 0, shape) for i, boxes in enumerate([[noise], []] + [[drone]] * 16)],
        commands=commands,
    )

    assert records[0][2] is None and records[1][2] is None
    confirmed_at = next(i for i, row in enumerate(records) if row[2] is not None)
    assert confirmed_at >= 4
    assert all(row[2] in (None, drone) for row in records)
    assert all(command.state == "HOLD" for command in commands[:confirmed_at])


def test_known_background_never_confirms_or_keeps_motor_tracking(monkeypatch, run_yolo_frames):
    background = (60, 60, 90, 90, 0.99)
    drone = (12, 61, 39, 89, 0.63)
    reference = object()
    commands, summary = [], {}

    def make_matcher(appearances):
        assert appearances == (reference,)
        return lambda _frame, box: box == background

    monkeypatch.setattr("tools.camera_gui.yolo_background_matcher", make_matcher)
    boxes = [[background]] * 4 + [[background, drone]] * 5 + [[background]] * 2
    records, _ = run_yolo_frames(
        [(index * 0.05, frame_boxes) for index, frame_boxes in enumerate(boxes)],
        commands=commands,
        summary=summary,
        background_appearances=(reference,),
    )

    assert all(row[2] is None for row in records[:4])
    assert all(row[2] == drone for row in records[6:9])
    assert all(row[2] is None for row in records[9:])
    assert commands[0].state == commands[-2].state == "HOLD"
    assert summary["counts"]["background_rejected"] == len(boxes)


@pytest.mark.parametrize("reacquiring", [False, True])
def test_yolo_confirms_drone_visible_only_in_whole_frame(run_yolo_frames, reacquiring):
    drone, shape = (1500, 800, 1666, 900, 0.9), (1080, 1920, 3)
    boxes = [[drone], [], [drone], [drone], [drone]] if reacquiring else [[drone]] * 3
    commands = []
    records, _ = run_yolo_frames(
        [(0.04 * i, found, 0, shape) for i, found in enumerate(boxes)],
        detections_in_region=lambda frame: frame.boxes if frame.shape == shape else [],
        commands=commands,
        establish=reacquiring,
    )

    assert [row[2] for row in records[-3:]] == [None, None, drone]
    assert [command.state for command in commands[-3:-1]] == ["HOLD", "HOLD"]
    assert records[-1][5] == ("재획득" if reacquiring else "YOLO")


def test_yolo_checks_alternate_region_on_the_same_fresh_frame(run_yolo_frames):
    drone, shape = (1500, 800, 1666, 900, 0.9), (1080, 1920, 3)
    shifted = (1506, 803, 1672, 903, 0.88)

    def model_in_region(frame):
        visible_in_whole = frame.boxes == [drone]
        return frame.boxes if (frame.shape == shape) == visible_in_whole else []

    records, _ = run_yolo_frames(
        [(0, [drone], 0, shape), (0.04, [shifted], 0, shape), (0.08, [drone], 0, shape)],
        detections_in_region=model_in_region,
    )

    assert [row[2] for row in records] == [None, None, drone]
    assert records[1][4] == target_crop(drone, shape)
    assert records[2][4] == (0, 0, 1920, 1080)


@pytest.mark.parametrize("drone", [(80, 95, 121, 125, 0.9), (136, 135, 276, 225, 0.9)])
def test_yolo_checks_whole_frame_after_first_empty_recovery_crop(
    run_yolo_frames, monkeypatch, drone
):
    shape = (720, 1280, 3)
    monkeypatch.setattr("tools.camera_gui.yolo_appearance", lambda *_: "drone")
    monkeypatch.setattr("tools.camera_gui.same_yolo_appearance", lambda *_: True)
    boxes = [[drone], [], []] + [[drone]] * 3
    commands = []
    records, _ = run_yolo_frames(
        [(0.05 * i, found, 0, shape) for i, found in enumerate(boxes)],
        detections_in_region=lambda frame: frame.boxes if frame.shape == shape else [],
        establish=True,
        commands=commands,
    )

    assert records[3][4:] == ((0, 0, 1280, 720), "재획득 확인 중 (1/3)")
    assert [row[2] for row in records] == [drone, None, None, None, None, drone]
    assert all(command.state == "HOLD" for command in commands[1:5])


def test_yolo_does_not_confirm_other_appearance_after_wide_recovery(run_yolo_frames, monkeypatch):
    shape = (720, 1280, 3)
    drone, other = (80, 95, 121, 125, 0.9), (82, 95, 123, 125, 0.96)
    monkeypatch.setattr("tools.camera_gui.yolo_appearance", lambda *_: "drone")
    monkeypatch.setattr("tools.camera_gui.same_yolo_appearance", lambda _f, box, _r: box == drone)
    boxes = [[drone], [], [], [drone], [other], [other], [other], []]
    commands = []

    def model_in_region(frame):
        visible_in_whole = frame.boxes == [drone]
        return frame.boxes if (frame.shape == shape) == visible_in_whole else []

    records, _ = run_yolo_frames(
        [(0.05 * i, found, 0, shape) for i, found in enumerate(boxes)],
        detections_in_region=model_in_region,
        establish=True,
        commands=commands,
    )

    assert records[3][5] == "재획득 확인 중 (1/3)"
    assert all(record[2] is None for record in records[1:])
    assert all(command.state == "HOLD" for command in commands[1:])


def test_yolo_checks_whole_frame_when_small_tracked_drone_disappears_from_crop(
    run_yolo_frames, monkeypatch
):
    drone, shape = (605, 580, 645, 610, 0.9), (720, 1280, 3)
    moved = (608, 584, 648, 614, 0.88)
    distant = (1010, 615, 1050, 645, 0.95)
    attempts = []
    monkeypatch.setattr("tools.camera_gui.yolo_appearance", lambda *_: "drone")
    monkeypatch.setattr("tools.camera_gui.same_yolo_appearance", lambda _f, box, _ref: box == moved)

    def model_in_region(frame):
        whole = frame.shape == shape
        attempts.append((frame.boxes, whole))
        return frame.boxes if whole or frame.boxes == [drone] else []

    records, _ = run_yolo_frames(
        [(0.05 * i, boxes, 0, shape) for i, boxes in enumerate([[drone], [moved], [distant]])],
        establish=True,
        detections_in_region=model_in_region,
    )

    assert [row[2] for row in records] == [drone, moved, None]
    assert attempts[-4:] == [
        ([moved], False),
        ([moved], True),
        ([distant], False),
        ([distant], True),
    ]


def test_yolo_rejects_different_background_at_missing_drones_position(run_yolo_frames, monkeypatch):
    shape = (720, 1280, 3)
    drone = (410, 340, 450, 370, 0.9)
    background = (*drone[:4], 0.99)
    monkeypatch.setattr(
        "tools.camera_gui.yolo_appearance",
        lambda _f, box: "background" if box == background else "drone",
    )
    monkeypatch.setattr(
        "tools.camera_gui.same_yolo_appearance",
        lambda _f, box, ref: ref == "drone" and box == drone,
    )
    commands = []
    records, _ = run_yolo_frames(
        [
            (0.05 * i, [box], 0, shape)
            for i, box in enumerate([drone, background, drone, drone, drone])
        ],
        establish=True,
        commands=commands,
        detections_in_region=lambda frame: []
        if frame.shape != shape and frame.boxes == [background]
        else frame.boxes,
    )
    assert [row[2] for row in records] == [drone, None, None, None, drone]
    assert all(command.state == "HOLD" for command in commands[1:4])


def test_yolo_uses_native_crop_for_ordinary_reacquisition_with_competing_wide_boxes(
    run_yolo_frames, monkeypatch
):
    shape = (720, 1280, 3)
    drone, moved = (410, 340, 450, 370, 0.9), (425, 340, 465, 370, 0.88)
    background = (*drone[:4], 0.99)
    monkeypatch.setattr("tools.camera_gui.yolo_appearance", lambda *_: "drone")
    monkeypatch.setattr(
        "tools.camera_gui.same_yolo_appearance", lambda _f, box, _ref: box != background
    )
    sequence = [[drone], [], [drone], [moved, background], [moved, background]]
    records, _ = run_yolo_frames(
        [(0.05 * i, boxes, 0, shape) for i, boxes in enumerate(sequence)],
        establish=True,
        detections_in_region=lambda frame: [moved]
        if frame.shape != shape and len(frame.boxes) == 2
        else frame.boxes,
    )
    assert [row[2] for row in records] == [drone, None, None, None, moved]


def test_yolo_alternates_nearby_and_wide_search_after_small_drone_loss(run_yolo_frames):
    shape = (720, 1280, 3)
    drone = (605, 580, 645, 610, 0.9)
    local = target_crop(drone, shape)
    observations, _ = run_yolo_frames(
        [(0.05 * i, boxes, 0, shape) for i, boxes in enumerate([[drone]] + [[]] * 6)],
        establish=True,
    )
    regions = [row[4] for row in observations]
    assert regions[2:6] == [(0, 0, 1280, 720), local, search_tiles(shape)[0], local]


def test_yolo_holds_when_only_a_weakly_overlapping_crop_looks_like_the_drone(
    run_yolo_frames, monkeypatch
):
    shape = (720, 1280, 3)
    drone, other = (410, 340, 450, 370, 0.9), (438, 340, 478, 370, 0.88)
    monkeypatch.setattr("tools.camera_gui.yolo_appearance", lambda *_: "drone")
    monkeypatch.setattr("tools.camera_gui.same_yolo_appearance", lambda *_: True)
    sequence = [[drone], [], []] + [[other]] * 5
    records, _ = run_yolo_frames(
        [(0.05 * i, boxes, 0, shape) for i, boxes in enumerate(sequence)],
        establish=True,
        detections_in_region=lambda frame: []
        if frame.boxes == [other] and frame.shape == shape
        else frame.boxes,
    )
    assert [row[2] for row in records] == [drone] + [None] * (len(sequence) - 1)


def test_yolo_reconfirms_a_moving_drone_after_only_partial_overlap(run_yolo_frames, monkeypatch):
    shape = (720, 1280, 3)
    initial, shifted = (410, 340, 450, 370, 0.9), (438, 340, 478, 370, 0.88)
    monkeypatch.setattr("tools.camera_gui.yolo_appearance", lambda *_: "drone")
    monkeypatch.setattr("tools.camera_gui.same_yolo_appearance", lambda *args: args[1] == shifted)
    commands = []
    records, _ = run_yolo_frames(
        [
            (0.05 * i, [box], 0, shape)
            for i, box in enumerate([initial, shifted, shifted, shifted, shifted])
        ],
        establish=True,
        commands=commands,
    )
    assert [row[2] for row in records] == [initial, None, None, None, shifted]
    assert [cmd.state for cmd in commands[1:4]] == ["HOLD"] * 3


@pytest.mark.parametrize("gap", [False, True])
def test_yolo_prefers_whole_frame_match_over_similar_crop_distractor(
    run_yolo_frames, monkeypatch, gap
):
    shape = (720, 1280, 3)
    drone, other = (410, 340, 450, 370, 0.9), (438, 340, 478, 370, 0.98)
    monkeypatch.setattr("tools.camera_gui.yolo_appearance", lambda *_: "drone")
    monkeypatch.setattr("tools.camera_gui.same_yolo_appearance", lambda *_: True)
    sequence = [[drone]] + ([[], []] if gap else []) + [[drone, other]] * 3

    def model_in_region(frame):
        if len(frame.boxes) == 2:
            return [drone] if frame.shape == shape else [other]
        return frame.boxes

    records, _ = run_yolo_frames(
        [(0.05 * i, boxes, 0, shape) for i, boxes in enumerate(sequence)],
        establish=True,
        detections_in_region=model_in_region,
    )
    assert [row[2] for row in records[-3:]] == ([None, None, drone] if gap else [drone] * 3)


def test_known_background_does_not_skip_whole_frame_reacquisition(run_yolo_frames, monkeypatch):
    shape = (720, 1280, 3)
    drone, fixture = (410, 340, 450, 370, 0.9), (438, 340, 478, 370, 0.98)
    monkeypatch.setattr("tools.camera_gui.yolo_appearance", lambda *_: "drone")

    monkeypatch.setattr("tools.camera_gui.same_yolo_appearance", lambda _f, box, _ref: box == drone)
    monkeypatch.setattr(
        "tools.camera_gui.yolo_background_matcher", lambda _: lambda _f, box: box == fixture
    )
    sequence = [[drone], [], []] + [[drone, fixture]] * 3

    def model_in_region(frame):
        if len(frame.boxes) == 2:
            return [drone] if frame.shape == shape else [fixture]
        return frame.boxes

    records, _ = run_yolo_frames(
        [(0.05 * i, boxes, 0, shape) for i, boxes in enumerate(sequence)],
        establish=True,
        detections_in_region=model_in_region,
        background_appearances=("fixture",),
    )
    assert records[-3][5] == "재획득 확인 중 (1/3)"
    assert records[-1][2] == drone
    assert records[-1][5] == "재획득"


@pytest.mark.parametrize("appearance_frames", [1, 2])
@pytest.mark.parametrize("with_background", [False, True])
def test_yolo_restarts_confirmation_when_original_returns_during_appearance_check(
    run_yolo_frames, monkeypatch, appearance_frames, with_background
):
    shape = (720, 1280, 3)
    drone, other = (410, 340, 450, 370, 0.9), (438, 340, 478, 370, 0.98)
    returned = (422, 340, 462, 370, 0.9)
    background = (*drone[:4], 0.99)
    monkeypatch.setattr("tools.camera_gui.yolo_appearance", lambda *_: "drone")
    monkeypatch.setattr(
        "tools.camera_gui.same_yolo_appearance", lambda _f, box, _ref: box != background
    )
    sequence = [[drone], []] + [[other]] * appearance_frames + [[returned, other]] * 3

    def model_in_region(frame):
        if len(frame.boxes) == 2:
            if frame.shape == shape:
                return [background, returned] if with_background else [returned]
            return [other]
        return frame.boxes

    commands = []
    records, _ = run_yolo_frames(
        [(0.05 * i, boxes, 0, shape) for i, boxes in enumerate(sequence)],
        establish=True,
        detections_in_region=model_in_region,
        commands=commands,
    )
    assert [row[2] for row in records] == [drone] + [None] * (len(sequence) - 2) + [returned]
    assert all(command.state == "HOLD" for command in commands[1:-1])
    assert records[2][5] == records[-3][5] == "재획득 확인 중 (1/3)"


@pytest.mark.parametrize("background", [(620, 220, 820, 370, 0.99), (410, 340, 450, 370, 0.99)])
def test_yolo_keeps_appearance_confirmation_when_wide_view_only_sees_background(
    run_yolo_frames, monkeypatch, background
):
    shape = (720, 1280, 3)
    drone, returned = (410, 340, 450, 370, 0.9), (438, 340, 478, 370, 0.88)
    sequence = [[drone], [], [returned], [returned, background], [returned, background]]
    monkeypatch.setattr("tools.camera_gui.yolo_appearance", lambda *_: "drone")
    monkeypatch.setattr(
        "tools.camera_gui.same_yolo_appearance", lambda _f, box, _ref: box == returned
    )

    def model_in_region(frame):
        if len(frame.boxes) == 2:
            return [background] if frame.shape == shape else [returned]
        return frame.boxes

    records, _ = run_yolo_frames(
        [(0.05 * i, boxes, 0, shape) for i, boxes in enumerate(sequence)],
        establish=True,
        detections_in_region=model_in_region,
    )
    assert [row[2] for row in records] == [drone, None, None, None, returned]
    assert [r[5] for r in records[2:]] == ["재획득 확인 중 (1/3)", "재획득 확인 중 (2/3)", "재획득"]


def test_yolo_appearance_rejects_unrelated_or_flat_patches():
    import numpy as np

    from tools.camera_gui import same_yolo_appearance, yolo_appearance

    rng = np.random.default_rng(31)
    shape = (54, 54, 3)
    target = rng.integers(0, 256, shape, dtype=np.uint8)
    other = rng.integers(0, 256, shape, dtype=np.uint8)
    box = (0, 0, 54, 54)
    reference = yolo_appearance(target, box)

    assert reference is not None
    assert same_yolo_appearance(target, box, reference)
    assert not same_yolo_appearance(other, box, reference)
    assert not same_yolo_appearance(np.zeros_like(target), box, reference)


def test_yolo_background_appearance_matches_after_detection_crop_changes():
    import cv2
    import numpy as np

    from tools.camera_gui import same_yolo_appearance, yolo_appearance, yolo_background_matcher

    frame = np.full((145, 145, 3), 120, dtype=np.uint8)
    plate = np.full((45, 48), 175, dtype=np.uint8)
    cv2.rectangle(plate, (2, 2), (45, 42), 214, -1)
    cv2.rectangle(plate, (8, 7), (40, 37), 44, 3)
    cv2.putText(plate, "10", (10, 33), cv2.FONT_HERSHEY_SIMPLEX, 0.8, 10, 4)
    frame[47:92, 49:97] = cv2.GaussianBlur(plate, (0, 0), 1.5)[:, :, None]
    original_box, changed_box = (37, 36, 109, 103), (34, 40, 103, 101)
    reference = yolo_appearance(frame, original_box)
    assert reference is not None
    assert not same_yolo_appearance(frame, changed_box, reference, minimum_score=0.94)

    matches = yolo_background_matcher((reference,))
    assert matches(frame, original_box)
    assert matches(frame, changed_box)
    other = np.rot90(frame).copy()
    assert not matches(other, changed_box)
    assert yolo_background_matcher((np.zeros_like(reference),)) is None


@pytest.mark.parametrize(
    "drone",
    [(610, 400, 740, 520, 0.9), (840, 605, 975, 755, 0.9)],
)
def test_yolo_confirms_complete_detection_after_a_scan_crop_cuts_the_target(run_yolo_frames, drone):
    shape = (1080, 1920, 3)

    def model_in_region(frame):
        h, w = frame.shape[:2]
        if (h, w) == shape[:2]:
            return []
        x, y = frame.offset
        left, top, right, bottom, score = drone
        clipped = (max(left, x), max(top, y), min(right, x + w), min(bottom, y + h), score)
        return [clipped] if clipped[0] < clipped[2] and clipped[1] < clipped[3] else []

    records, _ = run_yolo_frames(
        [(0.04 * i, [drone], 0, shape) for i in range(18)],
        detections_in_region=model_in_region,
    )

    observations = [row[2] for row in records if row[2] is not None]
    assert observations and all(box == drone for box in observations)


@pytest.mark.parametrize("returned", [(68, 16, 93, 38, 0.9), (34, 70, 59, 92, 0.9)])
def test_yolo_reacquires_off_position_only_after_checking_each_appearance(
    run_yolo_frames, monkeypatch, returned
):
    ref, other = (10, 10, 35, 32, 0.9), (54, 40, 79, 62, 0.98)
    compared = []

    def compare(_frame, box, reference):
        assert reference == "tracked drone"
        compared.append(box)
        return box == returned

    monkeypatch.setattr("tools.camera_gui.yolo_appearance", lambda *_: "tracked drone")
    monkeypatch.setattr("tools.camera_gui.same_yolo_appearance", compare)
    records, _ = run_yolo_frames(
        [
            (0, [ref]),
            (0.05, []),
            (0.10, [other]),
            (0.15, [returned]),
            (0.20, [returned]),
            (0.25, [returned]),
        ],
        establish=True,
    )

    assert compared == [other, returned, returned, returned]
    assert [r[2] for r in records] == [ref, None, None, None, None, returned]
    assert records[-1][5] == "재획득"


def test_flipped_tracking_box_controls_the_servo_in_display_coordinates(
    run_yolo_frames, monkeypatch
):
    from tools.vision_motors import MotorProfile

    profile = MotorProfile(tilt_rate=2, tilt_only=True)
    controller = profile.controller((247, 205), flip_vertical=True)
    box = (20, 10, 30, 30, 0.9)
    commands, motor_boxes = [], []
    update = controller.update

    def track(captured, shape, motor_box, **kwargs):
        if motor_box is not None:
            motor_boxes.append(motor_box)
        return update(captured, shape, motor_box, **kwargs)

    monkeypatch.setattr(controller, "update", track)
    results, frames = run_yolo_frames(
        [(0.0, [box]), (0.05, [box]), (0.1, [box])],
        commands=commands,
        controller=controller,
        flip_vertical=True,
        establish=True,
    )
    assert results[1][2] == box and frames[1]["box"] == [20, 70, 30, 90]
    assert motor_boxes[1] == box[:4]
    assert commands[1].state == "TRACK"
    assert commands[1].pan_deg == commands[0].pan_deg
    assert commands[1].tilt_deg > commands[0].tilt_deg


@pytest.mark.parametrize("video", [False, True])
def test_yolo_worker_sends_mock_goals_and_holds_on_loss(run_yolo_frames, video):
    box = (70, 10, 90, 30, 0.9)
    rows = [
        (0.0, [box]),
        (0.05, [box]),
        (0.10, []),
        (0.15, [box]),
        (0.20, [box]),
        (0.25, [box]),
        (0.30, [box]),
        (0.35, [box]),
    ]
    commands = []
    if video:
        rows = [(at, boxes, 0.25) for at, boxes in rows]
    run_yolo_frames(rows, video=video, commands=commands, establish=True)
    assert [command.state for command in commands] == [
        "HOLD",
        "TRACK",
        "HOLD",
        "HOLD",
        "HOLD",
        "HOLD",
        "TRACK",
        "HOLD",
    ]
    assert (commands[1].pan_deg, commands[1].tilt_deg) == pytest.approx((91.5, 88.5))
    assert all(command.pan_deg == commands[1].pan_deg for command in commands[2:6])
    assert commands[6].pan_deg == pytest.approx(93.0)


def test_yolo_preview_box_can_be_too_old_for_mock_control(run_yolo_frames):
    box = (70, 10, 90, 30, 0.9)
    commands = []
    records, _ = run_yolo_frames(
        [(0.0, [box]), (0.05, [box]), (0.10, [box], 0.11), (0.25, [box])],
        commands=commands,
        establish=True,
    )
    assert records[2][2] == box  # Still fresh for the preview's 500 ms window.
    assert commands[1].state == "TRACK"
    assert commands[2].state == "HOLD"
    assert commands[2].pan_deg == commands[1].pan_deg


def test_yolo_latency_summary_counts_confirmed_late_boxes_even_when_preview_discards_them(
    run_yolo_frames,
):
    box = (70, 10, 90, 30, 0.9)
    summary, commands = {}, []
    records, _ = run_yolo_frames(
        [
            (0, [box]),
            (0.05, [box]),
            (0.10, []),
            (0.15, [box]),
            (0.20, [box]),
            (0.25, [box]),
            (0.30, [box]),
            (0.35, [box], 0.51),
            (0.95, []),
        ],
        summary=summary,
        commands=commands,
        establish=True,
    )
    assert records[7][2] is None and summary["counts"]["stale_result"] == 1
    assert [commands[i].state for i in (1, 2, 6, 7)] == ["TRACK", "HOLD", "TRACK", "HOLD"]
    assert summary["yolo_control_timing"] == {
        "deadline_ms": 100,
        "observations": 5,
        "on_time_observations": 4,
        "on_time_pct": 80,
        "delay_hold_transitions": 1,
    }


@pytest.mark.parametrize("with_valid_box", [False, True])
def test_yolo_latency_excludes_zero_area_candidates(run_yolo_frames, with_valid_box):
    valid_box = (70, 10, 90, 30, 0.8)
    boxes = [(0, 10, 0, 20, 0.9), (10, 0, 20, 0, 0.95)]
    if with_valid_box:
        boxes.append(valid_box)
    summary, commands = {}, []
    records, _ = run_yolo_frames(
        [(0, boxes), (0.05, [])], summary=summary, commands=commands, establish=True
    )
    assert records[0][2] == (valid_box if with_valid_box else None)
    assert commands[0].state == "HOLD"
    assert summary["yolo_control_timing"] == {
        "deadline_ms": 100,
        "observations": int(with_valid_box),
        "on_time_observations": int(with_valid_box),
        "on_time_pct": 100 if with_valid_box else None,
        "delay_hold_transitions": 0,
    }


def test_slow_video_uses_actual_frame_interval_for_mock_control(run_yolo_frames):
    box = (70, 10, 90, 30, 0.9)
    commands, summary = [], {}
    run_yolo_frames(
        [(0, [box], 0.25), (0.125, [box], 0.25), (0.25, [], 0.25), (0.375, [box])],
        video=True,
        commands=commands,
        summary=summary,
        establish=True,
    )
    assert [command.state for command in commands] == ["HOLD", "TRACK", "HOLD", "HOLD"]
    assert (commands[1].pan_deg, commands[1].tilt_deg) == pytest.approx((93.75, 86.25))
    assert (commands[2].pan_deg, commands[2].tilt_deg) == (93.75, 86.25)
    assert summary["yolo_control_timing"] == {
        "deadline_ms": 100,
        "observations": 2,
        "on_time_observations": 0,
        "on_time_pct": 0,
        "delay_hold_transitions": None,
    }
    assert "지연 HOLD — (영상 재생)" in performance_text(summary)


def test_live_output_enters_hold_while_inference_is_blocked(
    preview_poll, run_yolo_frames, monkeypatch, tmp_path
):
    app, *_ = preview_poll
    box = (70, 10, 90, 30, 0.9)
    commands, summary = [], {}

    def display_tick(session, clock):
        app.session = session
        controller = session.pan_tilt
        moving = controller.transport.latest
        assert moving.state == "TRACK"
        clock.now += 0.12
        app.poll()
        held = controller.transport.latest
        assert held.state == "HOLD"
        assert "YOLO 관측 100ms 이내 100.0% (2/2) · 지연 HOLD 1회" in app.performance.get()
        app.poll()
        assert controller.transport.latest == held
        assert (held.pan_deg, held.tilt_deg) == (moving.pan_deg, moving.tilt_deg)

    records, _ = run_yolo_frames(
        [(0, [box]), (0.05, [box]), (0.10, [box]), (0.25, [box])],
        commands=commands,
        while_predicting=display_tick,
        summary=summary,
        establish=True,
    )
    assert records[2][2] == box
    assert commands[2].state == "HOLD" and commands[2].pan_deg == commands[1].pan_deg
    app.poll()
    assert "YOLO 관측 100ms 이내 66.7% (2/3) · 지연 HOLD 1회" in app.performance.get()
    path = tmp_path / "measurement.json"
    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(
            filedialog=SimpleNamespace(asksaveasfilename=lambda **kwargs: str(path)),
            messagebox=SimpleNamespace(showerror=lambda *args: pytest.fail(str(args))),
        ),
    )
    app.save_metrics()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["performance"]["yolo_control_timing"] == summary["yolo_control_timing"]


@pytest.mark.parametrize("video", [False, True])
def test_gui_stop_holds_before_blocked_inference_returns(run_yolo_frames, camera_controls, video):
    box = (70, 10, 90, 30, 0.9)
    commands = []

    def stop_while_predicting(session, clock):
        controller = session.pan_tilt
        moving = controller.transport.latest
        assert moving.state == "TRACK"
        camera_controls.session = session
        camera_controls.stop()
        held = controller.transport.latest
        assert session.stop.is_set() and held.state == "HOLD"
        assert (held.pan_deg, held.tilt_deg) == (moving.pan_deg, moving.tilt_deg)

    run_yolo_frames(
        [(0, [box]), (0.05, [box]), (0.10, [box]), (0.15, [box])],
        video=video,
        commands=commands,
        while_predicting=stop_while_predicting,
        establish=True,
    )
    assert [command.state for command in commands] == ["HOLD", "TRACK", "HOLD"]
    assert commands[2].pan_deg == commands[1].pan_deg


@pytest.mark.parametrize("resume_before_return", [False, True])
def test_video_pause_holds_and_resume_discards_in_flight_observation(
    run_yolo_frames, camera_controls, resume_before_return
):
    box = (70, 10, 90, 30, 0.9)
    commands = []

    def pause_while_predicting(session, clock):
        session.paused = threading.Event()
        camera_controls.session = session
        controller = session.pan_tilt
        moving = controller.transport.latest
        assert moving.state == "TRACK"
        camera_controls.pause_video()
        held = controller.transport.latest
        assert session.paused.is_set() and held.state == "HOLD"
        assert (held.pan_deg, held.tilt_deg) == (moving.pan_deg, moving.tilt_deg)
        if resume_before_return:
            clock.now += 0.005
            camera_controls.pause_video()
            assert not session.paused.is_set() and controller.transport.latest == held

    records, _ = run_yolo_frames(
        [(index * 0.125, [box], 0.02) for index in range(6)],
        video=True,
        commands=commands,
        while_predicting=pause_while_predicting,
        establish=True,
    )
    assert records[2][2] == box  # The late result still belongs to display and evaluation.
    moved = commands[1]
    for held in commands[2:4]:
        assert held.state == "HOLD"
        assert (held.pan_deg, held.tilt_deg) == (moved.pan_deg, moved.tilt_deg)
    if resume_before_return:
        assert commands[4].state == "TRACK"
        assert (commands[4].pan_deg, commands[4].tilt_deg) == pytest.approx((97.5, 82.5))
    else:
        assert commands[4:] == [commands[2], commands[2]]


@pytest.mark.parametrize("video", [False, True])
@pytest.mark.parametrize("device", ["cpu", "mps", "cuda"])
def test_yolo_loss_clears_observation_until_three_confirmed_frames(run_yolo_frames, video, device):
    box = (10, 10, 30, 30, 0.9)
    rows = [(0, [box]), (0.1, []), (0.2, [box]), (0.3, [box]), (0.4, [box])]
    if video:
        rows = [(t, boxes, 0.8) for t, boxes in rows]  # Offline wall time is not video time.
    records, frames = run_yolo_frames(rows, video=video, device=device, establish=True)
    assert [r[2] for r in records] == [box, None, None, None, box]
    assert [r[5] for r in records] == [
        "YOLO",
        "재검색",
        "재획득 확인 중 (1/3)",
        "재획득 확인 중 (2/3)",
        "재획득",
    ]
    assert [r["box"] for r in frames] == [list(box[:4]), None, None, None, list(box[:4])]


def test_yolo_late_result_and_processing_gap_require_new_confirmation(run_yolo_frames):
    box = (10, 10, 30, 30, 0.9)
    records, _ = run_yolo_frames(
        [
            (0, [box], 0.49),
            (0.51, [box]),
            (0.61, [box]),
            (0.71, [box], 0.6),
            (1.4, [box]),
            (1.5, [box]),
            (1.6, [box]),
        ],
        establish=True,
    )
    assert [r[2] for r in records] == [box, None, None, None, None, None, box]
    assert records[3][5] == "재검색"
    assert records[4][5] == "재획득 확인 중 (1/3)"


def test_yolo_stale_input_invalidates_target_and_candidate(run_yolo_frames):
    box = (10, 10, 30, 30, 0.9)
    records, frames = run_yolo_frames(
        [(0, [box]), (0.1, [box], 0, (100, 100, 3), 0.6), (0.8, [box]), (0.9, [box]), (1.0, [box])],
        establish=True,
    )
    assert [r[2] for r in records] == [box, None, None, box]
    assert not frames[1]["processed"] and frames[1]["box"] is None


def test_yolo_releases_old_position_after_two_seconds_but_confirms_new_candidate(run_yolo_frames):
    box, other = (10, 10, 30, 30, 0.9), (70, 70, 90, 90, 0.95)
    records, _ = run_yolo_frames(
        [(0, [box]), (0.1, []), (0.2, [other]), (2.01, [other]), (2.1, [other]), (2.2, [other])],
        establish=True,
    )
    assert [r[2] for r in records] == [box, None, None, None, None, other]
    assert records[-3][5] == "재획득 확인 중 (1/3)"


@pytest.mark.parametrize("video", [False, True])
@pytest.mark.parametrize("clipped_top", [0, 0.5])
def test_yolo_reacquires_after_losing_an_edge_clipped_box(run_yolo_frames, video, clipped_top):
    full = (22, 2, 70, 36, 0.9)
    edge = (22, 0, 70, 25, 0.9)
    clipped = (30, clipped_top, 62, 12, 0.9)
    background = (0, 45, 30, 80, 0.99)
    returned = (24, 12, 83, 48, 0.8)
    records, _ = run_yolo_frames(
        [
            (0, [full]),
            (0.05, [edge]),
            (0.08, [clipped]),
            (0.1, []),
            (0.2, [background]),
            (0.3, [returned]),
            (0.4, [returned]),
            (0.5, [returned]),
        ],
        video=video,
        establish=True,
    )
    assert [r[2] for r in records] == [full, edge, clipped, None, None, None, None, returned]
    assert [r[5] for r in records[4:]] == [
        "재검색",
        "재획득 확인 중 (1/3)",
        "재획득 확인 중 (2/3)",
        "재획득",
    ]


@pytest.mark.parametrize("video", [False, True])
@pytest.mark.parametrize(
    ("history", "returned"),
    [
        pytest.param(
            [(10, 5, 40, 25), (10, 0, 40, 20), (25, 0, 55, 20), (40, 0, 70, 20)],
            (40, 5, 70, 25),
            id="moves-along-edge",
        ),
        pytest.param(
            [(20, 2, 40, 12), (18, 0, 42, 18), (14, 0, 48, 24)],
            (14, 2, 48, 30),
            id="grows-along-edge",
        ),
    ],
)
def test_yolo_reacquires_using_latest_edge_box(run_yolo_frames, video, history, returned):
    boxes = [(*box, 0.9) for box in history]
    returned = (*returned, 0.9)
    records, _ = run_yolo_frames(
        [
            *((index * 0.05, [box]) for index, box in enumerate(boxes)),
            (0.2, []),
            (0.25, [returned]),
            (0.35, [returned]),
            (0.45, [returned]),
        ],
        video=video,
        establish=True,
    )
    assert [r[2] for r in records] == [*boxes, None, None, None, returned]
    assert records[-1][5] == "재획득"


@pytest.mark.parametrize("video", [False, True])
def test_yolo_size_guard_uses_the_first_clipped_observation(run_yolo_frames, video):
    clipped = (0, 10, 20, 30, 0.9)
    background = (20, 20, 75, 75, 0.99)
    returned = (30, 15, 55, 45, 0.8)
    records, _ = run_yolo_frames(
        [
            (0, [clipped]),
            (0.05, []),
            (2.05, [background]),
            (2.1, [background]),
            (2.15, [background]),
            (2.2, [returned]),
            (2.25, [returned]),
            (2.3, [returned]),
        ],
        video=video,
        establish=True,
    )
    assert [r[2] for r in records] == [clipped, None, None, None, None, None, None, returned]
    assert records[-1][5] == "재획득"


def test_yolo_geometry_change_discards_partial_confirmation(run_yolo_frames):
    box = (10, 10, 30, 30, 0.9)
    records, _ = run_yolo_frames(
        [
            (0, [box]),
            (0.1, []),
            (0.2, [box]),
            (0.3, [box], 0, (200, 200, 3)),
            (0.4, [box], 0, (200, 200, 3)),
            (0.5, [box], 0, (200, 200, 3)),
        ],
        establish=True,
    )
    assert [r[2] for r in records] == [box, None, None, None, None, box]
    assert records[2][5] == records[3][5] == "재획득 확인 중 (1/3)"


def test_coreml_default_follows_prepared_model_until_user_changes_it(monkeypatch, camera_controls):
    monkeypatch.setattr("tools.camera_gui.coreml_ready", lambda path: path == "prepared.pt")
    app = camera_controls

    app.model.set("prepared.pt")
    app.update_coreml_default()
    assert app.use_coreml.get()
    app.model.set("unprepared.pt")
    app.update_coreml_default()
    assert not app.use_coreml.get()

    app.keep_coreml_selection()
    app.model.set("prepared.pt")
    app.update_coreml_default()
    assert not app.use_coreml.get()


@pytest.mark.parametrize("flip_file", [False, True])
@pytest.mark.parametrize(("use_coreml", "explicit"), [(False, False), (True, True), (True, False)])
def test_video_test_starts_without_camera_and_cannot_collect_training_frames(
    monkeypatch, camera_controls, tmp_path, flip_file, use_coreml, explicit
):
    import tools.camera_gui as gui

    app, calls, errors = camera_controls, [], []
    video, model = tmp_path / "드론.mp4", tmp_path / "best.pt"
    video.touch()
    model.touch()
    app.model.set(str(model))
    app.device.set("mps")
    app.use_coreml.set(use_coreml)
    if explicit:
        app.keep_coreml_selection()
    monkeypatch.setattr(gui, "coreml_ready", lambda _model: use_coreml)
    app.flip_vertical.set(True)
    app.video_flip_vertical.set(flip_file)
    dialogs = SimpleNamespace(
        askopenfilename=lambda **kw: str(video),
        askdirectory=lambda **kw: pytest.fail("Video tests must never extract learning data"),
    )
    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(
            filedialog=dialogs, messagebox=SimpleNamespace(showerror=lambda *a: errors.append(a))
        ),
    )

    def start(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(
            stop=threading.Event(),
            paused=threading.Event(),
            metrics=SessionMetrics({"source_type": "video_test"}),
        )

    monkeypatch.setattr(gui, "CameraSession", start)
    app.test_video()
    assert calls == [
        (
            (None, str(model.resolve()), 0.25, "coreml" if use_coreml else "mps", (1920, 1080)),
            {
                "capture_fps": 60,
                "video_path": video.resolve(),
                "manual_detector_path": None,
                "recording_parent": None,
                "flip_vertical": flip_file,
                "background_appearances": (),
                "coreml_fallback_device": "mps" if use_coreml and not explicit else None,
            },
        )
    ]
    assert not errors and app.mode.get() == "YOLO 자동 검출"
    assert app.collect_button.options["state"] == "disabled"
    assert app.test_video_button.options["state"] == app.video_button.options["state"] == "disabled"
    assert app.pause_button.options["state"] == "normal"
    app.collect_frames()
    app.test_video()
    assert len(calls) == 1
    app.pause_video()
    assert app.session.paused.is_set() and app.pause_button.options["text"] == "재생"
    app.pause_video()
    assert not app.session.paused.is_set()
    app.session = None
    dialogs.askopenfilename = lambda **kw: ""
    app.test_video()
    assert len(calls) == 1
    dialogs.askopenfilename = lambda **kw: str(video)
    app.model.set("")
    app.test_video()
    assert len(calls) == 1 and "로컬 드론 학습" in errors[0][1]


@pytest.fixture
def video_runtime(monkeypatch, tmp_path):
    import time

    import tools.camera_gui as gui

    monkeypatch.setattr(gui, "yolo_appearance", lambda *_: None)

    class Frame:
        shape = (100, 100, 3)

        def __init__(self, rows=("top", "bottom")):
            self.rows = rows

        def __getitem__(self, _slices):
            return self

    video, model = tmp_path / "드론.mp4", tmp_path / "best.pt"
    video.write_bytes(b"unchanged video")
    model.write_bytes(b"unchanged model")
    control = {"opened": True, "expected": 3, "timestamps": [0, 1, 2], "released": 0}
    sessions = []
    real_clock, offset = time.monotonic, [0.0]
    monkeypatch.setattr(gui.time, "monotonic", lambda: real_clock() + offset[0])

    class Capture:
        def __init__(self, path):
            assert path == str(video)  # Never open an integer camera source.
            self.index = 0

        def isOpened(self):
            return control["opened"]

        def get(self, key):
            return control["expected"] if key == 1 else control["timestamps"][self.index - 1]

        def read(self):
            self.index += 1
            return (True, Frame()) if self.index <= len(control["timestamps"]) else (False, None)

        def release(self):
            control["released"] += 1

    def predict(frame, **kwargs):
        assert kwargs["device"] == "mps" and kwargs["classes"] == [0]
        rows = ("bottom", "top") if control.get("flip_vertical") else ("top", "bottom")
        assert frame.rows == rows
        if control.get("inference_error"):
            raise ValueError("inference failed")
        offset[0] += 0.7  # Offline inference may exceed the live camera expiry cutoff.

        def tensor(values):
            return SimpleNamespace(cpu=lambda: SimpleNamespace(tolist=lambda: values))

        return [
            SimpleNamespace(
                boxes=SimpleNamespace(xyxy=tensor([[10, 10, 30, 30]]), conf=tensor([0.9]))
            )
        ]

    def flip(frame, axis):
        assert axis == 0
        return Frame(frame.rows[::-1])

    monkeypatch.setitem(
        sys.modules,
        "cv2",
        SimpleNamespace(
            VideoCapture=Capture, CAP_PROP_FRAME_COUNT=1, CAP_PROP_POS_MSEC=2, flip=flip
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: True))),
    )
    monkeypatch.setitem(
        sys.modules,
        "ultralytics",
        SimpleNamespace(
            YOLO=lambda _: SimpleNamespace(task="detect", names={0: "drone"}, predict=predict)
        ),
    )
    monkeypatch.setattr(gui, "FrameCollector", lambda *a: pytest.fail("No training side effects"))

    def launch():
        session = CameraSession(
            None,
            str(model),
            0.25,
            "mps",
            video_path=video,
            flip_vertical=control.get("flip_vertical", False),
        )
        sessions.append(session)
        return session

    yield launch, control
    for session in sessions:
        session.stop.set()
        for thread in session.threads:
            thread.join(timeout=2)
        assert not session.alive()


def test_pan0_video_waits_for_each_consumed_frame(video_runtime, monkeypatch):
    import time

    from tools.pan0_follow import Pan0Profile, run

    launch, control = video_runtime
    session = launch()
    monkeypatch.setattr("tools.camera_gui.CameraSession", lambda *args, **kwargs: session)
    acknowledged = []
    signal = session.display_ack.set

    def acknowledge():
        acknowledged.append(session.video_displayed)
        signal()

    monkeypatch.setattr(session.display_ack, "set", acknowledge)
    run(Pan0Profile(200, 205, 210, 1), video="mock", model="mock", duration=8, clock=time.monotonic)

    assert acknowledged == [1, 2, 3]
    assert session.metrics.settings["video_complete"] and control["released"] == 1
    assert all(row["processed"] for row in session.metrics.frames.values())


@pytest.mark.parametrize("changed", [False, True], ids=["unchanged", "changed"])
def test_pan0_disarms_while_final_video_hash_is_pending(video_runtime, monkeypatch, changed):
    from contextlib import nullcontext
    from unittest.mock import Mock

    from tools import training_data
    from tools.pan0_follow import Pan0Profile, run

    checking, disarmed = threading.Event(), threading.Event()
    checked, writes_during_hash = [], []
    source_reads = 0
    sha256 = training_data.sha256

    def digest(path):
        nonlocal source_reads
        if path.suffix == ".mp4":
            source_reads += 1
            if source_reads == 2:
                checking.set()
                checked.append(disarmed.wait(1))
                if changed:
                    path.write_bytes(b"changed during playback")
        return sha256(path)

    def request(name, *values, dispatch=None):
        def write():
            if checking.is_set():
                writes_during_hash.append(name)
            if name == "DISARM":
                disarmed.set()
            return True

        return dispatch(write) if dispatch is not None else write()

    link = Mock()
    link.arm.side_effect = lambda **kw: request("ARM", **kw)
    link.request.side_effect = request
    link.send.side_effect = lambda command, **kw: request(command.state, **kw)
    monkeypatch.setattr(training_data, "sha256", digest)
    launch, control = video_runtime
    session = launch()
    monkeypatch.setattr("tools.camera_gui.CameraSession", lambda *a, **kw: session)
    with pytest.raises(RuntimeError, match="원본 동영상이 변경") if changed else nullcontext():
        run(Pan0Profile(200, 205, 210, 1), link=link, video="mock", model="mock", duration=8)

    assert checked == [True] and set(writes_during_hash) <= {"DISARM"}
    assert session.video_displayed == 3 and control["released"] == 1
    assert session.metrics.settings["video_complete"] is (not changed)


@pytest.mark.parametrize("flip_vertical", [False, True])
def test_video_pipeline_processes_every_frame_pauses_and_finishes_after_final_display(
    video_runtime,
    flip_vertical,
):
    launch, control = video_runtime
    control["flip_vertical"] = flip_vertical
    session = launch()
    first = session.results.get(timeout=2)
    assert len(first) == 8 and first[2] is None and first[5] == "재획득 확인 중 (1/3)"
    assert first[6].rows == (("bottom", "top") if flip_vertical else ("top", "bottom"))
    assert first[7] == (0.0, 1)
    session.paused.set()
    session.video_displayed = first[7][1]
    session.display_ack.set()
    with pytest.raises(queue.Empty):
        session.results.get(timeout=0.08)
    session.paused.clear()
    for expected in (None, (10, 10, 30, 30, 0.9)):
        result = session.results.get(timeout=2)
        assert result[2] == expected and result[6].shape == (100, 100, 3)
        assert not session.stop.is_set()  # EOF cannot discard the final result.
        session.video_displayed = result[7][1]
        session.display_ack.set()
    for thread in session.threads:
        thread.join(timeout=2)
    session.finish()
    record = session.metrics.report()
    assert not session.alive() and control["released"] == 1 and session.errors.empty()
    assert record["settings"]["video_complete"] is True
    assert [r["video_time_s"] for r in record["frames"]] == [0, 0.001, 0.002]
    expected_box = [10, 70, 30, 90] if flip_vertical else [10, 10, 30, 30]
    assert all(r["processed"] for r in record["frames"])
    assert [r["box"] for r in record["frames"]] == [None, None, expected_box]
    assert record["settings"]["flip_vertical"] is flip_vertical
    assert record["performance"]["counts"].get("stale_result", 0) == 0
    assert session.previews.empty() and session.collector is None
    with pytest.raises(ValueError, match="학습 수집과 별개"):
        session.start_collection("unused")


def test_video_display_ack_wakes_immediately_and_stale_ack_cannot_skip_frame(monkeypatch, tmp_path):
    session = CameraSession.__new__(CameraSession)
    session.serial_write_lock = threading.Lock()
    session.video_path, model = tmp_path / "video.mp4", tmp_path / "local.pt"
    session.video_path.write_bytes(b"synthetic video")
    model.write_bytes(b"synthetic weights")
    session.model_path = str(model)
    session.metrics = SessionMetrics({"source_type": "video_test"})
    session.errors, session.paused = queue.Queue(), threading.Event()
    session.video_displayed = 0
    stopped, published, waits, clears, released = [], [], [], [], []
    session.stop = SimpleNamespace(
        is_set=lambda: bool(stopped),
        set=lambda: stopped.append(True),
        wait=lambda _: pytest.fail("A displayed frame must not wait on the stop timer"),
    )

    def wait(timeout):
        assert len(published) == 1
        waits.append(timeout)
        assert len(waits) <= 2
        if len(waits) == 2:
            session.video_displayed = published[0][2]
        return True  # The first notification belongs to an older frame.

    session.display_ack = SimpleNamespace(wait=wait, clear=lambda: clears.append(True))
    session.frames = SimpleNamespace(put_nowait=published.append)
    frames = iter([(True, SimpleNamespace(shape=(100, 200, 3))), (False, None)])
    capture = SimpleNamespace(
        isOpened=lambda: True,
        get=lambda key: 1 if key == 1 else 0,
        read=lambda: next(frames),
        release=lambda: released.append(True),
    )
    monkeypatch.setitem(
        sys.modules,
        "cv2",
        SimpleNamespace(
            VideoCapture=lambda path: capture, CAP_PROP_FRAME_COUNT=1, CAP_PROP_POS_MSEC=2
        ),
    )
    session.capture_video()
    assert waits == [0.02, 0.02] and len(clears) == 2
    assert released == [True] and session.errors.empty()
    assert session.metrics.settings["video_complete"] is True


@pytest.mark.parametrize("failure", ["open", "count", "timestamp", "decode", "inference", "stop"])
def test_video_errors_and_stop_release_file_and_never_claim_full_completion(video_runtime, failure):
    launch, control = video_runtime
    if failure == "open":
        control["opened"] = False
    elif failure == "count":
        control["expected"] = float("nan")
    elif failure == "timestamp":
        control["timestamps"] = [0, 0]
    elif failure == "decode":
        control["expected"] = 4
    elif failure == "inference":
        control["inference_error"] = True
    session = launch()
    while not session.stop.is_set():
        try:
            result = session.results.get(timeout=0.1)
            if failure == "stop":
                session.stop.set()
            session.video_displayed = result[7][1]
            session.display_ack.set()
        except queue.Empty:
            assert session.stop.is_set() or session.alive()
    for thread in session.threads:
        thread.join(timeout=2)
    session.finish()
    assert control["released"] == 1 and not session.alive()
    assert session.metrics.settings["video_complete"] is False
    assert (session.metrics.error is None) == (failure == "stop")


@pytest.fixture
def preview_poll(monkeypatch, camera_controls):
    from unittest.mock import Mock

    import tools.camera_gui as gui

    app = camera_controls
    now = [10.0]
    app.next_poll = now[0]
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    frame = SimpleNamespace(shape=(100, 200, 3))
    frame.copy = Mock(return_value=frame)
    cv2 = SimpleNamespace(
        drawMarker=Mock(),
        rectangle=Mock(),
        line=Mock(),
        resize=Mock(return_value=object()),
        cvtColor=Mock(return_value=frame),
        MARKER_CROSS=0,
        INTER_LINEAR=0,
        COLOR_BGR2RGB=0,
    )
    photo = Mock(side_effect=lambda image: object())
    monkeypatch.setitem(sys.modules, "cv2", cv2)
    monkeypatch.setitem(
        sys.modules,
        "PIL",
        SimpleNamespace(
            Image=SimpleNamespace(fromarray=Mock(return_value=frame)),
            ImageTk=SimpleNamespace(PhotoImage=photo),
        ),
    )
    app.canvas.delete = Mock()
    app.canvas.create_image = Mock()
    app.canvas.tag_lower = Mock()
    app.root = SimpleNamespace(after=Mock())
    app.capture_info = type(app.status)()
    app.drag_start, app.selection_time = None, 0.0
    metrics = SessionMetrics()
    session = SimpleNamespace(
        metrics=metrics,
        model_path=None,
        resolution=(200, 100),
        manual_engine="test",
        collector=None,
        errors=queue.Queue(),
        results=queue.Queue(),
        previews=queue.Queue(),
        selections=queue.Queue(),
        stop=threading.Event(),
        paused=threading.Event(),
        display_ack=threading.Event(),
        alive=lambda: False,
        finish=metrics.finish,
    )
    session.request_stop = session.stop.set
    app.session = session
    session.previews.put((now[0], frame))
    session.results.put((now[0], (100, 200), (10, 10, 30, 30, 0.9), 0.02, (0, 0, 80, 80), "test"))
    return app, frame, now, cv2, photo


def test_poll_reuses_pixels_but_refreshes_status_metrics_and_timer(preview_poll):
    app, frame, now, cv2, photo = preview_poll
    app.poll()
    first_photo = app.photo
    calls = [
        frame.copy,
        cv2.drawMarker,
        cv2.rectangle,
        cv2.line,
        cv2.resize,
        cv2.cvtColor,
        photo,
        app.canvas.delete,
        app.canvas.create_image,
    ]
    before = [call.call_count for call in calls]
    old_status, old_performance = app.status.get(), app.performance.get()
    # Quality, timing and subpixel movement affect labels, but not the drawn integer box.
    app.session.results.put(
        (10.0, (100, 200), (10.1, 10, 30, 30, 0.8), 0.04, (0, 0, 80, 80), "new")
    )
    app.session.metrics.discard("tracking_replaced")
    for _ in range(5):
        now[0] += 0.03
        app.poll()
    assert [call.call_count for call in calls] == before
    assert app.photo is first_photo
    assert app.status.get() != old_status and "품질 0.80" in app.status.get()
    assert "150ms 전" in app.status.get() and app.processing_time.get() == "40ms"
    assert app.performance.get() != old_performance
    assert app.session.metrics.snapshot()["counts"]["display"] == 1
    assert app.session.manual_displayed_at == 10.0
    assert app.root.after.call_count == 6
    assert all(1 <= call.args[0] <= 17 for call in app.root.after.call_args_list)
    assert all(call.args[1] == app.poll for call in app.root.after.call_args_list)


@pytest.mark.parametrize("state", ["live", "resized", "source-resized", "stalled", "resumed"])
def test_manual_drag_selects_only_the_freshly_displayed_frame(preview_poll, state):
    from unittest.mock import MagicMock, Mock

    app, original, now, cv2, _ = preview_poll
    app.canvas.create_rectangle = Mock(return_value=1)
    app.canvas.tag_lower = Mock()
    app.canvas.focus_set = Mock()
    pending_images, painted_images = [], []
    app.canvas.create_image.side_effect = lambda *args, **kwargs: pending_images.append(app.frame)
    app.canvas.update_idletasks = lambda: painted_images.append(pending_images.pop())
    original_shape = (480, 640, 3) if state == "source-resized" else original.shape
    original = MagicMock(shape=original_shape)
    app.session.previews.get_nowait()
    app.session.previews.put((now[0], original))
    app.poll()
    x, y = app.display_offset
    scale = app.display_scale
    app.begin_selection(SimpleNamespace(x=x + 20 * scale, y=y + 20 * scale))
    app.canvas.focus_set.assert_called_once_with()

    if state == "live":
        for _ in range(4):
            now[0] += 0.3
            app.session.previews.put((now[0], original))
            app.poll()
    now[0] += 1.3 if state in ("stalled", "resumed") else 0.1
    captured = now[0]
    latest_shape = (479, 640, 3) if state == "source-resized" else original_shape
    latest = MagicMock(shape=latest_shape)
    template = SimpleNamespace(std=lambda: 20)
    cv2.COLOR_BGR2GRAY = 6
    cv2.cvtColor.side_effect = lambda image, code: template if code == 6 else original
    if state != "stalled":
        app.session.previews.put((captured, latest))
        full_frame = (0, 0, latest_shape[1], latest_shape[0])
        app.session.results.put(
            (captured, latest_shape[:2], (10, 10, 30, 30, 0.9), 0.02, full_frame, "test")
        )
        if state == "resized":
            app.canvas.winfo_width = lambda: 80
        app.poll()
        assert app.frame is latest
    if state == "live":
        assert app.canvas.delete.call_args.args == ("preview",)
        assert app.canvas.tag_lower.call_args.args == ("preview",)
        assert app.session.manual_displayed_at is None
        # Mouse release can run before Tk's next idle redraw.
        assert painted_images == [original] * 5 + [latest]
        # A queued image the operator has not seen must not be used.
        app.session.previews.put((captured + 0.01, original))
        now[0] += 0.02

    app.end_selection(SimpleNamespace(x=x + 50 * scale, y=y + 50 * scale))
    assert app.drag_start is None
    assert app.session.manual_target_lost
    if state == "live":
        assert app.session.selections.get_nowait() == (template, (20, 20, 50, 50), latest, captured)
    else:
        assert app.session.selections.empty()


def test_small_preview_draws_crosshair_and_boxes_on_resized_frame(preview_poll):
    from unittest.mock import call

    app, frame, _, cv2, _ = preview_poll
    app.canvas.winfo_width = lambda: 81
    app.canvas.winfo_height = lambda: 50
    captured, shape, box, processing, _, method = app.session.results.get_nowait()
    app.session.results.put((captured, shape, box, processing, (0, 0, 80, 99), method))
    app.poll()

    frame.copy.assert_not_called()
    preview = cv2.resize.return_value
    cv2.resize.assert_called_once_with(frame, (81, 40), interpolation=cv2.INTER_LINEAR)
    cv2.drawMarker.assert_called_once_with(
        preview, (40, 20), (255, 255, 255), cv2.MARKER_CROSS, 8, 1
    )
    assert cv2.rectangle.call_args_list == [
        call(preview, (0, 0), (32, 39), (255, 180, 0), 1),
        call(preview, (4, 4), (12, 12), (80, 220, 80), 1),
    ]
    cv2.line.assert_called_once_with(preview, (40, 20), (8, 8), (80, 220, 80), 1)
    cv2.cvtColor.assert_called_once_with(preview, cv2.COLOR_BGR2RGB)
    assert app.display_offset == (0, 5)


def test_poll_updates_performance_label_once_and_only_when_text_changes(preview_poll):
    from unittest.mock import Mock

    app, _, _, _, _ = preview_poll
    app.performance.set = Mock(wraps=app.performance.set)
    command = SimpleNamespace(state="TRACK", saturated=True, pan_deg=0.0, tilt_deg=0.0)
    snapshot = Mock(side_effect=[command, command, None, command])
    app.session.pan_tilt = SimpleNamespace(nominal_ticks=True, snapshot=snapshot)
    collector = SimpleNamespace(samples=[], dropped=0, error=None)
    app.session.collector = collector

    app.poll()
    snapshot.assert_called_once_with(blocking=False)
    assert "모터 목표 TRACK" in app.performance.get()
    assert "범위 제한" in app.performance.get() and "저장 큐 누락 0" in app.performance.get()
    app.poll()
    assert app.performance.set.call_count == 1
    collector.dropped = 1
    app.poll()
    assert app.performance.set.call_count == 2 and "저장 큐 누락 1" in app.performance.get()
    assert "모터 목표" not in app.performance.get()
    app.poll()
    assert "모터 목표 TRACK" in app.performance.get()


@pytest.mark.parametrize("fps", [30, 60])
@pytest.mark.parametrize("render_ms", [3, 11])
def test_preview_cadence_includes_render_time_without_drift(preview_poll, fps, render_ms):
    app, frame, now, _, photo = preview_poll
    app.preview_fps.set(str(fps))
    started = now[0]

    def render(image):
        now[0] += render_ms / 1000
        return object()

    photo.side_effect = render
    for _ in range(180):
        if not app.session.previews.empty():
            app.session.previews.get_nowait()
        app.session.previews.put((now[0], frame))
        app.session.metrics.capture(now[0], frame.shape)
        app.poll()
        delay, callback = app.root.after.call_args.args
        assert 1 <= delay <= 34 and callback == app.poll
        now[0] += delay / 1000
    assert now[0] - started == pytest.approx(180 / fps, abs=0.0011)
    assert photo.call_count == app.session.metrics.snapshot()["counts"]["display"] == 180
    assert app.root.after.call_count == 180


def test_preview_overrun_keeps_one_timer_and_resumes_without_a_catchup_burst(preview_poll):
    app, _, now, _, photo = preview_poll

    def slow_render(image):
        now[0] += 0.1
        return object()

    photo.side_effect = slow_render
    app.poll()
    assert app.root.after.call_args.args == (1, app.poll)
    now[0] += 0.001
    app.poll()  # Cached pixels cost no render time; cadence resumes at the next slot.
    assert app.root.after.call_count == 2
    assert 15 <= app.root.after.call_args.args[0] <= 17


@pytest.mark.parametrize("fps", [30, 60])
def test_panel_scroll_limits_only_live_preview_until_input_stops(preview_poll, fps):
    from unittest.mock import Mock, call

    app, _, now, _, photo = preview_poll
    app.motor_panel = Mock()
    app.motor_panel.alive.return_value = True
    app.panel_view.yview = Mock()
    app.preview_fps.set(str(fps))
    app.poll()

    now[0] = 10.001
    app.scroll_panel("moveto", "0.8")
    assert app.scroll_controls(SimpleNamespace(num=4, delta=0)) == "break"
    assert app.panel_view.yview.call_args_list == [
        call("moveto", "0.8"),
        call("scroll", -1, "units"),
    ]

    next_frame = SimpleNamespace(shape=(100, 200, 3))
    next_frame.copy = Mock(return_value=next_frame)
    now[0] = 10.017 if fps == 60 else 10.034
    app.session.previews.put((now[0], next_frame))
    app.poll()
    if fps == 60:
        assert app.root.after.call_count == 2
        assert photo.call_count == 1 and app.frame is not next_frame
        assert app.session.previews.qsize() == 1
        now[0] = 10.034
        app.poll()
    assert photo.call_count == 2 and app.frame is next_frame

    before = photo.call_count
    now[0] = 10.112
    app.session.previews.put((now[0], next_frame))
    app.poll()
    now[0] = 10.128
    app.session.previews.put((now[0], next_frame))
    app.poll()
    assert photo.call_count == before + 2


def test_panel_scroll_keeps_preview_current_during_manual_selection(preview_poll):
    from unittest.mock import Mock

    app, frame, now, _, photo = preview_poll
    app.canvas.tag_lower = Mock()
    app.poll()
    app.drag_start = (10, 10)
    now[0] += 0.016
    app.panel_scroll_until = now[0] + 0.1
    app.session.previews.put((now[0], frame))

    app.poll()

    assert photo.call_count == 2
    assert app.session.previews.empty()
    assert app.last_display == now[0]
    assert app.drag_start == (10, 10)
    app.canvas.tag_lower.assert_called_once_with("preview")


@pytest.mark.parametrize(
    "resume",
    [
        "idle",
        "held thumb",
        "motor connection",
        "single manual port",
        "dual manual port",
        "manual drag",
    ],
)
def test_panel_scroll_pauses_preview_until_idle_or_needed(preview_poll, resume):
    from unittest.mock import Mock

    app, original, now, _, photo = preview_poll
    app.motor_panel = Mock()
    app.motor_panel.alive.return_value = False
    app.panel_view.yview = Mock()
    app.poll()

    now[0] = 10.02
    app.scroll_panel("moveto", "0.8")
    latest = SimpleNamespace(shape=(100, 200, 3))
    app.session.previews.put((now[0], latest))
    app.poll()
    assert app.frame is original and photo.call_count == 1
    assert "미리보기 대기" in app.observation_state.get()

    if resume == "held thumb":
        app.hold_panel_scroll(True)
        now[0] = 11.0
        app.poll()
        assert app.frame is original and photo.call_count == 1
        assert app.status.get() == "스크롤 중 · 미리보기 대기"
        assert app.processing_time.get() == "—"
        app.hold_panel_scroll(False)
        app.session.previews.get_nowait()
        app.session.previews.put((now[0], latest))
        now[0] += 0.15
    else:
        now[0] = 10.15 if resume == "idle" else 10.04
    if resume == "motor connection":
        app.motor_panel.alive.return_value = True
    elif resume in ("single manual port", "dual manual port"):
        from tools.servo0_manual_gui import Servo0Window
        from tools.servo01_manual_gui import Servo01Window

        panel = Servo0Window if resume == "single manual port" else Servo01Window
        app.pan_window = panel.__new__(panel)
        app.pan_window.link = SimpleNamespace(device=object())
    elif resume == "manual drag":
        app.drag_start = (40, 40)
    app.poll()

    assert app.frame is latest and photo.call_count == 2
    assert "미리보기 대기" not in app.observation_state.get()
    assert app.motor_panel.poll.call_count == (4 if resume == "held thumb" else 3)


@pytest.mark.parametrize("change", ["frame", "box", "region", "size", "loss", "clear", "expired"])
def test_poll_redraws_when_visible_content_changes(preview_poll, change):
    app, frame, now, cv2, photo = preview_poll
    app.poll()
    first_photo = app.photo
    if change == "frame":
        app.session.previews.put((10.1, frame))
        now[0] = 10.1
    elif change in ("box", "region", "loss"):
        result = list(app.result)
        if change == "box":
            result[2] = (20, 20, 40, 40, 0.9)
        elif change == "region":
            result[4] = (10, 10, 90, 90)
        else:
            result[2], result[4], result[5] = None, (0, 0, 200, 100), "재검색"
        app.session.results.put(tuple(result))
    elif change == "size":
        app.canvas.winfo_height = lambda: 600  # Same scale, different letterbox offset.
    elif change == "clear":
        app.clear()
    else:
        # The observation expires while the newer camera frame stays fresh.
        now[0] = 10.4
        app.session.previews.put((10.4, frame))
        app.poll()
        now[0] = 10.51
    before = photo.call_count
    rectangles, lines = cv2.rectangle.call_count, cv2.line.call_count
    app.poll()
    assert photo.call_count == before + 1 and app.photo is not first_photo
    assert cv2.resize.call_count == photo.call_count
    if change in ("loss", "clear", "expired"):
        assert cv2.rectangle.call_count == rectangles and cv2.line.call_count == lines
        assert app.observed.get() == "—  미관측"
        assert app.session.manual_displayed_at is None
    if change == "size":
        assert app.display_offset == (0, 140)
    app.poll()
    assert photo.call_count == before + 1


def test_poll_clears_stale_camera_and_renders_after_restart(preview_poll, monkeypatch):
    import tools.camera_gui as gui

    app, frame, now, _, photo = preview_poll
    app.poll()
    session = app.session
    now[0] = 10.51
    app.poll()
    assert app.frame is None and app.render_key is None
    assert "새 영상 대기" in app.status.get() and app.processing_time.get() == "—"
    cleared = app.canvas.delete.call_count
    now[0] += 0.03
    app.poll()
    assert app.canvas.delete.call_count == cleared
    session.previews.put((now[0], frame))
    app.poll()
    assert photo.call_count == 2
    app.stop()
    assert app.frame is None and app.render_key is None
    app.poll()
    assert app.session is None
    # A new session must repaint even if its test frame and timestamp match the old one.
    session.stop.clear()
    app.cameras["test"] = {"id": "test"}
    app.camera.set("test")
    monkeypatch.setattr(gui, "CameraSession", lambda *args, **kwargs: session)
    monkeypatch.setitem(sys.modules, "tkinter", SimpleNamespace(messagebox=None))
    app.start()
    session.previews.put((now[0], frame))
    app.poll()
    assert photo.call_count == 3
    app.panel_scroll_until = app.next_scroll_preview = now[0] + 0.1
    session.errors.put("입력 오류")
    session.metrics.fail("입력 오류")
    app.poll()
    assert app.session is None and app.frame is None and app.render_key is None
    assert app.status.get() == "입력 오류" and app.run_state.get() == "●  오류"
    assert photo.call_count == 3


@pytest.mark.parametrize("method", ["YOLO", "재검색", "재획득 확인 중 (1/3)"])
def test_video_poll_keeps_exact_frame_while_paused_and_restores_controls_at_eof(
    monkeypatch, camera_controls, method
):
    import tools.camera_gui as gui

    app = camera_controls
    frame = SimpleNamespace(shape=(100, 100, 3))
    from unittest.mock import Mock

    resize = Mock(return_value=object())
    app.canvas = SimpleNamespace(
        delete=lambda *a: None,
        winfo_width=lambda: 100,
        winfo_height=lambda: 100,
        create_image=lambda *a, **kw: None,
        create_text=lambda *a, **kw: None,
    )
    app.root = SimpleNamespace(after=lambda *a: None)
    app.capture_info = type(app.status)()
    app.drag_start, app.selection_time = None, 0.0
    metrics = SessionMetrics({"source_type": "video_test", "video_frame_count": 2})
    captured = metrics.started + 0.1
    metrics.capture(captured, frame.shape, video_time_s=0)
    monkeypatch.setattr(gui.time, "monotonic", lambda: captured + 100)
    session = SimpleNamespace(
        metrics=metrics,
        model_path="local.pt",
        collector=None,
        errors=queue.Queue(),
        results=queue.Queue(),
        previews=queue.Queue(),
        stop=threading.Event(),
        paused=threading.Event(),
        video_timestamp=0,
        video_displayed=0,
        display_ack=threading.Event(),
        alive=lambda: False,
        finish=metrics.finish,
    )
    session.results.put((captured, (100, 100), None, 1.0, (0, 0, 100, 100), method, frame, (0, 1)))
    app.session = session
    monkeypatch.setitem(
        sys.modules,
        "cv2",
        SimpleNamespace(
            drawMarker=lambda *a: None,
            resize=resize,
            cvtColor=lambda preview, *_: preview,
            MARKER_CROSS=0,
            INTER_LINEAR=0,
            COLOR_BGR2RGB=0,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "PIL",
        SimpleNamespace(
            Image=SimpleNamespace(fromarray=lambda x: x),
            ImageTk=SimpleNamespace(PhotoImage=lambda x: x),
        ),
    )
    app.poll()
    assert session.video_displayed == 1 and app.frame is frame
    assert session.display_ack.is_set()
    assert resize.call_count == 1
    assert app.actual_resolution.get() == "100×100"
    assert app.processing_time.get() == "1000ms"
    assert app.observed.get() == "—  미관측"
    if method != "YOLO":
        assert "추적 갱신 중단" in app.status.get()
        assert ("대상 소실" if method == "재검색" else method) in app.observation_state.get()
    # The next frame is in inference; its capture progress must not relabel the visible frame.
    session.video_timestamp = 9.0
    app.panel_scroll_until = app.next_scroll_preview = captured + 101
    metrics.capture(captured + 1, frame.shape, video_time_s=9.0)
    session.paused.set()
    before_performance = app.performance.get()
    app.poll()
    assert resize.call_count == 1
    assert app.performance.get() != before_performance
    assert app.frame is frame and "일시정지" in app.status.get()
    assert app.run_state.get() == "●  일시정지"
    assert "0.00초" in app.capture_info.get() and "1/2프레임" in app.status.get()
    session.results.put(
        (captured + 1, (100, 100), None, 1.0, (0, 0, 100, 100), "YOLO", frame, (9.0, 2))
    )
    app.poll()
    assert resize.call_count == 2 and session.video_displayed == 2
    assert "9.00초" in app.capture_info.get() and "2/2프레임" in app.status.get()
    session.metrics.settings["video_complete"] = True
    session.stop.set()
    app.poll()
    assert app.session is None and "영상 테스트 완료" in app.status.get()
    assert app.test_video_button.options["state"] == "normal"
    assert app.start_button.options["state"] == "disabled"  # Still no camera connected.
    assert app.pause_button.options["state"] == "disabled"
    assert app.processing_time.get() == "—" and app.observed.get() == "—  미관측"
    assert app.run_state.get() == "●  정지"


def test_source_selection_enables_video_start_without_a_camera(camera_controls):
    app, visible = camera_controls, []
    app.camera_row = SimpleNamespace(
        grid_remove=lambda: visible.append("hide-camera"),
        grid=lambda **kw: visible.append("camera"),
    )
    app.video_row = SimpleNamespace(
        grid_remove=lambda: visible.append("hide-video"), grid=lambda **kw: visible.append("video")
    )
    app.source.set("video")
    app.change_source()
    assert visible[-1] == "video" and app.start_button.options["state"] == "disabled"
    app.video_path = Path("local.mp4")
    app.change_source()
    assert app.start_button.options["state"] == "normal"
    app.source.set("camera")
    app.change_source()
    assert visible[-1] == "camera" and app.start_button.options["state"] == "disabled"
    app.cameras["usb"] = {"id": "usb"}
    app.change_source()
    assert app.start_button.options["state"] == "normal"
    app.session = object()
    before = visible.copy()
    app.change_source()
    assert visible == before


def test_choose_video_prepares_selection_without_starting_tracking(
    monkeypatch, camera_controls, tmp_path
):
    app, calls = camera_controls, []
    video = tmp_path / "로컬 드론.mp4"
    selected = [str(video)]
    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(filedialog=SimpleNamespace(askopenfilename=lambda **kw: selected[0])),
    )
    app.change_source = lambda: calls.append("source")
    app.start = lambda **kw: pytest.fail("Selecting a video must not open it")
    app.choose_video()
    assert app.source.get() == "video" and app.video_path == video
    assert app.video_name.get() == video.name and calls == ["source"]
    selected[0] = ""
    app.choose_video()
    assert app.video_path == video and calls == ["source"]
    app.session = object()
    selected[0] = "other.mp4"
    app.choose_video()
    assert app.video_path == video


def test_dashboard_start_routes_selected_input_and_applies_video_mode(camera_controls, tmp_path):
    app, calls = camera_controls, []
    app.start = lambda **kwargs: calls.append(kwargs)
    app.start_selected()
    assert calls == [{}]
    app.source.set("video")
    app.start_selected()
    assert calls == [{}]
    app.video_path = tmp_path / "local.mp4"
    app.start_selected()
    assert calls[-1] == {"video_path": app.video_path}
    assert app.mode.get() == "YOLO 자동 검출" and app.threshold.get() == "0.25"
    app.threshold.set("0.4")
    app.start_selected()
    assert app.threshold.get() == "0.4"


def test_advanced_settings_toggle_and_summary_follow_values(camera_controls):
    app, visible = camera_controls, []
    app.advanced_button = type(app.status)()
    app.advanced_fields = SimpleNamespace(
        winfo_manager=lambda: "grid" if visible else "",
        grid=lambda **kw: visible.append(True),
        grid_remove=lambda: visible.clear(),
    )
    app.toggle_advanced()
    assert visible and "⌄" in app.advanced_button.options["text"]
    app.toggle_advanced()
    assert not visible and "›" in app.advanced_button.options["text"]
    app.threshold.set("0.31")
    app.device.set("cuda")
    app.update_advanced_summary()
    assert app.advanced_summary.get() == "임계값 0.31 · 장치 CUDA\n화면 60fps"
    app.preview_fps.set("30")
    app.update_advanced_summary()
    assert app.advanced_summary.get().endswith("화면 30fps")


def test_sidebar_switches_panels_without_stopping_active_session(camera_controls):
    app, shown = camera_controls, []
    stopped = []
    app.session = object()
    app.motor_panel = SimpleNamespace(stop=lambda: stopped.append(True))
    for name in ("tracking_panel", "learning_panel"):
        setattr(
            app,
            name,
            SimpleNamespace(
                grid_remove=lambda: None,
                grid=lambda name=name, **kw: shown.append(name),
                focus_set=lambda: None,
            ),
        )
    app.page.set("learning")
    app.show_page()
    assert shown[-1] == "learning_panel" and app.heading.get() == "학습 · 평가"
    app.page.set("tracking")
    app.show_page()
    assert shown[-1] == "tracking_panel" and app.heading.get() == "드론 추적"
    assert app.session is not None and stopped == [True]


def test_recording_page_stops_tracking_and_waits_for_recording_before_restart(camera_controls):
    from unittest.mock import Mock

    from tools.video_recording import RecordingPage

    app = camera_controls
    app.session = SimpleNamespace(stop=threading.Event(), request_stop=Mock())
    app.motor_panel = Mock()
    app.recording_page = Mock(worker=None)
    app.page.set("recording")
    app.show_page()
    app.session.request_stop.assert_not_called()
    app.motor_panel.stop.assert_called_once()
    assert app.heading.get() == "동영상 촬영" and not app.input_idle
    app.recording_page.app = app
    RecordingPage.preview(app.recording_page)
    app.session.request_stop.assert_called_once()
    app.session = None
    app.recording_page.worker = object()
    app.tracking_panel, app.learning_panel = Mock(), Mock()
    app.page.set("tracking")
    app.show_page()
    app.recording_page.stop.assert_called_once()
    app.start()
    assert not app.input_idle and app.session is None
    app.recording_page.worker = None
    assert app.input_idle


@pytest.mark.parametrize("channels", [None, 1, 2])
def test_previous_commands_open_the_corresponding_panel_in_the_main_app(monkeypatch, channels):
    import tkinter
    from unittest.mock import Mock

    from tools import camera_gui, servo0_manual_gui, servo01_manual_gui

    root, app = Mock(), Mock()
    monkeypatch.setattr(tkinter, "Tk", lambda: root)
    constructor = Mock(return_value=app)
    monkeypatch.setattr(camera_gui, "CameraGUI", constructor)
    {None: camera_gui, 1: servo0_manual_gui, 2: servo01_manual_gui}[channels].main()
    constructor.assert_called_once_with(root)
    if channels is None:
        app.open_pan_control.assert_not_called()
    else:
        app.open_pan_control.assert_called_once_with(channels)
    root.mainloop.assert_called_once_with()


def test_manual_firmware_panels_share_main_window_and_release_control(camera_controls, monkeypatch):
    from unittest.mock import Mock

    from tools import servo0_manual_gui, servo01_manual_gui

    app = camera_controls
    app.motor_panel = Mock()
    app.manual_container = object()
    app.bind_panel_scroll = Mock()

    class Single:
        def __init__(self, parent, *, embedded):
            assert parent is app.manual_container and embedded
            self.body = object()
            self.close = Mock()

    class Dual(Single):
        pass

    monkeypatch.setattr(servo0_manual_gui, "Servo0Window", Single)
    monkeypatch.setattr(servo01_manual_gui, "Servo01Window", Dual)
    app.motor_panel.alive.return_value = True
    app.open_pan_control(1)
    assert app.pan_window is None
    app.motor_panel.alive.return_value = False
    app.open_pan_control(1)
    single = app.pan_window
    assert type(single) is Single
    app.open_pan_control(2)
    single.close.assert_called_once()
    dual = app.pan_window
    assert type(dual) is Dual
    app.open_pan_control(2)
    dual.close.assert_called_once()
    assert app.pan_window is None


@pytest.mark.parametrize("action", ["stop", "learning", "recording"])
def test_stopping_or_switching_page_closes_manual_panel(camera_controls, action):
    from unittest.mock import Mock

    app = camera_controls
    manual = app.pan_window = Mock()
    app.motor_panel = Mock()
    app.recording_page = Mock(worker=None)
    app.tracking_panel, app.learning_panel = Mock(), Mock()
    if action == "stop":
        app.stop()
    else:
        app.page.set(action)
        app.show_page()
    manual.close.assert_called_once()
    assert app.pan_window is None


def test_settings_unlock_restores_picker_readonly_state(camera_controls):
    app = camera_controls
    entry, combo, button = (type(app.status)() for _ in range(3))
    entry.winfo_class = lambda: "TEntry"
    combo.winfo_class = lambda: "TSpinbox"
    button.winfo_class = lambda: "Radiobutton"
    app.settings_widgets, app.source_buttons = [entry, combo], [button]
    app.lock_settings(True)
    assert all(w.options["state"] == "disabled" for w in (entry, combo, button))
    app.lock_settings(False)
    assert combo.options["state"] == "readonly"
    assert entry.options["state"] == button.options["state"] == "normal"


def test_centered_preview_selection_uses_original_coordinates(monkeypatch, camera_controls):
    app = camera_controls
    frame = SimpleNamespace(shape=(100, 200, 3))
    patches = []

    class Frame:
        shape = frame.shape

        def __getitem__(self, slices):
            patches.append(slices)
            return SimpleNamespace(std=lambda: 20)

    app.frame = Frame()
    app.display_offset, app.display_scale = (80, 40), 2
    app.last_display, app.drag_start, app.selection_time = 10.0, None, 0.0
    monkeypatch.setattr("tools.camera_gui.time.monotonic", lambda: 10.02)
    app.session = SimpleNamespace(model_path=None, selections=queue.Queue(maxsize=1))
    stopped = []
    app.motor_panel = SimpleNamespace(stop_tilt_tracking=lambda: stopped.append(True))
    app.canvas.create_rectangle = lambda *a, **kw: 1
    monkeypatch.setitem(
        sys.modules, "cv2", SimpleNamespace(COLOR_BGR2GRAY=0, cvtColor=lambda a, b: a)
    )
    app.begin_selection(SimpleNamespace(x=70, y=60))
    assert app.drag_start is None and not stopped  # Letterbox margin.
    app.begin_selection(SimpleNamespace(x=100, y=60))
    assert app.session.manual_displayed_at is None and stopped == [True]
    app.end_selection(SimpleNamespace(x=180, y=120))
    selected = app.session.selections.get_nowait()
    assert selected[1] == (10, 10, 50, 40)
    assert patches == [(slice(10, 40), slice(10, 50))]
    assert app.drag_start is None


def test_manual_panel_preserves_click_and_small_target_selection(monkeypatch, camera_controls):
    app = camera_controls

    class Frame:
        shape = (1080, 1920, 3)

        def __getitem__(self, _slices):
            return SimpleNamespace(std=lambda: 20)

    app.frame = Frame()
    app.pan_window = object()
    monkeypatch.setattr("tools.camera_gui.time.monotonic", lambda: 10.02)
    app.display_offset, app.display_scale = (0, 0), 0.36
    app.last_display, app.drag_start, app.selection_time = 10.0, None, 0.0
    app.session = SimpleNamespace(model_path=None, selections=queue.Queue(maxsize=1))
    app.canvas.create_rectangle = lambda *a, **kw: 1
    monkeypatch.setitem(
        sys.modules, "cv2", SimpleNamespace(COLOR_BGR2GRAY=0, cvtColor=lambda a, b: a)
    )
    app.result = object()
    previous_result = app.result
    app.begin_selection(SimpleNamespace(x=100, y=100))
    app.end_selection(SimpleNamespace(x=100, y=100))
    assert app.session.selections.empty() and app.result is previous_result
    app.begin_selection(SimpleNamespace(x=100, y=100))
    app.end_selection(SimpleNamespace(x=105, y=105))
    assert app.session.selections.get_nowait()[1] == (277, 277, 291, 291)


def test_observation_badge_clears_after_stop(camera_controls):
    app = camera_controls
    app.set_observation("대상 추적 중", "#46df98")
    assert app.observed.get() == "●  관측 중"
    assert app.preview_badge.options["foreground"] == "#46df98"
    app.stop()
    assert app.observed.get() == "—  미관측"
    assert app.processing_time.get() == "—"
    assert app.clear_button.options["state"] == app.stop_button.options["state"] == "disabled"


def test_label_editor_opens_once_and_reuses_existing_window(monkeypatch, camera_controls):
    import tools.label_editor as labels

    app, created, lifted = camera_controls, [], []
    app.root = object()
    window = SimpleNamespace(winfo_exists=lambda: True, lift=lambda: lifted.append(True))

    def create(parent):
        created.append(parent)
        return SimpleNamespace(window=window)

    monkeypatch.setattr(labels, "LabelEditor", create)
    app.edit_labels()
    app.edit_labels()
    assert created == [app.root] and lifted == [True]
    window.winfo_exists = lambda: False
    app.edit_labels()
    assert created == [app.root, app.root]
    app.closing = True
    app.edit_labels()
    assert len(created) == 2


def test_main_close_preserves_unsaved_labels_when_editor_cancels(camera_controls):
    app, destroyed = camera_controls, []
    app.root = SimpleNamespace(destroy=lambda: destroyed.append(True))
    app.label_editor = SimpleNamespace(
        window=SimpleNamespace(winfo_exists=lambda: True), request_close=lambda: False
    )
    app.close()
    assert not app.closing and not app.video_cancel.is_set() and not destroyed
    app.label_editor.request_close = lambda: True
    app.close()
    assert app.closing and app.video_cancel.is_set() and destroyed == [True]


def test_training_window_reuses_one_window_and_tracks_active_camera(monkeypatch, camera_controls):
    import tools.training_gui as training

    app, created = camera_controls, []
    app.root = object()
    view = SimpleNamespace(winfo_exists=lambda: True, lift=lambda: created.append("lift"))

    def create(parent, can_run):
        created.append(can_run)
        return SimpleNamespace(window=view, process=None)

    monkeypatch.setattr(training, "TrainingWindow", create)
    app.train_labels()
    assert created[0]() is True
    app.session = object()
    assert created[0]() is False
    app.train_labels()
    assert created[-1] == "lift"
    view.winfo_exists = lambda: False
    app.train_labels()
    assert len(created) == 3


def test_main_close_waits_for_training_and_honors_cancel(camera_controls):
    app, calls = camera_controls, []
    app.root = SimpleNamespace(
        after=lambda *a: calls.append(a), destroy=lambda: calls.append("destroy")
    )
    app.training_window = SimpleNamespace(
        window=SimpleNamespace(winfo_exists=lambda: True),
        closing=False,
        request_close=lambda: False,
    )
    app.close()
    assert not app.closing and not app.video_cancel.is_set() and calls == []
    app.training_window.closing = True
    app.close()
    assert calls[-1] == (50, app.close) and not app.closing
    app.training_window.window.winfo_exists = lambda: False
    app.close()
    assert app.closing and calls[-1] == "destroy"


def test_training_job_prevents_tracking_and_video_import(monkeypatch, camera_controls):
    app, errors = camera_controls, []
    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(
            messagebox=SimpleNamespace(showerror=lambda *a, **kw: errors.append(a)),
            filedialog=object(),
        ),
    )
    app.training_window = SimpleNamespace(process=object())
    app.start()
    app.import_video()
    assert len(errors) == 2 and app.session is None and app.video_thread is None


def test_field_camera_orientation_preserves_manual_override_on_refresh(camera_controls):
    from tools.pretrained_drone import FIELD_CAMERA

    app = camera_controls
    app.cameras = {"usb": {"name": FIELD_CAMERA}, "mac": {"name": "Mac camera"}}
    app.camera.set("usb")
    app.camera_changed()
    assert app.flip_vertical.get()
    app.flip_vertical.set(False)
    app.camera_changed()
    assert not app.flip_vertical.get()
    app.camera.set("mac")
    app.camera_changed()
    assert not app.flip_vertical.get()


def test_yolo_trace_records_candidates_selection_confirmation_and_flip(run_yolo_frames):
    box = (100, 150, 130, 180, 0.9)
    rows = [(0.04 * i, [] if i == 0 else [box], 0.001, (480, 640, 3)) for i in range(5)]
    _, frames = run_yolo_frames(rows, video=True, flip_vertical=True)
    assert frames[0]["yolo"] == {
        "stage": "no_candidate",
        "max_raw_candidates": 0,
        "max_eligible_candidates": 0,
        "selected_box": None,
    }
    assert frames[-2]["yolo"]["stage"] == frames[-1]["yolo"]["stage"] == "confirmed"
    assert frames[1]["yolo"]["stage"] == "confirming" and frames[1]["box"] is None
    assert (
        frames[1]["yolo"]["max_raw_candidates"] == frames[1]["yolo"]["max_eligible_candidates"] == 1
    )
    assert list(frames[1]["yolo"]["selected_box"]) == frames[-1]["box"]
