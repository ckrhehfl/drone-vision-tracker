"""Save the live input and its tracking decisions on the same capture clock."""

import json
import queue
from contextlib import ExitStack
from pathlib import Path


class TrackingRecording:
    def __init__(self, parent, metrics, fps):
        self.root = Path(parent) / f"tracking-{metrics.session_id}"
        self.root.mkdir()
        self.started = metrics.started
        self.fps = fps
        self.images = queue.Queue(maxsize=3)
        self.entries = queue.Queue(maxsize=4096)
        self.video_name = "camera.mp4"
        self.origin = None
        self.last_slot = -1
        self.worker_ends = []
        self.rate_skips = 0
        self.cut_slots = self.cuts = 0
        self.written = self.exact = self.queue_drops = 0
        self.error = None
        self.journal_error = None
        with ExitStack() as opened:
            self.captures, self.observations = [
                opened.enter_context((self.root / name).open("x+", encoding="utf-8"))
                for name in (".captures.jsonl", ".observations.jsonl")
            ]
            self.files = opened.pop_all()

    def capture(self, frame_id, captured, frame):
        if self.journal_error:
            return
        if self.origin is None:
            self.origin = captured
        slot = round((captured - self.origin) * self.fps) - self.cut_slots
        # Keep later evidence after a camera stall without encoding minutes of frozen video.
        cut = slot - self.last_slot - 1 if slot - self.last_slot - 1 > 2 * self.fps else 0
        slot -= cut
        exact = None
        if slot <= self.last_slot:
            self.rate_skips += 1
        elif not self.error:
            try:
                self.images.put_nowait((slot, frame))
                self.last_slot = exact = slot
                self.cut_slots += cut
                self.cuts += bool(cut)
            except queue.Full:
                self.queue_drops += 1
        height, width = frame.shape[:2]
        self._log(self.captures, [frame_id, captured, width, height, exact])

    def observed(self, captured, values):
        self._log(self.observations, [captured, values])

    def _log(self, file, row):
        if not self.journal_error:
            try:
                self.entries.put_nowait((file, row))
            except queue.Full:
                self.journal_error = "저장 장치가 밀려 전체 측정 기록을 저장하지 못했습니다."

    def write_journal(self, producers):
        try:
            while any(worker.is_alive() for worker in producers) or not self.entries.empty():
                try:
                    file, row = self.entries.get(timeout=0.05)
                except queue.Empty:
                    continue
                file.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
        except (OSError, ValueError) as exc:
            self.journal_error = str(exc)

    def write_video(self, producer):
        import cv2

        writer = previous = None
        try:
            while producer.is_alive() or not self.images.empty():
                try:
                    slot, frame = self.images.get(timeout=0.05)
                except queue.Empty:
                    continue
                if writer is None:
                    height, width = frame.shape[:2]
                    if height % 2 or width % 2:
                        raise ValueError("영상 가로·세로가 짝수여야 합니다.")
                    for codec, name in (
                        ("avc1", "camera.mp4"),
                        ("VP80", "camera.webm"),
                        ("mp4v", "camera.mp4"),
                    ):
                        path = self.root / name
                        writer = cv2.VideoWriter(
                            str(path), cv2.VideoWriter_fourcc(*codec), self.fps, (width, height)
                        )
                        if writer.isOpened():
                            self.video_name = name
                            break
                        writer.release()
                        path.unlink(missing_ok=True)
                    else:
                        raise OSError("영상 녹화를 시작할 수 없습니다.")
                if frame.shape[:2] != (height, width):
                    raise ValueError("녹화 도중 카메라 해상도가 바뀌었습니다.")
                for _ in range(self.written, slot):
                    writer.write(previous)
                writer.write(frame)
                previous = frame
                self.written = slot + 1
                self.exact += 1
        except Exception as exc:
            self.error = str(exc)
        finally:
            if writer is not None:
                writer.release()
        if not self.written:
            self.error = self.error or "저장된 카메라 프레임이 없습니다."
            return
        check = cv2.VideoCapture(str(self.root / self.video_name))
        try:
            if not (
                check.isOpened()
                and check.get(cv2.CAP_PROP_FRAME_COUNT) == self.written
                and abs(check.get(cv2.CAP_PROP_FPS) - self.fps) < 0.01
                and check.set(cv2.CAP_PROP_POS_FRAMES, self.written - 1)
                and check.grab()
            ):
                raise OSError(
                    "저장된 영상의 프레임 수·시간 또는 마지막 장면을 확인하지 못했습니다."
                )
        finally:
            check.release()

    def rows(self):
        self.captures.seek(0)
        self.observations.seek(0)
        observations = map(json.loads, self.observations)
        observed = next(observations, None)
        for line in self.captures:
            frame_id, captured, width, height, slot = json.loads(line)
            if observed and observed[0] < captured:
                raise ValueError("측정 기록에 대응하는 수신 프레임이 없습니다.")
            row = {
                "frame_id": frame_id,
                "timestamp_s": captured - self.started,
                "width": width,
                "height": height,
                "processed": False,
                "box": None,
                "completed_s": None,
                "method": None,
                "video_frame": slot if slot is not None and slot < self.written else None,
                "video_time_s": None,
            }
            if row["video_frame"] is not None:
                row["video_time_s"] = slot / self.fps
            matched = observed and observed[0] == captured
            if matched:
                row.update(observed[1])
            elif self.journal_error and observed is None:
                row["observation_missing"] = True
            yield row
            if matched:
                observed = next(observations, None)
        if observed:
            raise ValueError("마지막 측정에 대응하는 수신 프레임이 없습니다.")

    def finish(self, metrics):
        info = {
            "directory": str(self.root),
            "video": self.video_name,
            "fps": self.fps,
            "start_timestamp_s": self.origin - self.started if self.origin is not None else None,
            "video_frames": self.written,
            "encoded_source_frames": self.exact,
            "exact_frames": 0,
            "queue_drops": self.queue_drops,
            "rate_skips": self.rate_skips,
            "compressed_gaps": self.cuts,
            "error": self.journal_error or self.error,
        }
        metrics.settings["tracking_recording"] = info
        try:
            with self.files:
                report = metrics.report()
                report.pop("frames")
                counts = report["performance"]["counts"]
                template = Path(__file__).with_name("tracking_review.html").read_text("utf-8")
                header, footer = template.split("/* FRAME DATA */")
                header = (
                    header.replace("__FPS__", str(self.fps))
                    .replace("__VIDEO__", self.video_name)
                    .replace(
                        "__COVERAGE__",
                        f"수신 {counts.get('capture', 0):,}프레임"
                        f" · 저장한 카메라 프레임 {self.exact:,}장",
                    )
                )
                measurement = self.root / "measurement.json"
                review = self.root / "review.html"
                partial = measurement.with_suffix(".json.part")
                preview = review.with_suffix(".html.part")
                with (
                    partial.open("x", encoding="utf-8") as data,
                    preview.open("x", encoding="utf-8") as page,
                ):
                    data.write('{"frames":[\n')
                    page.write(header)
                    received = processed = visible = 0
                    rows = self.rows()
                    while True:
                        try:
                            row = next(rows, None)
                        except (OSError, ValueError) as exc:
                            self.journal_error = str(exc)
                            break
                        if row is None:
                            break
                        if received + 1 != row["frame_id"]:
                            self.journal_error = "수신 프레임 번호가 누락됐습니다."
                            break
                        received += 1
                        processed += row["processed"]
                        if received > 1:
                            data.write(",\n")
                        data.write(json.dumps(row, ensure_ascii=False, allow_nan=False))
                        if row["video_frame"] is None:
                            continue
                        box = row["box"]
                        if box and metrics.settings.get("flip_vertical"):
                            x1, y1, x2, y2 = box
                            box = [x1, row["height"] - y2, x2, row["height"] - y1]
                        # Only numbers, null and false are embedded in the local player.
                        entry = [
                            row["video_frame"],
                            received,
                            row["timestamp_s"],
                            0
                            if row.get("observation_missing")
                            else box
                            if row["processed"]
                            else False,
                        ]
                        page.write(json.dumps(entry, allow_nan=False) + ",\n")
                        visible += 1
                    if (received, processed, visible) != (
                        counts.get("capture", 0),
                        counts.get("process", 0),
                        self.exact,
                    ):
                        self.journal_error = (
                            self.journal_error or "영상과 측정 기록 일부가 누락됐습니다."
                        )
                    if self.journal_error:
                        info["error"] = self.journal_error
                        report.update(status="failed", error=self.journal_error)
                    info["exact_frames"] = visible
                    report["performance"].update(
                        recorded_frames=received, truncated=bool(self.journal_error)
                    )
                    data.write(
                        "\n]," + json.dumps(report, ensure_ascii=False, allow_nan=False)[1:] + "\n"
                    )
                    warning = info["error"] or report["error"] or ""
                    page.write(
                        footer.replace(
                            "__WARNING_JSON__", json.dumps(warning).replace("<", "\\u003c")
                        )
                    )
                partial.replace(measurement)
                preview.replace(review)
            if not self.journal_error:
                for file in (self.captures, self.observations):
                    Path(file.name).unlink()
        except (OSError, ValueError) as exc:
            info["error"] = str(exc)
