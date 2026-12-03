import json
import queue
import shutil
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from tools.tracking_metrics import SessionMetrics, validate_record
from tools.tracking_recording import TrackingRecording


@pytest.mark.parametrize("disconnect", [False, True])
def test_live_session_finalizes_the_pair_on_stop_and_camera_loss(tmp_path, monkeypatch, disconnect):
    from tools.camera_gui import CameraSession

    frame = np.zeros((48, 64, 3), np.uint8)
    frame[-12:] = 220
    processed = threading.Event()
    release = threading.Event()
    opened = []

    @contextmanager
    def camera(source, size, fps):
        opened.append(source)
        sent = False

        def read():
            nonlocal sent
            if sent:
                assert release.wait(4)
                return (False, None) if disconnect else (True, frame)
            sent = True
            return True, frame

        yield SimpleNamespace(read=read)

    original = SessionMetrics.processed

    def mark(*args, **kwargs):
        original(*args, **kwargs)
        processed.set()

    monkeypatch.setattr("tools.camera_gui.camera_input", camera)
    monkeypatch.setattr("tools.camera_gui.create_manual_tracker", lambda *args: None)
    monkeypatch.setattr(SessionMetrics, "processed", mark)
    session = CameraSession(0, None, 0.65, "cpu", flip_vertical=True, recording_parent=tmp_path)
    try:
        assert processed.wait(4)
        if not disconnect:
            session.request_stop()
    finally:
        release.set()
        for worker in session.threads:
            worker.join(4)
    assert opened == [0] and not session.alive()
    session.finish()
    root = tmp_path / f"tracking-{session.metrics.session_id}"
    report = json.loads((root / "measurement.json").read_text("utf-8"))
    assert report["status"] == ("failed" if disconnect else "completed")
    info = report["settings"]["tracking_recording"]
    assert not info["error"] and report["frames"][0]["processed"]
    assert info["exact_frames"] == len(review_frames(root))
    video = cv2.VideoCapture(str(root / info["video"]))
    try:
        ok, saved = video.read()
        assert ok and saved[:8].mean() > 200 and saved[-8:].mean() < 10
    finally:
        video.release()


def review_frames(root):
    html = (root / "review.html").read_text("utf-8")
    rows = html.split("const frames = [\n")[1].split("];", 1)[0].splitlines()
    return [json.loads(row.rstrip(",")) for row in rows if row]


def test_player_moves_forward_from_playback_position_without_frame_callbacks():
    node = shutil.which("node")
    if not node:
        pytest.skip("검토 화면 스크립트 실행에는 Node가 필요합니다.")
    template = Path(__file__).resolve().parents[1] / "tools" / "tracking_review.html"
    script = template.read_text("utf-8").split("<script>")[1].split("</script>")[0]
    frames = [
        [s, s + 1, s / 10, None if s in (20, 60) else [1, 2, 5, 6]] for s in (0, 20, 30, 60, 70)
    ]
    script = (
        script.replace("__FPS__", "10")
        .replace("__WARNING_JSON__", '""')
        .replace("/* FRAME DATA */", json.dumps(frames)[1:-1])
    )
    dom = """
const assert = require('node:assert/strict');
const elements = {};
const document = {getElementById(id) {return elements[id] ??= {style:{}};}};
elements.video = {duration:8, videoWidth:20, videoHeight:20, currentTime:0, paused:true,
  addEventListener(name, cb){this[name+'Handler'] = cb;}, pause(){this.paused=true;}};
"""
    checks = """
draw(0);
for (const [name, target] of [['lost', 60], ['found', 70]]) {
  video.paused=false; video.currentTime=5; video.playHandler();
  assert.equal(box.hidden, true);
  el(name).onclick();
  assert.equal(video.currentTime, (target+0.5)/fps);
}
"""
    subprocess.run(
        [node, "-"], input=dom + script + checks, encoding="utf-8", check=True, timeout=5
    )


def test_same_exposure_maps_to_decoded_image_and_box_after_a_long_pause(tmp_path, monkeypatch):
    monkeypatch.setattr("tools.tracking_metrics.MAX_RECORDS", 1)
    metrics = SessionMetrics({"source_type": "camera", "flip_vertical": True})
    recorder = metrics.recording = TrackingRecording(tmp_path, metrics, 10)
    for i, elapsed in enumerate([0.1, 0.3, 7.5]):
        frame = np.zeros((48, 64, 3), np.uint8)
        frame[:12] = (i + 1) * 70
        at = metrics.started + elapsed
        recorder.capture(metrics.capture(at, frame.shape), at, frame)
        if i != 2:
            metrics.processed(
                i + 1,
                at,
                at,
                at + 0.01,
                (2, 36, 16, 48) if i == 0 else None,
                "YOLO" if i == 0 else "재검색",
            )
    recorder.write_journal(())
    recorder.write_video(SimpleNamespace(is_alive=lambda: False))
    metrics.finish()
    recorder.finish(metrics)
    info = metrics.settings["tracking_recording"]
    assert info["error"] is None and info["compressed_gaps"] == 1
    report = json.loads((recorder.root / "measurement.json").read_text("utf-8"))
    rows = validate_record(report)
    assert len(metrics.frames) == 1
    assert [r["video_frame"] for r in rows] == [0, 2, 3]
    assert [r["video_time_s"] for r in rows] == [0, 0.2, 0.3]
    assert rows[-1]["timestamp_s"] == pytest.approx(7.5)
    assert rows[0]["box"] == [2, 36, 16, 48] and rows[1]["processed"] and not rows[2]["processed"]
    assert [f[3] for f in review_frames(recorder.root)] == [[2, 0, 16, 12], None, False]
    capture = cv2.VideoCapture(str(recorder.root / info["video"]))
    try:
        for value in (70, 70, 140, 210):
            ok, image = capture.read()
            assert ok and image[4:8].mean() == pytest.approx(value, abs=8)
            assert image[-8:].mean() < 8
        assert not capture.read()[0]
    finally:
        capture.release()


def test_busy_encoder_retains_measurements_beyond_6000_without_borrowing_an_image(tmp_path):
    metrics = SessionMetrics({"source_type": "camera"})
    recorder = metrics.recording = TrackingRecording(tmp_path, metrics, 30)
    frame = np.zeros((48, 64, 3), np.uint8)
    for i in range(6005):
        if i % 1000 == 0:
            recorder.write_journal(())
        at = metrics.started + (i + 1) / 30
        recorder.capture(metrics.capture(at, frame.shape), at, frame)
        if i in (2, 6004):
            metrics.processed(
                i + 1, at, at, at + 0.02, (0, 0, 6, 6), "YOLO", yolo={"stage": "confirmed"}
            )
    recorder.write_journal(())
    recorder.write_video(SimpleNamespace(is_alive=lambda: False))
    metrics.finish()
    recorder.finish(metrics)
    report = json.loads((recorder.root / "measurement.json").read_text("utf-8"))
    rows = validate_record(report)
    info = report["settings"]["tracking_recording"]
    assert info["error"] is None and info["queue_drops"] == 6002
    assert info["exact_frames"] == len(review_frames(recorder.root)) == 3
    assert len(metrics.frames) == 6000 and len(rows) == 6005
    assert rows[-1]["frame_id"] == 6005 and rows[-1]["yolo"]["stage"] == "confirmed"
    assert rows[-1]["video_time_s"] is None and rows[-1]["video_frame"] is None
    assert rows[-1]["box"] == [0, 0, 6, 6]


def test_encoder_failure_keeps_measurements_and_a_new_run_uses_another_directory(tmp_path):
    metrics = SessionMetrics({"source_type": "camera"})
    recorder = metrics.recording = TrackingRecording(tmp_path, metrics, 30)
    frame = np.zeros((11, 15, 3), np.uint8)
    at = metrics.started + 0.1
    recorder.capture(metrics.capture(at, frame.shape), at, frame)
    recorder.write_journal(())
    recorder.write_video(SimpleNamespace(is_alive=lambda: False))
    metrics.finish()
    recorder.finish(metrics)
    report = json.loads((recorder.root / "measurement.json").read_text("utf-8"))
    assert "짝수" in report["settings"]["tracking_recording"]["error"]
    assert validate_record(report)[0]["video_frame"] is None and not review_frames(recorder.root)
    with pytest.raises(FileExistsError):
        TrackingRecording(tmp_path, metrics, 30)
    other = SessionMetrics({"source_type": "camera"})
    second = TrackingRecording(tmp_path, other, 30)
    second.write_video(SimpleNamespace(is_alive=lambda: False))
    other.finish()
    second.finish(other)
    assert second.root != recorder.root and "프레임이 없습니다" in second.error


def test_faster_camera_keeps_real_playback_time_and_all_decisions(tmp_path):
    metrics = SessionMetrics({"source_type": "camera"})
    recorder = metrics.recording = TrackingRecording(tmp_path, metrics, 30)
    recorder.images = queue.Queue(maxsize=60)
    for i in range(60):
        at = metrics.started + 0.1 + i / 60
        frame = np.full((48, 64, 3), 10 + 3 * i, dtype=np.uint8)
        recorder.capture(metrics.capture(at, frame.shape), at, frame)
        metrics.processed(i + 1, at, at, at + 0.005, None, "재검색")
    recorder.write_journal(())
    recorder.write_video(SimpleNamespace(is_alive=lambda: False))
    metrics.finish()
    recorder.finish(metrics)
    report = json.loads((recorder.root / "measurement.json").read_text("utf-8"))
    info = report["settings"]["tracking_recording"]
    rows = validate_record(report)
    assert len(rows) == 60 and info["error"] is None
    assert 30 <= info["video_frames"] <= 31
    assert info["rate_skips"] == 60 - info["exact_frames"] and info["queue_drops"] == 0
    video = cv2.VideoCapture(str(recorder.root / info["video"]))
    try:
        for r in rows:
            assert r["processed"]
            if r["video_frame"] is not None:
                assert abs(r["video_time_s"] - (r["timestamp_s"] - 0.1)) <= 1 / 30
                video.set(cv2.CAP_PROP_POS_FRAMES, r["video_frame"])
                ok, frame = video.read()
                assert ok and frame.mean() == pytest.approx(10 + 3 * (r["frame_id"] - 1), abs=8)
    finally:
        video.release()


@pytest.mark.parametrize("journal_capacity", [2, 3])
def test_full_measurement_queue_saves_reviewable_prefix_and_marks_unknown_outcome(
    tmp_path, journal_capacity
):
    metrics = SessionMetrics({"source_type": "camera"})
    recorder = metrics.recording = TrackingRecording(tmp_path, metrics, 30)
    recorder.entries = queue.Queue(maxsize=journal_capacity)
    frame = np.zeros((48, 64, 3), np.uint8)
    for i in range(3):
        at = metrics.started + (i + 1) / 30
        recorder.capture(metrics.capture(at, frame.shape), at, frame)
        metrics.processed(i + 1, at, at, at + 0.01, (1, 1, 8, 8), "YOLO")
    recorder.write_journal(())
    recorder.write_video(SimpleNamespace(is_alive=lambda: False))
    metrics.finish()
    recorder.finish(metrics)
    report = json.loads((recorder.root / "measurement.json").read_text("utf-8"))
    assert report["status"] == "failed" and report["performance"]["truncated"]
    expected_rows = journal_capacity - 1
    assert report["performance"]["recorded_frames"] == len(report["frames"]) == expected_rows
    assert report["performance"]["counts"]["capture"] == 3
    frames = review_frames(recorder.root)
    info = report["settings"]["tracking_recording"]
    assert (
        info["encoded_source_frames"] == 2 and info["exact_frames"] == len(frames) == expected_rows
    )
    assert frames[0][3] == [1, 1, 8, 8]
    if journal_capacity == 3:
        assert (
            report["frames"][1]["observation_missing"] and report["frames"][1]["video_frame"] == 1
        )
        assert type(frames[1][3]) is int and frames[1][3] == 0
    assert report["settings"]["tracking_recording"]["error"]
    with pytest.raises(ValueError, match="정상 종료"):
        validate_record(report)


def test_slow_recording_finalization_preserves_camera_end_metrics(tmp_path, monkeypatch):
    from tools.camera_gui import CameraSession

    metrics = SessionMetrics({"source_type": "camera"})
    recorder = metrics.recording = TrackingRecording(tmp_path, metrics, 30)
    frame = np.zeros((48, 64, 3), np.uint8)
    at = metrics.started + 0.5
    recorder.capture(metrics.capture(at, frame.shape), at, frame)
    metrics.processed(1, at, at, at + 0.01, None, "재검색")
    recorder.worker_ends.extend([at, at + 0.02])
    recorder.write_journal(())
    recorder.write_video(SimpleNamespace(is_alive=lambda: False))
    monkeypatch.setattr("tools.tracking_metrics.time", SimpleNamespace(monotonic=lambda: at + 3))
    session = CameraSession.__new__(CameraSession)
    session.metrics, session.collector = metrics, None
    session.finish()
    report = json.loads((recorder.root / "measurement.json").read_text("utf-8"))
    final = report["performance"]
    assert final["duration_s"] == pytest.approx(0.52)
    assert final["fps"]["process"] > 0 and final["processing_ms"]["p50"] == pytest.approx(10)


def test_same_capture_time_keeps_video_and_box_on_their_own_frames(tmp_path):
    metrics = SessionMetrics({"source_type": "camera"})
    recorder = metrics.recording = TrackingRecording(tmp_path, metrics, 30)
    at = metrics.started + 0.1
    for shade in (30, 220):
        frame = np.full((48, 64, 3), shade, dtype=np.uint8)
        frame_id = metrics.capture(at, frame.shape)
        recorder.capture(frame_id, at, frame)
    box = (3, 4, 12, 13)
    metrics.processed(frame_id, at, at, at + 0.01, box, "YOLO")
    recorder.write_journal(())
    recorder.write_video(SimpleNamespace(is_alive=lambda: False))
    metrics.finish(at + 0.02)
    recorder.finish(metrics)
    report = json.loads((recorder.root / "measurement.json").read_text("utf-8"))
    first, second = validate_record(report)
    assert first["timestamp_s"] == second["timestamp_s"]
    assert (first["frame_id"], first["video_frame"], first["processed"], first["box"]) == (
        1,
        0,
        False,
        None,
    )
    assert (second["frame_id"], second["video_frame"], second["processed"], second["box"]) == (
        2,
        None,
        True,
        list(box),
    )
    assert [r["box"] for r in metrics.report()["frames"]] == [None, list(box)]
    assert review_frames(recorder.root)[0][3] is False
    video = cv2.VideoCapture(str(recorder.root / recorder.video_name))
    try:
        ok, image = video.read()
        assert ok and image.mean() == pytest.approx(30, abs=6)
        assert not video.read()[0]
    finally:
        video.release()
