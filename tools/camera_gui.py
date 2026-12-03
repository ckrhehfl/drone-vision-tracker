"""Local camera tracking with opt-in still collection and explicit motor commissioning."""

import hashlib
import json
import math
import queue
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from itertools import combinations
from pathlib import Path

from tools.coreml_detector import coreml_ready, supports_coreml
from tools.frame_collection import FrameCollector
from tools.pan_tilt import DEFAULT_MAX_FRAME_AGE_S, PanTiltController
from tools.pretrained_drone import (
    FIELD_CAMERA,
    camera_backgrounds,
    installed_field_model,
    installed_model,
)
from tools.tracking_metrics import (
    SessionMetrics,
    evaluate,
    evaluation_text,
    performance_text,
)

MAX_AGE_S = 0.5  # Preview cutoff, not the project's 100 ms control performance target.
YOLO_ACQUISITION_CONFIDENCE = 0.50
PANEL_SCROLL_IDLE_S = 0.12
SCROLL_PREVIEW_INTERVAL_S = 1 / 30
MANUAL_MODEL = (
    Path(__file__).resolve().parents[1]
    / "models/local/vittrack/object_tracking_vittrack_2023sep.onnx"
)
MANUAL_MODEL_SHA256 = "2990f0b7cd44d92afa48cd97db6de7be113fc1d9594fddb74e2725c10478e91d"


def list_cameras():
    """Read device metadata without creating a capture session or requesting access."""
    if sys.platform != "darwin":
        return [
            {"id": str(i), "name": f"{i}번", "index": i, "builtin": False, "kind": "카메라"}
            for i in range(10)
        ]
    # Match the pinned OpenCV AVFoundation backend's video/muxed uniqueID ordering.
    script = """
ObjC.import('Foundation');
ObjC.import('AVFoundation');
var capture = $.NSClassFromString('AVCaptureDevice');
var devices = capture.devicesWithMediaType('vide')
    .arrayByAddingObjectsFromArray(capture.devicesWithMediaType('muxx'));
// Keep descriptors in a native NSArray; JXA converts a JS array into dictionaries.
devices = devices.sortedArrayUsingDescriptors($.NSArray.arrayWithObject(
    $.NSSortDescriptor.sortDescriptorWithKeyAscending('uniqueID', true)
));
var output = [];
for (var i = 0; i < devices.count; i++) {
    var device = devices.objectAtIndex(i);
    output.push({id: ObjC.unwrap(device.uniqueID), name: ObjC.unwrap(device.localizedName),
        transport: Number(device.transportType)});
}
JSON.stringify(output);
"""
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
            capture_output=True,
            text=True,
            check=True,
            timeout=3,
        )
        devices = json.loads(result.stdout)
        if not isinstance(devices, list) or any(
            not isinstance(d, dict)
            or any(not isinstance(d.get(key), str) or not d[key] for key in ("id", "name"))
            or type(d.get("transport")) is not int
            for d in devices
        ):
            raise ValueError("invalid camera metadata")
        for index, device in enumerate(devices):
            device["index"] = index
            device["builtin"] = device["transport"] == 0x626C746E  # 'bltn'
            device["kind"] = (
                "Mac 내장 카메라"
                if device["builtin"]
                else "USB 카메라"
                if device["transport"] == 0x75736220
                else "외장 카메라"
            )
        return devices
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise RuntimeError(
            "카메라 목록을 읽지 못했습니다. 목록 새로고침을 다시 눌러주세요."
        ) from exc


@contextmanager
def camera_input(device, resolution, fps=60):
    import cv2

    backend = cv2.CAP_AVFOUNDATION if sys.platform == "darwin" else cv2.CAP_ANY
    index = device
    if isinstance(device, dict):
        index = next((d["index"] for d in list_cameras() if d["id"] == device["id"]), None)
        if index is None:
            raise RuntimeError("선택한 카메라가 연결되어 있지 않습니다. 목록을 새로고침하세요.")
    capture = cv2.VideoCapture(index, backend)
    try:
        if not capture.isOpened():
            raise RuntimeError("선택한 카메라를 열 수 없습니다. 연결과 카메라 권한을 확인하세요.")
        if isinstance(device, dict):
            devices = list_cameras()
            if index >= len(devices) or devices[index]["id"] != device["id"]:
                raise RuntimeError("카메라 목록이 바뀌었습니다. 목록 새로고침 후 다시 시작하세요.")
        capture.set(cv2.CAP_PROP_FRAME_WIDTH, resolution[0])
        capture.set(cv2.CAP_PROP_FRAME_HEIGHT, resolution[1])
        capture.set(cv2.CAP_PROP_FPS, fps)
        yield capture
    finally:
        capture.release()


def put_latest(channel, item):
    """Single producer, single consumer: discard queued work before publishing."""
    discarded = False
    try:
        channel.get_nowait()
        discarded = True
    except queue.Empty:
        pass
    channel.put_nowait(item)
    return discarded


def set_if_changed(variable, value):
    if variable.get() != value:
        variable.set(value)


def selection_box(start, end, width, height):
    x1, x2 = sorted(max(0, min(width, int(x))) for x in (start[0], end[0]))
    y1, y2 = sorted(max(0, min(height, int(y))) for y in (start[1], end[1]))
    return (x1, y1, x2, y2) if x2 - x1 >= 12 and y2 - y1 >= 12 else None


def box_area(box):
    return (box[2] - box[0]) * (box[3] - box[1])


def overlap(a, b):
    intersection = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(
        0, min(a[3], b[3]) - max(a[1], b[1])
    )
    union = box_area(a) + box_area(b) - intersection
    return intersection / union if union > 0 else 0.0


def choose_target(detections, previous):
    """Keep overlapping detections; never jump to another visible drone on loss."""
    candidates = [d for d in detections if previous is None or overlap(d[:4], previous) >= 0.3]
    return max(
        candidates,
        key=lambda d: (overlap(d[:4], previous) if previous is not None else 0, d[4]),
        default=None,
    )


def box_inside_frame(box, shape):
    left, top, right, bottom = box[:4]
    height, width = shape[:2]
    # Resized YOLO boxes can place a clipped edge within the border pixel.
    return 1 <= left < right <= width - 1 and 1 <= top < bottom <= height - 1


def box_touches_crop_edge(box, region, shape):
    left, top, right, bottom = box[:4]
    x1, y1, x2, y2 = region
    height, width = shape[:2]
    return (
        (x1 > 0 and left < x1 + 1)
        or (y1 > 0 and top < y1 + 1)
        or (x2 < width and right > x2 - 1)
        or (y2 < height and bottom > y2 - 1)
    )


def yolo_appearance(frame, box):
    import cv2

    left, top, right, bottom = map(round, box[:4])
    width, height = right - left, bottom - top
    if min(width, height) < 12:
        return None
    dx, dy = width // 6, height // 6
    inner = frame[top + dy : bottom - dy, left + dx : right - dx]
    patch = cv2.cvtColor(
        cv2.resize(inner, (24, 24), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY
    )
    return patch if patch.std() >= 10 else None


def same_yolo_appearance(frame, box, reference, *, minimum_score=0.89):
    import cv2

    patch = yolo_appearance(frame, box)
    center = reference[3:-3, 3:-3]
    return (
        patch is not None
        and center.std() >= 10
        and cv2.matchTemplate(patch, center, cv2.TM_CCOEFF_NORMED).max() >= minimum_score
    )


def yolo_background_matcher(appearances):
    if not appearances:
        return None
    import cv2

    centers = [reference[3:-3, 3:-3] for reference in appearances]
    centers = [center for center in centers if center.std() >= 10]
    # Inference crops can put slightly different edges on the same fixture.
    templates = centers + [
        cv2.resize(center, (size, size)) for size in (17, 19) for center in centers
    ]
    templates = [template for template in templates if template.std() >= 10]

    def matches(frame, box):
        patch = yolo_appearance(frame, box)
        return patch is not None and any(
            cv2.matchTemplate(patch, template, cv2.TM_CCOEFF_NORMED).max() >= 0.94
            for template in templates
        )

    return matches if templates else None


class YoloReacquisition:
    """Confirm a new or lost target on three consistent fresh frames."""

    def __init__(self):
        self.required = True
        self.candidate = None
        self.confirmed_box = None
        self.complete_box = None
        self.appearance = None
        self.appearance_required = False
        self.first_seen, self.last_seen, self.count = 0.0, 0.0, 0
        self.peak_confidence = 0.0

    def lose(self):
        self.required = True
        self.candidate = None
        self.count = 0
        self.appearance_required = False

    def remember(self, detection, shape, appearance):
        self.confirmed_box = detection[:4]
        if box_inside_frame(detection, shape):
            self.complete_box = self.confirmed_box
            self.appearance = appearance

    def select(self, detections, previous, candidate, frame, *, whole_scene, verify_previous=False):
        if self.required and self.confirmed_box is not None:
            reference_area = max(
                box_area(box) for box in (self.confirmed_box, self.complete_box) if box is not None
            )
            detections = [box for box in detections if box_area(box) <= 4 * reference_area]
        if previous is not None and (verify_previous or (whole_scene and self.appearance_required)):
            matching = (
                box
                for box in detections
                if overlap(box, previous) >= 0.3 and self.matches_appearance(frame, box)
            )
            original = choose_target(matching, previous)
            if verify_previous:
                if self.required and original is not None:
                    self.appearance_required = True
                return original
            if original is not None:
                if candidate is not None and overlap(candidate, previous) < 0.3:
                    self.lose()
                    self.appearance_required = True
                return original
        detected = choose_target(detections, candidate or previous)
        if not self.required or (previous is None and not self.appearance_required):
            return detected
        if (
            detected is None
            and candidate is None
            and previous is not None
            and self.complete_box is not None
            and not box_inside_frame(previous, frame.shape)
        ):
            detected = choose_target(detections, self.complete_box)
        if detected is not None and not self.appearance_required:
            return detected
        if (
            len(detections) != 1
            or (candidate is None and not whole_scene)
            or (candidate is not None and detected is None)
        ):
            return None
        probe = detections[0]
        if self.matches_appearance(frame, probe):
            self.appearance_required = True
            return probe
        return None

    def matches_appearance(self, frame, box):
        return (
            self.appearance is not None
            and box_inside_frame(box, frame.shape)
            and 0.5 * box_area(self.complete_box)
            <= box_area(box)
            <= 2 * box_area(self.complete_box)
            and same_yolo_appearance(frame, box, self.appearance)
        )

    def candidate_for(self, observed):
        if self.candidate is not None and not (
            0 < observed - self.last_seen <= MAX_AGE_S
            and 0 < observed - self.first_seen <= MAX_AGE_S
        ):
            self.lose()
        return self.candidate

    def observe(self, detection, observed):
        if detection is None:
            self.lose()
            return None, "재검색"
        if not self.required:
            return detection, "YOLO"
        previous = self.candidate_for(observed)
        if previous is not None and overlap(previous, detection[:4]) >= 0.3:
            self.count += 1
            self.peak_confidence = max(self.peak_confidence, detection[4])
        else:
            self.first_seen, self.count = observed, 1
            self.peak_confidence = detection[4]
        self.candidate, self.last_seen = detection[:4], observed
        if self.count < 3:
            return None, f"재획득 확인 중 ({self.count}/3)"
        if self.peak_confidence < YOLO_ACQUISITION_CONFIDENCE:
            self.lose()
            return None, "재검색"
        self.required, self.candidate, self.appearance_required = False, None, False
        return detection, "YOLO" if self.confirmed_box is None else "재획득"


def drone_shape(frame, box):
    """Describe edge directions across a normalized drone box with a single SIFT descriptor."""
    import cv2

    x1, y1, x2, y2 = map(round, box[:4])
    if min(x2 - x1, y2 - y1) < 12:
        return None
    patch = cv2.resize(frame[y1:y2, x1:x2], (64, 64), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
    if gray.std() < 10:
        return None
    _, descriptor = cv2.SIFT_create().compute(gray, [cv2.KeyPoint(32, 32, 14, 0)])
    return cv2.normalize(descriptor, None).ravel() if descriptor is not None else None


class DesignatedDrone(YoloReacquisition):
    """Use YOLO observations while keeping the identity chosen by the drag."""

    def __init__(self, frame, box):
        super().__init__()
        x1, y1, x2, y2 = box
        self.colors = color_signature(frame[y1:y2, x1:x2])
        self.recent_colors = self.candidate_colors = self.colors
        self.original_shape = drone_shape(frame, box)
        self.recent_shape = self.candidate_shape = self.original_shape
        self.original_appearance = yolo_appearance(frame, box)
        self.original_box = box
        self.ambiguous = False

    def remember(self, detection, shape, appearance):
        super().remember(detection, shape, appearance)
        if box_inside_frame(detection, shape):
            self.recent_colors = self.candidate_colors
            self.recent_shape = self.candidate_shape

    def recognizes(self, frame, box):
        if not box_inside_frame(box, frame.shape):
            return False
        shape = drone_shape(frame, box)
        for reference_box, appearance, colors, shape_reference in (
            (self.complete_box, self.appearance, self.recent_colors, self.recent_shape),
            (self.original_box, self.original_appearance, self.colors, self.original_shape),
        ):
            if (
                reference_box is not None
                and 0.25 * box_area(reference_box) <= box_area(box) <= 4 * box_area(reference_box)
                and verify_appearance(frame, box, colors)
                and (
                    (appearance is not None and same_yolo_appearance(frame, box, appearance))
                    or (
                        shape is not None
                        and shape_reference is not None
                        and shape @ shape_reference >= 0.90
                    )
                )
            ):
                return True
        return False

    def select_from_views(self, regions_by_box, previous, candidate, frame):
        detections = [box for box in regions_by_box if min(box[2] - box[0], box[3] - box[1]) >= 2]
        anchor = candidate or previous
        if not self.required or (self.confirmed_box is None and previous is not None):
            colors = self.candidate_colors if candidate is not None else self.recent_colors
            matches = [
                box
                for box in detections
                if anchor and overlap(box, anchor) >= 0.3 and verify_appearance(frame, box, colors)
            ]
        else:
            # A timeout must never turn a drag into unrestricted automatic acquisition.
            matches = [box for box in detections if self.recognizes(frame, box)]
            anchor = None
        best = choose_target(matches, anchor)
        # Two matching observations in one detector view are ambiguous, even at identical pixels.
        views = [region for box in matches for region in regions_by_box[box]]
        self.ambiguous = len(views) != len(set(views)) or any(
            overlap(a, b) < 0.7 for a, b in combinations(matches, 2)
        )
        if best is None or self.ambiguous:
            return None
        x1, y1, x2, y2 = map(round, best[:4])
        shape = drone_shape(frame, best)
        last_shape = self.candidate_shape if candidate is not None else self.recent_shape
        if (
            anchor is not None
            and last_shape is not None
            and shape is not None
            and shape @ last_shape < 0.80
        ):
            return None
        self.candidate_colors = color_signature(frame[y1:y2, x1:x2])
        self.candidate_shape = shape
        return best


def template_sizes(template_shape, frame_shape):
    """Try the original size first, then 10% scale steps between 0.1x and 2x."""
    height, width = template_shape[:2]
    frame_height, frame_width = frame_shape[:2]
    sizes = dict.fromkeys(
        (round(width * scale), round(height * scale))
        for scale in (1.0, 0.1, *(1.1**step for step in range(-24, 8)), 2.0)
    )
    return [(w, h) for w, h in sizes if 8 <= w <= frame_width and 8 <= h <= frame_height]


def match_template(frame, template, threshold, *, fast=False, unique=False):
    import cv2

    best = None

    def evaluate(width, height):
        nonlocal best
        if not (8 <= width <= frame.shape[1] and 8 <= height <= frame.shape[0]):
            return
        sample = template
        if (height, width) != template.shape[:2]:
            interpolation = cv2.INTER_AREA if width < template.shape[1] else cv2.INTER_LINEAR
            sample = cv2.resize(template, (width, height), interpolation=interpolation)
        if sample.std() < 5:
            return
        scores = cv2.matchTemplate(frame, sample, cv2.TM_CCOEFF_NORMED)
        _, score, _, (x, y) = cv2.minMaxLoc(scores)
        if unique and math.isfinite(score) and score >= threshold:
            # Nearby peaks describe the same box; separated peers make recovery ambiguous.
            scores[
                max(0, y - height // 2) : y + height // 2 + 1,
                max(0, x - width // 2) : x + width // 2 + 1,
            ] = -1
            _, runner_up, _, _ = cv2.minMaxLoc(scores)
            if not math.isfinite(runner_up) or score - runner_up < 0.08:
                return
        if math.isfinite(score) and (best is None or score > best[4]):
            best = (x, y, x + width, y + height, score)

    # ponytail: scale search cannot recover missing detail or rotation; use trained YOLO.
    sizes = [template.shape[:2][::-1]] if fast else template_sizes(template.shape, frame.shape)
    for width, height in sizes:
        evaluate(width, height)
        if (height, width) == template.shape[:2] and best and best[4] >= max(0.9, threshold):
            return best
    if best is not None and not fast:
        width = best[2] - best[0]
        # Refine between coarse scales, where a small size error can spoil the match.
        radius = max(1, round(width * 0.05))
        for refined_width in range(width - radius, width + radius + 1):
            scale = refined_width / template.shape[1]
            if 0.1 <= scale <= 2.0:
                evaluate(refined_width, round(template.shape[0] * scale))
    return best if best is not None and best[4] >= threshold else None


def color_signature(image):
    import cv2

    h, w = image.shape[:2]
    inner = image[h // 5 : h - h // 5, w // 5 : w - w // 5]
    hsv = cv2.cvtColor(inner, cv2.COLOR_BGR2HSV)
    histogram = cv2.calcHist([hsv], [0, 1, 2], None, [12, 4, 4], [0, 180, 0, 256, 0, 256])
    return cv2.normalize(histogram, histogram, norm_type=cv2.NORM_L1)


def verify_appearance(frame, detection, signature):
    if detection is None:
        return None
    import cv2

    x1, y1, x2, y2 = (round(v) for v in detection[:4])
    current = color_signature(frame[y1:y2, x1:x2])
    # ponytail: color prevents drift, not identity; similar objects need a trained detector.
    distance = cv2.compareHist(
        signature.reshape(-1), current.reshape(-1), cv2.HISTCMP_BHATTACHARYYA
    )
    return detection if math.isfinite(distance) and 0 <= distance <= 0.45 else None


def color_mask(frame, signature):
    import cv2

    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    # A 3D NumPy histogram can be read as a multichannel Mat; project 1D/2D marginals.
    hs = cv2.calcBackProject([hsv], [0, 1], signature.sum(axis=2), [0, 180, 0, 256], 255)
    value = cv2.calcBackProject([hsv], [2], signature.sum(axis=(0, 1)), [0, 256], 255)
    return cv2.bitwise_and(
        cv2.threshold(hs, 1, 255, cv2.THRESH_BINARY)[1],
        cv2.threshold(value, 1, 255, cv2.THRESH_BINARY)[1],
    )


def match_features(frame, template, threshold, mask, frame_features=None):
    """Match distributed features, optionally reusing a cache for this frame and mask."""
    import cv2

    if min(template.shape[:2]) < 32:
        return None
    orb = cv2.ORB_create(nfeatures=1600, edgeThreshold=15, fastThreshold=12)
    source, descriptors = orb.detectAndCompute(template, None)
    if descriptors is None or len(source) < 8:
        return None
    if frame_features:
        targets, target_descriptors = frame_features[0]
    else:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        targets, target_descriptors = orb.detectAndCompute(gray, mask)
        if frame_features is not None:
            frame_features.append((targets, target_descriptors))
    if target_descriptors is None or len(targets) < 8:
        return None
    pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(descriptors, target_descriptors, k=2)
    matches = [
        pair[0] for pair in pairs if len(pair) == 2 and pair[0].distance < 0.7 * pair[1].distance
    ]
    if len(matches) < 8 or len({m.trainIdx for m in matches}) < 8:
        return None
    points = cv2.KeyPoint_convert([source[m.queryIdx] for m in matches])
    moved = cv2.KeyPoint_convert([targets[m.trainIdx] for m in matches])
    matrix, inliers = cv2.estimateAffine2D(
        points, moved, method=cv2.RANSAC, ransacReprojThreshold=3.0
    )
    if matrix is None or inliers is None:
        return None
    accepted = [p for p, ok in zip(points.tolist(), inliers.ravel().tolist(), strict=True) if ok]
    score = len(accepted) / len(matches)
    if len(accepted) < 8 or score < max(0.8, threshold):
        return None
    height, width = template.shape[:2]
    if any(
        max(p[axis] for p in accepted) - min(p[axis] for p in accepted) < span * 0.3
        for axis, span in enumerate((width, height))
    ):
        return None
    (a, b, tx), (c, d, ty) = matrix.tolist()
    if not all(math.isfinite(v) for v in (a, b, c, d, tx, ty)):
        return None
    sx, sy = math.hypot(a, c), math.hypot(b, d)
    if not (0.1 <= sx <= 2 and 0.1 <= sy <= 2 and a * d - b * c > 0):
        return None
    if abs(a * b + c * d) > 0.4 * sx * sy:
        return None
    corners = [
        (a * x + b * y + tx, c * x + d * y + ty)
        for x, y in ((0, 0), (width, 0), (0, height), (width, height))
    ]
    h, w = frame.shape[:2]
    box = (
        max(0, min(p[0] for p in corners)),
        max(0, min(p[1] for p in corners)),
        min(w, max(p[0] for p in corners)),
        min(h, max(p[1] for p in corners)),
        score,
    )
    return box if box[2] - box[0] >= 8 and box[3] - box[1] >= 8 else None


def target_crop(box, shape):
    """A native-pixel crop with room for motion, clipped at camera edges."""
    height, width = shape[:2]
    crop_width = min(width, max(640, math.ceil((box[2] - box[0]) * 3)))
    crop_height = min(height, max(640, math.ceil((box[3] - box[1]) * 3)))
    x = max(0, min(width - crop_width, round((box[0] + box[2] - crop_width) / 2)))
    y = max(0, min(height - crop_height, round((box[1] + box[3] - crop_height) / 2)))
    return x, y, x + crop_width, y + crop_height


def track_motion(before, frame, box, threshold):
    """Measure translation and independent size changes from foreground feature motion."""
    import cv2

    x, y, right, bottom = target_crop(box, frame.shape)
    old = cv2.cvtColor(before[y:bottom, x:right], cv2.COLOR_BGR2GRAY)
    new = cv2.cvtColor(frame[y:bottom, x:right], cv2.COLOR_BGR2GRAY)
    width, height = box[2] - box[0], box[3] - box[1]
    # Avoid corners on the selection border, which often belong to the background.
    left, top = round(box[0] - x + width * 0.1), round(box[1] - y + height * 0.1)
    end_x, end_y = round(box[2] - x - width * 0.1), round(box[3] - y - height * 0.1)
    points = cv2.goodFeaturesToTrack(
        old[top:end_y, left:end_x], maxCorners=80, qualityLevel=0.01, minDistance=3
    )
    if points is None or len(points) < 6:
        return None
    points += (left, top)
    options = {"winSize": (21, 21), "maxLevel": 3}
    moved, forward, _ = cv2.calcOpticalFlowPyrLK(old, new, points, None, **options)
    if moved is None or forward is None:
        return None
    returned, backward, _ = cv2.calcOpticalFlowPyrLK(new, old, moved, None, **options)
    if returned is None or backward is None:
        return None
    valid = [
        index
        for index, (original, back, ok, reverse_ok) in enumerate(
            zip(
                points.reshape(-1, 2).tolist(),
                returned.reshape(-1, 2).tolist(),
                forward.ravel().tolist(),
                backward.ravel().tolist(),
                strict=True,
            )
        )
        if ok and reverse_ok and math.dist(original, back) <= 1.5
    ]
    if len(valid) < 6:
        return None
    # ponytail: one affine motion fits the patch; severe articulation needs a detector.
    matrix, inliers = cv2.estimateAffine2D(
        points[valid], moved[valid], method=cv2.RANSAC, ransacReprojThreshold=2.0
    )
    if matrix is None or inliers is None:
        return None
    accepted = [
        point
        for point, ok in zip(
            points[valid].reshape(-1, 2).tolist(), inliers.ravel().tolist(), strict=True
        )
        if ok
    ]
    score = len(accepted) / len(points)
    if len(accepted) < 6 or score < threshold:
        return None
    if any(
        max(p[axis] for p in accepted) - min(p[axis] for p in accepted) < span * 0.15
        for axis, span in enumerate((width, height))
    ):
        return None
    (a, b, tx), (c, d, ty) = matrix.tolist()
    if not all(math.isfinite(value) for value in (a, b, c, d, tx, ty)):
        return None
    sx, sy = math.hypot(a, c), math.hypot(b, d)
    if not (0.75 <= sx <= 1.33 and 0.75 <= sy <= 1.33 and a * d - b * c > 0):
        return None
    if abs(a * b + c * d) > 0.4 * sx * sy:
        return None
    cx, cy = (box[0] + box[2]) / 2 - x, (box[1] + box[3]) / 2 - y
    cx, cy = a * cx + b * cy + tx + x, c * cx + d * cy + ty + y
    height_limit, width_limit = frame.shape[:2]
    result = (
        max(0, cx - width * sx / 2),
        max(0, cy - height * sy / 2),
        min(width_limit, cx + width * sx / 2),
        min(height_limit, cy + height * sy / 2),
        score,
    )
    return result if result[2] - result[0] >= 8 and result[3] - result[1] >= 8 else None


def create_manual_tracker(threshold, device="cpu"):
    """Use the pinned local model, with no network access or dependency changes."""
    if device not in ("cpu", "cuda", "mps"):
        raise ValueError("수동 추적 장치는 cpu, cuda 또는 mps를 선택하세요.")
    if not MANUAL_MODEL.is_file():
        return None
    if hashlib.sha256(MANUAL_MODEL.read_bytes()).hexdigest() != MANUAL_MODEL_SHA256:
        raise ValueError("수동 ViT 모델의 해시가 다릅니다. models/vittrack.md를 확인하세요.")
    if device in ("cuda", "mps"):
        from tools.manual_vit import TorchVitTracker

        return TorchVitTracker(MANUAL_MODEL, threshold, device)
    import cv2

    params = cv2.TrackerVit_Params()
    params.net = str(MANUAL_MODEL)
    params.tracking_score_threshold = threshold
    return cv2.TrackerVit_create(params)


def tracker_detection(tracker, frame, threshold):
    ok, (x, y, width, height) = tracker.update(frame)
    score = float(tracker.getTrackingScore())
    if not ok or not all(math.isfinite(v) for v in (x, y, width, height, score)):
        return None
    if not threshold <= score <= 1 or width <= 0 or height <= 0:
        return None
    h, w = frame.shape[:2]
    box = (max(0, x), max(0, y), min(w, x + width), min(h, y + height), score)
    return box if box[2] - box[0] >= 8 and box[3] - box[1] >= 8 else None


def search_tiles(shape, side=640):
    """Overlapping native-resolution tiles; scan one per fresh frame on loss."""
    height, width = shape[:2]
    tile_width, tile_height = min(side, width), min(side, height)
    step = max(1, side * 3 // 4)
    xs = sorted(set(range(0, width - tile_width + 1, step)) | {width - tile_width})
    ys = sorted(set(range(0, height - tile_height + 1, step)) | {height - tile_height})
    return [(x, y, x + tile_width, y + tile_height) for y in ys for x in xs]


def source_box(box, height, flip_vertical):
    if box is None or not flip_vertical:
        return box
    left, top, right, bottom, *extra = box
    return (left, height - bottom, right, height - top, *extra)


def restore_detection(detection, region, processed_shape):
    """Map crop/resized-image boxes back to the original camera pixels."""
    if detection is None:
        return None
    x, y, right, bottom = region
    sx = (right - x) / processed_shape[1]
    sy = (bottom - y) / processed_shape[0]
    x1, y1, x2, y2, score = detection
    return x + x1 * sx, y + y1 * sy, x + x2 * sx, y + y2 * sy, score


def match_region(frame, template, threshold, region, *, fast=False, unique=False):
    import cv2

    x1, y1, x2, y2 = region
    gray = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    sample = template
    if not fast and max(gray.shape) > 960:
        # Only broad searches are reduced; small-target crops keep every source pixel.
        scale = 960 / max(gray.shape)
        size = (round(gray.shape[1] * scale), round(gray.shape[0] * scale))
        sample_size = (
            max(1, round(template.shape[1] * size[0] / gray.shape[1])),
            max(1, round(template.shape[0] * size[1] / gray.shape[0])),
        )
        gray = cv2.resize(gray, size, interpolation=cv2.INTER_AREA)
        sample = cv2.resize(template, sample_size, interpolation=cv2.INTER_AREA)
    options = {}
    if fast:
        options["fast"] = True
    if unique:
        options["unique"] = True
    detection = match_template(gray, sample, threshold, **options)
    return restore_detection(detection, region, gray.shape)


def observation_for_preview(result, captured, shape, now):
    """Overlay only a recent observation from this frame size, never a future frame."""
    if result is None:
        return None
    observed, observed_shape = result[:2]
    if observed > captured or observed_shape != shape or not 0 <= now - observed <= MAX_AGE_S:
        return None
    return result


class CameraSession:
    pan_tilt: PanTiltController | None = None
    video_verification_done: threading.Event | None = None
    manual_target_lost = True
    manual_detector_path = None
    requested_box = None  # A new drag creates a new tuple, even at the same coordinates.

    def __init__(
        self,
        camera,
        model_path,
        threshold,
        device,
        resolution=(1920, 1080),
        *,
        capture_fps=60,
        video_path=None,
        flip_vertical=False,
        background_appearances=(),
        coreml_fallback_device=None,
        recording_parent=None,
        manual_detector_path=None,
    ):
        if video_path is not None and not model_path:
            raise ValueError("영상 테스트에는 drone 클래스가 있는 로컬 YOLO 모델이 필요합니다.")
        if video_path is not None and recording_parent is not None:
            raise ValueError("영상·측정 함께 저장은 실시간 카메라에서 사용하세요.")
        self.camera, self.model_path = camera, model_path
        self.manual_detector_path = manual_detector_path
        self.video_path = Path(video_path) if video_path is not None else None
        self.paused = threading.Event()
        self.video_displayed = 0.0
        self.display_ack = threading.Event()
        self.video_timestamp = 0.0
        self.video_progress = (0.0, 0)
        self.threshold, self.device = threshold, device
        self.coreml_fallback_device = coreml_fallback_device
        self.background_appearances = tuple(background_appearances)
        self.resolution = resolution
        live_yolo = model_path is not None and video_path is None
        self.metrics = SessionMetrics(
            {
                "device": device,
                "mode": "YOLO" if model_path else "manual",
                "threshold": threshold,
                "requested_resolution": list(resolution),
                "source_type": "video_test" if video_path is not None else "camera",
                "flip_vertical": flip_vertical,
            },
            yolo_deadline_s=DEFAULT_MAX_FRAME_AGE_S if model_path is not None else None,
        )
        if video_path is None:
            self.metrics.settings["requested_fps"] = capture_fps
        if manual_detector_path:
            self.metrics.settings["manual_detector"] = Path(manual_detector_path).name
        self.manual_engine = "대기"
        self.manual_displayed_at = None
        self.pan_tilt = (
            PanTiltController.simulated(
                clock=time.monotonic if live_yolo else None,
                on_delay_hold=self.metrics.delay_hold if live_yolo else None,
            )
            if model_path
            else None
        )
        self.collector = None
        self.collection_lock = threading.Lock()
        self.serial_write_lock = threading.Lock()
        self.stop = threading.Event()
        self.frames = queue.Queue(maxsize=1)
        self.previews = queue.Queue(maxsize=1)
        self.results = queue.Queue(maxsize=1)
        self.selections = queue.Queue(maxsize=1)
        self.errors = queue.Queue()
        self.threads = [
            threading.Thread(target=self.capture, daemon=True),
            threading.Thread(target=self.process, daemon=True),
        ]
        if recording_parent is not None:
            from tools.tracking_recording import TrackingRecording

            self.metrics.recording = TrackingRecording(recording_parent, self.metrics, capture_fps)
            self.threads.append(
                threading.Thread(
                    target=self.metrics.recording.write_journal,
                    args=(tuple(self.threads),),
                    name="tracking-measurements",
                    daemon=True,
                )
            )
            self.threads.append(
                threading.Thread(target=self.record, name="tracking-recording", daemon=True)
            )
        for thread in self.threads:
            thread.start()

    def record(self):
        recording = self.metrics.recording
        try:
            recording.write_video(self.threads[0])
        except Exception as exc:
            recording.error = str(exc)
            recording.written = recording.exact = 0
        for worker in self.threads[:-1]:
            worker.join()
        self.finish()

    def request_stop(self):
        with self.serial_write_lock:
            self.stop.set()
        if self.pan_tilt is not None:
            self.pan_tilt.stop()

    def _fail_live_capture(self, error):
        self.request_stop()
        self.metrics.fail(error)
        self.errors.put(str(error))

    def capture(self):
        if self.metrics.settings.get("source_type") == "video_test":
            self.capture_video()
            return
        import cv2

        flip_vertical = self.metrics.settings.get("flip_vertical", False)
        try:
            with camera_input(
                self.camera, self.resolution, self.metrics.settings["requested_fps"]
            ) as capture:
                try:
                    while not self.stop.is_set():
                        ok, frame = capture.read()
                        if not ok:
                            raise RuntimeError(
                                "카메라 영상이 끊겼습니다. 연결을 확인하고 목록을 새로고침하세요."
                            )
                        captured = time.monotonic()
                        frame_id = self.metrics.capture(captured, frame.shape)
                        collector = self.collector
                        if collector is not None and collector.submit(frame_id, captured, frame):
                            self.metrics.retain_collection_frame(frame_id, captured, frame.shape)
                        item = (captured, cv2.flip(frame, 0) if flip_vertical else frame)
                        self.metrics.discard(
                            "preview_replaced", int(put_latest(self.previews, item))
                        )
                        self.metrics.discard(
                            "tracking_replaced", int(put_latest(self.frames, (*item, frame_id)))
                        )
                        if self.metrics.recording is not None:
                            self.metrics.recording.capture(frame_id, captured, item[1])
                except Exception as exc:
                    # A camera backend can block while releasing a disconnected device.
                    self._fail_live_capture(exc)
        except Exception as exc:
            self._fail_live_capture(exc)
        finally:
            if self.metrics.recording is not None:
                self.metrics.recording.worker_ends.append(time.monotonic())
            with self.collection_lock:
                if self.collector is not None:
                    self.collector.close()

    def capture_video(self):
        import cv2

        from tools.training_data import sha256

        capture = None
        settings = self.metrics.settings
        flip_vertical = settings.get("flip_vertical", False)
        settings["video_complete"] = False
        try:
            if not self.video_path.is_file():
                raise ValueError("기존 로컬 동영상 파일을 선택하세요.")
            digest = sha256(self.video_path)
            settings.update(
                video_path=str(self.video_path),
                video_sha256=digest,
                model_sha256=sha256(Path(self.model_path)),
                timestamp_source="opencv_pos_msec",
            )
            capture = cv2.VideoCapture(str(self.video_path))
            if not capture.isOpened():
                raise ValueError("동영상을 열 수 없습니다. 파일·코덱을 확인하세요.")
            expected = capture.get(cv2.CAP_PROP_FRAME_COUNT)
            if not math.isfinite(expected) or expected < 1 or expected != int(expected):
                raise ValueError("전체 프레임 수를 확인할 수 없어 영상 테스트를 중단합니다.")
            settings["video_frame_count"] = int(expected)
            previous, dispatched, decoded = None, time.monotonic(), 0
            while not self.stop.is_set():
                while self.paused.is_set() and not self.stop.wait(0.03):
                    pass
                if self.stop.is_set():
                    break
                ok, frame = capture.read()
                if not ok:
                    if decoded != expected:
                        raise ValueError(
                            "영상 디코딩이 중간에 끊겼습니다. 전체 영상 평가는 불가합니다."
                        )
                    self.video_verification_done = threading.Event()
                    self.request_stop()
                    if sha256(self.video_path) != digest:
                        raise ValueError("테스트 중 원본 동영상이 변경됐습니다.")
                    settings["video_complete"] = True
                    break
                timestamp = capture.get(cv2.CAP_PROP_POS_MSEC) / 1000
                if (
                    not math.isfinite(timestamp)
                    or timestamp < 0
                    or previous is not None
                    and timestamp <= previous
                ):
                    raise ValueError("원본 영상 시각이 유효하지 않아 테스트를 중단합니다.")
                # Pace by media time, slowing playback instead of skipping inference frames.
                if previous is not None and self.stop.wait(
                    max(0, timestamp - previous - (time.monotonic() - dispatched))
                ):
                    break
                while self.paused.is_set() and not self.stop.wait(0.03):
                    pass
                if self.stop.is_set():
                    break
                dispatched = time.monotonic()
                self.video_timestamp, previous = timestamp, timestamp
                decoded += 1
                self.video_progress = (timestamp, decoded)
                frame_id = self.metrics.capture(dispatched, frame.shape, video_time_s=timestamp)
                self.frames.put_nowait(
                    (dispatched, cv2.flip(frame, 0) if flip_vertical else frame, frame_id)
                )
                # GUI acknowledges this exact frame only after its result has been displayed.
                while self.video_displayed < frame_id and not self.stop.is_set():
                    self.display_ack.wait(0.02)
                    self.display_ack.clear()
        except Exception as exc:
            self.metrics.fail(exc)
            self.errors.put(f"영상 테스트 오류: {exc}")
            self.request_stop()
        finally:
            if self.video_verification_done is not None:
                self.video_verification_done.set()
            if capture is not None:
                capture.release()

    def start_collection(self, parent):
        with self.collection_lock:
            if self.metrics.settings.get("source_type") == "video_test":
                raise ValueError(
                    "영상 테스트는 학습 수집과 별개입니다. 학습용 영상 가져오기를 사용하세요."
                )
            if self.stop.is_set() or self.collector is not None:
                raise ValueError("실행 중인 새 세션에서 한 번만 수집을 시작할 수 있습니다.")
            self.collector = FrameCollector(
                Path(parent) / f"learning-{self.metrics.session_id}", self.metrics
            )

    def lose_manual_target(self):
        if self.manual_target_lost:
            return
        controller = self.pan_tilt
        if controller is None:
            self.manual_target_lost = True
        else:
            controller.hold(publish=lambda: setattr(self, "manual_target_lost", True))

    def load_yolo_detector(self):
        path = self.model_path or self.manual_detector_path
        if self.device == "coreml":
            from tools.coreml_detector import CoreMLDetector

            inference_device = self.device
            model = CoreMLDetector(path)
        else:
            import torch
            from ultralytics import YOLO

            from tools.train import select_device

            inference_device = select_device(self.device, torch)
            model = YOLO(path)
        if model.task != "detect":
            raise ValueError("드론 객체 검출용 모델을 선택하세요.")
        drone_classes = [key for key, name in model.names.items() if name.lower() == "drone"]
        if not drone_classes:
            raise ValueError("모델에 drone 클래스가 없습니다. 드론 학습 best.pt를 선택하세요.")
        return model, inference_device, drone_classes

    def fall_back_from_coreml(self, error):
        if self.device != "coreml" or self.coreml_fallback_device is None or self.stop.is_set():
            raise error
        self.device = self.coreml_fallback_device
        with self.metrics.lock:
            self.metrics.settings.update(device=self.device, coreml_fallback=str(error))
        return self.load_yolo_detector()

    def process(self):
        video_input = self.metrics.settings.get("source_type") == "video_test"
        flip_vertical = self.metrics.settings.get("flip_vertical", False)
        designated = self.manual_detector_path is not None
        try:
            model, drone_classes = None, []
            matches_background = None
            if self.model_path or designated:
                try:
                    model, inference_device, drone_classes = self.load_yolo_detector()
                except Exception as exc:
                    model, inference_device, drone_classes = self.fall_back_from_coreml(exc)
                matches_background = yolo_background_matcher(self.background_appearances)

            def predict_boxes(crop):
                return model.predict(
                    crop,
                    conf=self.threshold,
                    classes=drone_classes,
                    device=inference_device,
                    imgsz=640,
                    verbose=False,
                )[0].boxes

            detector_started = False
            template, recent_template, previous, geometry = None, None, None, None
            self.manual_engine = f"ViT {self.device.upper()} 준비 중" if model is None else "대기"
            tracker = create_manual_tracker(self.threshold, self.device) if model is None else None
            tracker_ready = False
            if designated:
                self.manual_engine = "지정한 드론 · YOLO"
            elif model is None:
                self.manual_engine = (
                    f"특징점 CPU + ViT {self.device.upper()}"
                    if tracker is not None
                    else "특징점 CPU (ViT 모델 없음)"
                )
            motion_frame, motion_time = None, 0.0
            signature, pending = None, None
            yolo = YoloReacquisition()
            scan_index = 0
            last_seen = 0.0 if video_input else time.monotonic()
            while not self.stop.is_set():
                try:
                    captured, frame, frame_id = self.frames.get(timeout=0.1)
                except queue.Empty:
                    if self.pan_tilt is not None and not video_input:
                        self.pan_tilt.snapshot()
                    continue
                started = time.monotonic()
                tracking_time = (
                    self.video_timestamp
                    if video_input
                    else captured
                    if model is not None
                    else started
                )
                if not video_input and started - captured > MAX_AGE_S:
                    yolo.lose()
                    if not self.model_path:
                        self.lose_manual_target()
                    if self.pan_tilt is not None:
                        self.pan_tilt.snapshot()
                        self.pan_tilt.hold()
                    self.metrics.discard("stale_input")
                    continue
                shape = frame.shape[:2]
                if geometry != shape:
                    yolo = YoloReacquisition()
                    template, previous, geometry, scan_index = None, None, shape, 0
                    recent_template = None
                    signature, pending = None, None
                    motion_frame = None
                    tracker_ready = False
                    if not self.model_path:
                        self.lose_manual_target()
                try:
                    selection = self.selections.get_nowait()
                    yolo = YoloReacquisition()
                    template, previous, scan_index = None, None, 0
                    recent_template = None
                    signature, pending = None, None
                    motion_frame = None
                    tracker_ready = False
                    if not self.model_path:
                        self.lose_manual_target()
                    if (
                        selection is not None
                        and selection[2].shape[:2] == shape
                        and (
                            not designated
                            or (
                                selection[1] is self.requested_box
                                and 0 <= started - selection[3] <= MAX_AGE_S
                            )
                        )
                    ):
                        self.manual_target_lost = False
                        template, previous, motion_frame, motion_time = selection
                        recent_template = template
                        last_seen = motion_time if designated else tracking_time
                        x1, y1, x2, y2 = previous
                        if designated:
                            yolo = DesignatedDrone(motion_frame, previous)
                            motion_frame = None
                        else:
                            signature = color_signature(motion_frame[y1:y2, x1:x2])
                        if tracker is not None:
                            tracker.init(motion_frame, (x1, y1, x2 - x1, y2 - y1))
                            tracker_ready = True
                except queue.Empty:
                    pass
                if (
                    designated
                    and yolo.confirmed_box is None
                    and tracking_time - last_seen > MAX_AGE_S
                ):
                    previous = None
                    self.lose_manual_target()
                run_detector = model is not None and (
                    not designated
                    or (
                        template is not None
                        and yolo.original_box is self.requested_box
                        and captured >= motion_time
                    )
                )
                if previous is not None and tracking_time - last_seen > MAX_AGE_S:
                    if not yolo.required:
                        yolo.lose()
                if tracking_time - last_seen > 2.0:
                    previous = None
                    motion_frame = None
                    tracker_ready = False
                search_box = previous
                if (
                    model is not None
                    and yolo.required
                    and previous is not None
                    and yolo.complete_box is not None
                    and not box_inside_frame(previous, shape)
                ):
                    edge_reference = yolo.complete_box
                    # Keep both possible positions in the same inference region.
                    search_box = (
                        min(previous[0], edge_reference[0]),
                        min(previous[1], edge_reference[1]),
                        max(previous[2], edge_reference[2]),
                        max(previous[3], edge_reference[3]),
                    )
                whole = (0, 0, shape[1], shape[0])
                region = whole
                first_recovery_crop = False
                search_template = template
                recent = previous is not None and tracking_time - last_seen <= 1.0
                searching = not recent or (model is not None and yolo.required)
                small = (
                    search_box is not None
                    and max(
                        (search_box[2] - search_box[0]) / shape[1],
                        (search_box[3] - search_box[1]) / shape[0],
                    )
                    <= 0.08
                )
                yolo_candidate = yolo.candidate_for(tracking_time)
                if run_detector and yolo_candidate is not None:
                    region = target_crop(yolo_candidate, shape)
                elif designated and previous is not None and yolo.confirmed_box is None:
                    region = target_crop(previous, shape)
                elif not searching and (model is None or small):
                    region = target_crop(search_box, shape)
                elif searching and (run_detector or template is not None):
                    tiles = search_tiles(shape)
                    scan_slot, local_step = scan_index, 0
                    if model is not None and small and recent:
                        scan_slot, local_step = divmod(scan_index, 2)
                    slot = scan_slot % (len(tiles) + 1)
                    if local_step:
                        region = target_crop(search_box, shape)
                    elif slot:
                        region = tiles[slot - 1]
                    first_recovery_crop = model is not None and recent and scan_index == 1
                    if model is None and (scan_index // (len(tiles) + 1)) % 2 == 0:
                        search_template = recent_template
                    scan_index += 1
                detection = None
                candidate = None
                diagnostics = None
                method = "YOLO" if model else "템플릿"
                if model is None:
                    if template is not None:
                        missing = motion_frame is None
                        confirmed = False
                        if pending is not None and not 0 < captured - pending[0] <= MAX_AGE_S:
                            pending = None
                        if missing and pending is not None:
                            detection = verify_appearance(
                                frame,
                                track_motion(
                                    pending[1], frame, pending[2][:4], max(0.8, self.threshold)
                                ),
                                signature,
                            )
                            if detection is not None:
                                confirmed = True
                                region = target_crop(pending[2][:4], shape)
                            else:
                                import cv2

                                x1, y1, x2, y2 = (round(v) for v in pending[2][:4])
                                sample = cv2.cvtColor(pending[1][y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
                                for pending_region in (target_crop(pending[2][:4], shape), whole):
                                    detection = verify_appearance(
                                        frame,
                                        match_region(
                                            frame,
                                            sample,
                                            max(0.8, self.threshold),
                                            pending_region,
                                            fast=True,
                                            unique=True,
                                        ),
                                        signature,
                                    )
                                    if detection is not None:
                                        confirmed, region = True, pending_region
                                        break
                        if (
                            detection is None
                            and motion_frame is not None
                            and previous is not None
                            and 0 <= captured - motion_time <= 1.0
                        ):
                            detection = verify_appearance(
                                frame,
                                track_motion(motion_frame, frame, previous, self.threshold),
                                signature,
                            )
                            if detection is not None:
                                method = "특징점"
                        if detection is None and tracker_ready and not missing:
                            detection = verify_appearance(
                                frame, tracker_detection(tracker, frame, self.threshold), signature
                            )
                            if detection is not None:
                                method, region = "ViT", whole
                        if detection is None:
                            # Searching can find a lookalike. Only a fresh drag authorizes motion.
                            self.lose_manual_target()
                        mask = color_mask(frame, signature) if detection is None else None
                        searchable = mask is not None and mask.any()
                        if detection is None and searchable:
                            fast_region = whole if missing else region
                            detection = verify_appearance(
                                frame,
                                match_region(
                                    frame,
                                    recent_template,
                                    max(0.8, self.threshold)
                                    if fast_region == whole
                                    else self.threshold,
                                    fast_region,
                                    fast=True,
                                    unique=fast_region == whole,
                                ),
                                signature,
                            )
                            if detection is None and fast_region != whole:
                                detection = verify_appearance(
                                    frame,
                                    match_region(
                                        frame,
                                        recent_template,
                                        max(0.8, self.threshold),
                                        whole,
                                        fast=True,
                                        unique=True,
                                    ),
                                    signature,
                                )
                                if detection is not None:
                                    fast_region = whole
                            if detection is not None:
                                method, region = "재획득" if missing else "빠른 재검색", fast_region
                        if (
                            detection is None
                            and searchable
                            and missing
                            and recent_template is not template
                        ):
                            detection = verify_appearance(
                                frame,
                                match_region(
                                    frame,
                                    template,
                                    max(0.8, self.threshold),
                                    whole,
                                    fast=True,
                                    unique=True,
                                ),
                                signature,
                            )
                            if detection is not None:
                                method, region = "재획득", whole
                        if detection is None and searchable:
                            references = (
                                (template,)
                                if recent_template is template
                                else (template, recent_template)
                            )
                            frame_features = []
                            # Original geometry avoids box inflation after rotated crops.
                            for reference in references:
                                detection = verify_appearance(
                                    frame,
                                    match_features(
                                        frame, reference, self.threshold, mask, frame_features
                                    ),
                                    signature,
                                )
                                if detection is not None:
                                    method, region = "특징점 재검색", whole
                                    break
                        if detection is None and searchable:
                            detection = verify_appearance(
                                frame,
                                match_region(
                                    frame,
                                    search_template,
                                    max(0.8, self.threshold) if missing else self.threshold,
                                    region,
                                    unique=missing or region == whole,
                                ),
                                signature,
                            )
                        if detection is not None and missing:
                            if (
                                pending is not None
                                and overlap(pending[2][:4], detection[:4]) >= 0.3
                            ):
                                confirmed = True
                            if confirmed:
                                method = "재획득"
                            else:
                                candidate, detection, method = detection, None, "재획득 확인 중"
                elif run_detector:
                    regions = (region,)
                    if region != whole and (
                        yolo_candidate is not None
                        or (previous is not None and (designated or yolo.appearance is not None))
                    ):
                        regions = (whole, region) if yolo.appearance_required else (region, whole)
                    height, width = shape
                    raw_count = eligible_count = 0
                    # Whole-frame and native-crop candidates are evidence from one observation.
                    regions_by_box = {} if designated else None
                    for region in regions:
                        x1, y1, x2, y2 = region
                        crop = frame[y1:y2, x1:x2]
                        try:
                            boxes = predict_boxes(crop)
                        except Exception as exc:
                            if detector_started:
                                raise
                            model, inference_device, drone_classes = self.fall_back_from_coreml(exc)
                            boxes = predict_boxes(crop)
                        detector_started = True
                        detections = []
                        saw_valid_box = False
                        coords_list = boxes.xyxy.cpu().tolist()
                        raw_count = max(raw_count, len(coords_list))
                        for coords, confidence in zip(
                            coords_list, boxes.conf.cpu().tolist(), strict=True
                        ):
                            box = restore_detection(
                                (*coords, float(confidence)), region, crop.shape[:2]
                            )
                            left, top, right, bottom, _ = box
                            if (
                                0 <= left < right <= width
                                and 0 <= top < bottom <= height
                                and not box_touches_crop_edge(box, region, shape)
                            ):
                                saw_valid_box = True
                                if matches_background and matches_background(frame, box):
                                    self.metrics.discard("background_rejected")
                                    continue
                                detections.append(box)
                        eligible_count = max(eligible_count, len(detections))
                        if regions_by_box is not None:
                            for box in detections:
                                regions_by_box.setdefault(box, []).append(region)
                            continue
                        selected = yolo.select(
                            detections,
                            previous,
                            yolo_candidate,
                            frame,
                            whole_scene=region == whole,
                            verify_previous=region == whole
                            and len(regions) == 2
                            and yolo_candidate is None,
                        )
                        if selected is not None:
                            break
                        if (
                            yolo.required
                            and yolo_candidate is None
                            and not saw_valid_box
                            and not first_recovery_crop
                        ):
                            break
                    if regions_by_box is not None:
                        selected = yolo.select_from_views(
                            regions_by_box, previous, yolo_candidate, frame
                        )
                        region = regions_by_box[selected][0] if selected is not None else whole
                    detection, method = yolo.observe(selected, tracking_time)
                else:
                    method = "지정 대기"
                appearance = None
                if model is not None and detection is not None:
                    if box_inside_frame(detection, shape):
                        appearance = yolo_appearance(frame, detection)
                elif detection is not None:
                    x1, y1, x2, y2 = (round(v) for v in detection[:4])
                    # Keep the last complete appearance, not a clipped exit or blank background.
                    if 0 < x1 < x2 < shape[1] and 0 < y1 < y2 < shape[0]:
                        import cv2

                        patch = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
                        if patch.std() >= 5:
                            appearance = patch
                if tracker is not None and detection is not None and method != "ViT":
                    x1, y1, x2, y2 = (round(v) for v in detection[:4])
                    tracker.init(frame, (x1, y1, x2 - x1, y2 - y1))
                    tracker_ready = True
                finished = time.monotonic()
                if designated and run_detector and yolo.original_box is not self.requested_box:
                    detection, run_detector, method = None, False, "지정 대기"
                    self.lose_manual_target()
                if model is not None and detection is not None and not self.stop.is_set():
                    self.metrics.yolo_observed(captured, finished)
                if not video_input and finished - captured > MAX_AGE_S:
                    self.metrics.discard("stale_result")
                    detection = None
                    candidate, pending = None, None
                    tracker_ready = False
                    if model is not None:
                        yolo.lose()
                        method = "재검색"
                elif candidate is not None:
                    pending = captured, frame, candidate
                elif detection is not None:
                    pending = None
                    previous = detection[:4]
                    last_seen = tracking_time if video_input or model is not None else finished
                    if model is not None:
                        yolo.remember(detection, shape, appearance)
                        scan_index = 0
                    elif appearance is not None:
                        recent_template = appearance
                if model is None:
                    motion_frame = frame if detection is not None else None
                    motion_time = captured
                    if detection is None:
                        self.lose_manual_target()
                        tracker_ready = False
                        if candidate is None:
                            pending = None
                            if template is not None:
                                method = "재검색"
                elif (
                    designated
                    and detection is None
                    and (yolo.confirmed_box is not None or (run_detector and yolo.ambiguous))
                ):
                    self.lose_manual_target()
                source_detection = source_box(detection, shape[0], flip_vertical)
                if run_detector:
                    if not video_input and finished - captured > MAX_AGE_S:
                        stage = "stale"
                    elif selected is not None and method == "재검색":
                        stage = "filtered"
                    elif selected is not None:
                        stage = "confirmed" if detection is not None else "confirming"
                    elif eligible_count:
                        stage = "unmatched"
                    else:
                        stage = "filtered" if raw_count else "no_candidate"
                    diagnostics = {
                        "stage": stage,
                        "max_raw_candidates": raw_count,
                        "max_eligible_candidates": eligible_count,
                        "selected_box": source_box(selected[:4], shape[0], flip_vertical)
                        if selected is not None
                        else None,
                    }
                controller = self.pan_tilt
                if controller is not None:
                    if self.stop.is_set():
                        controller.stop()
                    else:
                        motor_box = detection
                        if not self.model_path and self.manual_target_lost:
                            motor_box = None
                        controller.update(
                            self.video_timestamp if video_input else captured,
                            shape,
                            motor_box[:4] if motor_box is not None else None,
                            received_at=captured,
                        )
                self.metrics.processed(
                    frame_id,
                    captured,
                    started,
                    finished,
                    source_detection,
                    method,
                    yolo=diagnostics,
                )
                result_item = (captured, shape, detection, finished - started, region, method)
                self.metrics.discard(
                    "result_replaced",
                    int(
                        put_latest(
                            self.results,
                            (*result_item, frame, self.video_progress)
                            if video_input
                            else result_item,
                        )
                    ),
                )
        except Exception as exc:
            self.metrics.fail(exc)
            self.errors.put(f"추적 오류: {exc}")
            self.request_stop()
        finally:
            if self.metrics.recording is not None:
                self.metrics.recording.worker_ends.append(time.monotonic())
            if self.pan_tilt is not None:
                self.pan_tilt.stop()

    def alive(self):
        return any(thread.is_alive() for thread in self.threads)

    def finish(self):
        if self.metrics.ended is not None:
            return
        recording = self.metrics.recording
        self.metrics.finish(max(recording.worker_ends, default=None) if recording else None)
        if self.collector is not None:
            self.metrics.settings.update(
                collection_path=str(self.collector.root), collection_error=self.collector.error
            )
        if self.metrics.recording is not None:
            self.metrics.recording.finish(self.metrics)
            self.metrics.recording = None
        if self.collector is not None:
            try:
                with (self.collector.root / "measurement.json").open("x", encoding="utf-8") as file:
                    json.dump(
                        self.metrics.report(), file, ensure_ascii=False, indent=2, allow_nan=False
                    )
            except OSError as exc:
                self.collector.error = str(exc)
                self.metrics.settings["collection_error"] = str(exc)


class CameraGUI:
    # The lower-resolution choices retain the existing tracking and recording rates.
    camera_modes = {
        "1080p · 60fps": ((1920, 1080), 60),
        "4K · 30fps": ((3840, 2160), 30),
        "1280×720": ((1280, 720), None),
        "640×480": ((640, 480), None),
    }

    def __init__(self, root, *, background_appearances=()):
        import tkinter as tk
        from tkinter import ttk

        self.root, self.session, self.frame = root, None, None
        self.background_appearances = tuple(background_appearances)
        self.closing = False
        self.camera_results = queue.Queue(maxsize=1)
        self.scanning_cameras = False
        self.video_thread = None
        self.video_cancel = threading.Event()
        self.video_results = queue.Queue(maxsize=1)
        self.drag_start, self.selection, self.photo = None, None, None
        self.render_key = None
        self.panel_scroll_until = self.next_scroll_preview = 0.0
        self.panel_scroll_held = False
        self.result, self.selection_time = None, 0.0
        self.video_progress = (0.0, 0)
        self.metrics = None
        self.label_editor = None
        self.training_window = None
        self.display_scale = 1.0
        self.display_offset = (0, 0)
        self.video_path = None
        self.cameras = {}
        self.selected_camera_name = None
        self.settings_widgets = []
        self.mode_buttons = []
        self.pan_window = None
        default_model = installed_field_model() or installed_model()
        self.camera = tk.StringVar(value="카메라 목록 조회 중…")
        self.source = tk.StringVar(value="camera")
        self.flip_vertical = tk.BooleanVar(value=False)
        self.save_with_video = tk.BooleanVar(value=False)
        self.recording_label = tk.StringVar(value="영상·측정 함께 저장")
        self.video_flip_vertical = tk.BooleanVar(value=False)
        self.camera.trace_add("write", self.camera_changed)
        self.page = tk.StringVar(value="tracking")
        self.mode = tk.StringVar(value="YOLO 자동 검출" if default_model else "수동 지정")
        self.model = tk.StringVar(value=str(default_model) if default_model else "")
        self.threshold = tk.StringVar(value="0.25" if default_model else "0.65")
        self.device = tk.StringVar(value="mps" if sys.platform == "darwin" else "cpu")
        self.use_coreml = tk.BooleanVar(value=coreml_ready(default_model))
        self.coreml_overridden = False
        self.has_drone_model = bool(default_model)
        self.model.trace_add("write", self.model_changed)
        self.resolution = tk.StringVar(value="1080p · 60fps")
        self.preview_fps = tk.StringVar(value="60")
        self.video_name = tk.StringVar(value="테스트할 동영상을 선택하세요")
        self.capture_info = tk.StringVar(value="입력을 시작하면 실제 해상도를 확인할 수 있습니다.")
        self.performance = tk.StringVar(value="수신 · 화면 · 추적 FPS와 지연은 시작 후 표시됩니다.")
        self.status = tk.StringVar(value="입력을 선택하고 추적을 시작하세요.")
        self.heading = tk.StringVar(value="드론 추적")
        self.run_state = tk.StringVar(value="●  대기")
        self.observation_state = tk.StringVar(value="●  입력 대기")
        self.actual_resolution = tk.StringVar(value="—")
        self.processing_time = tk.StringVar(value="—")
        self.observed = tk.StringVar(value="—  미관측")
        self.advanced_summary = tk.StringVar()
        for variable in (
            self.threshold,
            self.device,
            self.preview_fps,
            self.use_coreml,
            self.mode,
            self.source,
        ):
            variable.trace_add("write", self.update_advanced_summary)
        self.update_advanced_summary()

        root.title("드론 비전 추적")
        root.geometry(
            f"{min(1440, root.winfo_screenwidth() - 60)}x{min(900, root.winfo_screenheight() - 80)}"
        )
        root.minsize(1080, 760)
        root.configure(background="#f7f9fc")
        root.option_add("*Font", ("Arial", 12))
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TFrame", background="#f7f9fc")
        style.configure("Card.TFrame", background="white")
        style.configure("TLabel", background="white", foreground="#101c30")
        style.configure("Muted.TLabel", foreground="#63728a", font=("Arial", 11))
        style.configure("Section.TLabel", font=("Arial", 13, "bold"))
        style.configure(
            "TButton",
            padding=(12, 10),
            background="#f5f7fb",
            foreground="#24344d",
            bordercolor="#d8e0eb",
            focusthickness=2,
        )
        style.map(
            "TButton",
            background=[("active", "#e7eef9"), ("disabled", "#f1f4f8")],
            foreground=[("disabled", "#a0aaba")],
        )
        style.configure(
            "Primary.TButton",
            background="#216bea",
            foreground="white",
            font=("Arial", 14, "bold"),
            padding=(12, 14),
            bordercolor="#216bea",
        )
        style.map(
            "Primary.TButton",
            background=[("active", "#1857c4"), ("disabled", "#cfdbed")],
            foreground=[("disabled", "#72839c")],
        )
        style.configure("TEntry", padding=9, fieldbackground="white", bordercolor="#d8e0eb")
        sidebar = tk.Frame(root, background="#182c43", width=190)
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.grid_propagate(False)
        tk.Label(
            sidebar,
            text="드론 비전 추적",
            background="#182c43",
            foreground="white",
            font=("Arial", 20, "bold"),
            anchor="w",
        ).pack(fill="x", padx=20, pady=(35, 30))
        for text, value in (
            ("⊕   추적", "tracking"),
            ("▥   학습 · 평가", "learning"),
            ("▸   동영상 촬영", "recording"),
        ):
            tk.Radiobutton(
                sidebar,
                text=text,
                variable=self.page,
                value=value,
                command=self.show_page,
                indicatoron=False,
                anchor="w",
                background="#182c43",
                foreground="#d8e4f4",
                selectcolor="#2266c9",
                activebackground="#254567",
                activeforeground="white",
                borderwidth=0,
                font=("Arial", 15, "bold"),
                padx=18,
                pady=17,
                cursor="hand2",
            ).pack(fill="x", padx=10, pady=5)
        tk.Button(
            sidebar,
            text="종료",
            command=self.close,
            background="#182c43",
            foreground="#dc2626",
            activebackground="#254567",
            activeforeground="#dc2626",
            borderwidth=0,
            pady=12,
        ).pack(side="bottom", fill="x", padx=16, pady=16)
        tk.Label(
            sidebar,
            text="로컬 영상 추적\n카메라 · 동영상",
            background="#182c43",
            foreground="#99adc7",
            justify="left",
            anchor="w",
            font=("Arial", 11),
        ).pack(side="bottom", fill="x", padx=22, pady=12)

        root.columnconfigure(1, weight=1)
        root.rowconfigure(0, weight=1)
        content = tk.Frame(root, background="#f7f9fc")
        content.grid(row=0, column=1, sticky="nsew", padx=22, pady=20)
        content.columnconfigure(1, weight=1)
        content.rowconfigure(1, weight=1)
        header = tk.Frame(content, background="#f7f9fc")
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(4, 22))
        tk.Label(
            header,
            textvariable=self.heading,
            background="#f7f9fc",
            foreground="#101c30",
            font=("Arial", 28, "bold"),
        ).pack(side="left")
        self.state_badge = tk.Label(
            header,
            textvariable=self.run_state,
            background="#e1f5ed",
            foreground="#128257",
            padx=15,
            pady=8,
            font=("Arial", 12, "bold"),
        )
        self.state_badge.pack(side="left", padx=18)

        panel_container = ttk.Frame(content)
        panel_container.grid(row=1, column=0, sticky="nsew", padx=(0, 16))
        self.panel_view = tk.Canvas(
            panel_container, width=318, background="#f7f9fc", highlightthickness=0
        )
        self.panel_view.pack(side="left", fill="both", expand=True, padx=(0, 8))
        scrollbar = ttk.Scrollbar(panel_container, command=self.scroll_panel)
        scrollbar.bind("<ButtonPress-1>", lambda _: self.hold_panel_scroll(True))
        scrollbar.bind("<ButtonRelease-1>", lambda _: self.hold_panel_scroll(False))
        scrollbar.bind("<Unmap>", lambda _: self.hold_panel_scroll(False))
        scrollbar.pack(side="right", fill="y")
        self.panel_view.configure(yscrollcommand=scrollbar.set)
        panel_stack = ttk.Frame(self.panel_view)
        panel_window = self.panel_view.create_window(0, 0, window=panel_stack, anchor="nw")
        self.panel_layout = None
        panel_stack.bind("<Configure>", lambda event: self.update_panel_layout(panel_stack))
        self.panel_view.bind(
            "<Configure>",
            lambda event: self.panel_view.itemconfigure(panel_window, width=event.width),
        )
        self.tracking_panel = ttk.Frame(panel_stack)
        self.tracking_panel.grid(row=0, column=0, sticky="new")
        self.tracking_panel.columnconfigure(0, weight=1, minsize=318)
        controls = tk.Frame(
            self.tracking_panel,
            background="white",
            padx=16,
            pady=16,
            highlightbackground="#dfe6ef",
            highlightthickness=1,
        )
        controls.grid(row=0, column=0, sticky="new")
        controls.columnconfigure(0, weight=1)
        ttk.Label(controls, text="입력", style="Section.TLabel").grid(
            row=0, sticky="w", pady=(0, 10)
        )
        self.source_buttons = []
        sources = tk.Frame(controls, background="#e4eaf2")
        sources.grid(row=1, sticky="ew", pady=(0, 12))
        for column, (text, value) in enumerate((("카메라", "camera"), ("동영상", "video"))):
            button = tk.Radiobutton(
                sources,
                text=text,
                variable=self.source,
                value=value,
                command=self.change_source,
                indicatoron=False,
                background="#e4eaf2",
                foreground="#263851",
                selectcolor="#216bea",
                activebackground="#d6e3f9",
                activeforeground="#101c30",
                borderwidth=0,
                pady=11,
                font=("Arial", 12, "bold"),
            )
            button.grid(row=0, column=column, sticky="ew", padx=2, pady=2)
            sources.columnconfigure(column, weight=1)
            self.source_buttons.append(button)
        self.camera_row = ttk.Frame(controls, style="Card.TFrame")
        self.camera_row.grid(row=2, sticky="ew")
        self.camera_row.columnconfigure(0, weight=1)
        # A native macOS dropdown can hold the application's input loop open.
        self.camera_select = ttk.Spinbox(
            self.camera_row,
            state="disabled",
            textvariable=self.camera,
            width=18,
            wrap=True,
        )
        self.camera_select.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.refresh_button = ttk.Button(
            self.camera_row, text="↻ 새로고침", command=self.refresh_cameras
        )
        self.refresh_button.grid(row=0, column=1)
        ttk.Label(self.camera_row, text="카메라 입력 모드").grid(
            row=1, column=0, sticky="w", pady=(8, 0)
        )
        self.camera_mode_select = self.camera_mode_selector(self.camera_row)
        self.camera_mode_select.grid(row=1, column=1, sticky="ew", pady=(8, 0))
        record_check = ttk.Checkbutton(
            self.camera_row, textvariable=self.recording_label, variable=self.save_with_video
        )
        record_check.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.settings_widgets.append(record_check)
        self.video_row = ttk.Frame(controls, style="Card.TFrame")
        self.video_row.columnconfigure(0, weight=1)
        ttk.Label(
            self.video_row, textvariable=self.video_name, wraplength=270, style="Muted.TLabel"
        ).grid(row=0, sticky="w", pady=(0, 8))
        self.test_video_button = ttk.Button(
            self.video_row, text="동영상 선택", command=self.choose_video
        )
        self.test_video_button.grid(row=1, sticky="ew")
        self.flip_check = ttk.Checkbutton(
            controls, text="영상 상하 반전", variable=self.flip_vertical
        )
        self.flip_check.grid(row=3, sticky="w", pady=(8, 0))
        self.settings_widgets.append(self.flip_check)
        ttk.Label(controls, text="추적 방식", style="Section.TLabel").grid(
            row=4, sticky="w", pady=(22, 10)
        )
        modes = tk.Frame(controls, background="#e4eaf2")
        modes.grid(row=5, sticky="ew")
        for column, (text, value) in enumerate(
            (("자동 검출", "YOLO 자동 검출"), ("수동 지정", "수동 지정"))
        ):
            button = tk.Radiobutton(
                modes,
                text=text,
                variable=self.mode,
                value=value,
                command=self.change_mode,
                indicatoron=False,
                background="#e4eaf2",
                foreground="#263851",
                selectcolor="#216bea",
                activebackground="#d6e3f9",
                activeforeground="#101c30",
                borderwidth=0,
                pady=11,
                font=("Arial", 12, "bold"),
            )
            button.grid(row=0, column=column, sticky="ew", padx=2, pady=2)
            modes.columnconfigure(column, weight=1)
            self.settings_widgets.append(button)
            self.mode_buttons.append(button)
        ttk.Label(controls, text="드론 모델", style="Section.TLabel").grid(
            row=6, sticky="w", pady=(22, 10)
        )
        model_row = ttk.Frame(controls, style="Card.TFrame")
        model_row.grid(row=7, sticky="ew")
        model_row.columnconfigure(0, weight=1)
        model_entry = ttk.Entry(model_row, textvariable=self.model, width=18)
        model_entry.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        browse_button = ttk.Button(model_row, text="선택", command=self.browse)
        browse_button.grid(row=0, column=1)
        self.settings_widgets.extend((model_entry, browse_button))
        self.start_button = ttk.Button(
            controls, text="▶  추적 시작", style="Primary.TButton", command=self.start_selected
        )
        self.start_button.grid(row=8, sticky="ew", pady=(22, 10))
        actions = ttk.Frame(controls, style="Card.TFrame")
        actions.grid(row=9, sticky="ew")
        for column in range(2):
            actions.columnconfigure(column, weight=1)
        self.stop_button = ttk.Button(actions, text="■ 정지", command=self.stop, state="disabled")
        self.stop_button.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.clear_button = ttk.Button(
            actions, text="대상 해제", command=self.clear, state="disabled"
        )
        self.clear_button.grid(row=0, column=1, sticky="ew")
        self.pause_button = ttk.Button(
            controls, text="일시정지", command=self.pause_video, state="disabled"
        )
        self.pause_button.grid(row=10, sticky="ew", pady=(8, 0))

        advanced = tk.Frame(
            self.tracking_panel,
            background="white",
            padx=16,
            pady=12,
            highlightbackground="#dfe6ef",
            highlightthickness=1,
        )
        advanced.grid(row=1, column=0, sticky="new", pady=(12, 0))
        advanced.columnconfigure(0, weight=1)
        self.advanced_button = ttk.Button(
            advanced, text="›  고급 설정", command=self.toggle_advanced
        )
        self.advanced_button.grid(row=0, sticky="ew")
        ttk.Label(
            advanced, textvariable=self.advanced_summary, style="Muted.TLabel", wraplength=280
        ).grid(row=1, sticky="w", pady=(8, 0))
        self.advanced_fields = ttk.Frame(advanced, style="Card.TFrame")
        self.advanced_fields.columnconfigure(1, weight=1)
        for row, (label, variable, values) in enumerate(
            (
                ("품질 임계값", self.threshold, None),
                ("처리 장치", self.device, ("cuda", "mps", "cpu")),
                ("화면 목표 FPS", self.preview_fps, ("30", "60")),
            )
        ):
            ttk.Label(self.advanced_fields, text=label).grid(
                row=row, column=0, sticky="w", padx=(0, 10), pady=4
            )
            widget = (
                ttk.Spinbox(
                    self.advanced_fields,
                    textvariable=variable,
                    values=values,
                    state="readonly",
                    width=14,
                    wrap=True,
                )
                if values
                else ttk.Entry(self.advanced_fields, textvariable=variable, width=14)
            )
            widget.grid(row=row, column=1, sticky="ew", pady=4)
            self.settings_widgets.append(widget)
        if supports_coreml():
            coreml = ttk.Checkbutton(
                self.advanced_fields,
                text="드론 검출에 Core ML 사용",
                variable=self.use_coreml,
                command=self.keep_coreml_selection,
            )
            coreml.grid(row=3, column=0, columnspan=2, sticky="w", pady=4)
            self.settings_widgets.append(coreml)
        ttk.Label(
            self.tracking_panel,
            text="수동 지정은 추적할 드론 한 대를 드래그하세요.\n"
            "동영상 테스트는 자동 검출을 사용합니다.",
            style="Muted.TLabel",
            background="#f7f9fc",
            wraplength=310,
        ).grid(row=2, sticky="nw", pady=12)

        from tools.vision_motor_panel import MotorPanel

        self.motor_panel = MotorPanel(
            self.tracking_panel,
            lambda: self.session,
            lambda: self.closing or self.pan_window is not None,
        )
        self.motor_panel.frame.grid(row=3, sticky="ew", pady=(0, 12))
        root.bind("<Escape>", lambda _: self.pan_window and self.pan_window.stop(), add="+")
        root.bind(
            "<FocusOut>",
            lambda event: self.pan_window and self.pan_window.schedule_focus_check(event),
            add="+",
        )

        manual_buttons = ttk.Frame(self.tracking_panel)
        manual_buttons.grid(row=4, sticky="ew")
        for column, (label, channels) in enumerate(
            (("0번 모터 수동 조작", 1), ("0·1번 모터 수동 조작", 2))
        ):
            ttk.Button(
                manual_buttons, text=label, command=lambda n=channels: self.open_pan_control(n)
            ).grid(row=0, column=column, sticky="ew")
            manual_buttons.columnconfigure(column, weight=1)
        self.manual_container = ttk.Frame(self.tracking_panel)
        self.manual_container.grid(row=5, sticky="ew")

        self.learning_panel = tk.Frame(
            panel_stack,
            background="white",
            padx=16,
            pady=16,
            highlightbackground="#dfe6ef",
            highlightthickness=1,
        )
        self.learning_panel.columnconfigure(0, weight=1, minsize=284)
        ttk.Label(self.learning_panel, text="학습 데이터", style="Section.TLabel").grid(
            row=0, sticky="w"
        )
        ttk.Label(
            self.learning_panel,
            text="카메라 원본 사진을 수집하거나\n로컬 영상에서 학습용 프레임을 추출하세요.",
            style="Muted.TLabel",
            wraplength=284,
        ).grid(row=1, sticky="w", pady=(10, 16))
        self.collect_button = ttk.Button(
            self.learning_panel,
            text="학습 프레임 수집",
            command=self.collect_frames,
            state="disabled",
        )
        self.collect_button.grid(row=2, sticky="ew", pady=4)
        self.video_button = ttk.Button(
            self.learning_panel, text="학습용 영상 가져오기", command=self.import_video
        )
        self.video_button.grid(row=3, sticky="ew", pady=4)
        ttk.Button(self.learning_panel, text="수동 라벨 편집기", command=self.edit_labels).grid(
            row=4, sticky="ew", pady=4
        )
        ttk.Button(
            self.learning_panel, text="수동 라벨로 모델 학습", command=self.train_labels
        ).grid(row=5, sticky="ew", pady=4)
        ttk.Separator(self.learning_panel).grid(row=6, sticky="ew", pady=22)
        ttk.Label(self.learning_panel, text="측정 · 평가", style="Section.TLabel").grid(
            row=7, sticky="w"
        )
        ttk.Label(
            self.learning_panel,
            text="추적 정지 후 측정 기록을 저장하고\n같은 세션의 정답 파일로 평가하세요.",
            style="Muted.TLabel",
            wraplength=284,
        ).grid(row=8, sticky="w", pady=(10, 16))
        self.save_metrics_button = ttk.Button(
            self.learning_panel, text="측정 기록 저장", command=self.save_metrics, state="disabled"
        )
        self.save_metrics_button.grid(row=9, sticky="ew", pady=4)
        self.evaluate_button = ttk.Button(
            self.learning_panel,
            text="정답 파일로 평가",
            command=self.evaluate_metrics,
            state="disabled",
        )
        self.evaluate_button.grid(row=10, sticky="ew", pady=4)
        ttk.Label(
            self.learning_panel,
            text="수집·가져오기에서 선택한 폴더에만\n원본 사진을 저장합니다.\n"
            "수동 라벨로 모델 학습에서\n데이터 준비·검수·추가 학습을 진행하세요.",
            style="Muted.TLabel",
            wraplength=284,
        ).grid(row=11, sticky="w", pady=(20, 4))

        preview = tk.Frame(content, background="#f7f9fc")
        preview.grid(row=1, column=1, sticky="nsew")
        self.dashboard_widgets = (panel_container, preview)
        preview.columnconfigure(0, weight=1)
        preview.rowconfigure(0, weight=1)
        viewport = tk.Frame(
            preview, background="#101d30", highlightbackground="#dfe6ef", highlightthickness=1
        )
        viewport.grid(row=0, column=0, sticky="nsew")
        self.canvas = tk.Canvas(viewport, background="#101d30", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self.draw_empty_preview)
        self.canvas.bind("<ButtonPress-1>", self.begin_selection)
        self.canvas.bind("<B1-Motion>", self.move_selection)
        self.canvas.bind("<ButtonRelease-1>", self.end_selection)
        self.preview_badge = tk.Label(
            viewport,
            textvariable=self.observation_state,
            background="#20354c",
            foreground="#c0d0e4",
            padx=12,
            pady=8,
            font=("Arial", 11, "bold"),
        )
        self.preview_badge.place(x=16, y=16)
        stats = tk.Frame(
            preview, background="white", highlightbackground="#dfe6ef", highlightthickness=1
        )
        stats.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        for column, (label, variable) in enumerate(
            (
                ("실제 해상도", self.actual_resolution),
                ("처리 시간", self.processing_time),
                ("대상 관측", self.observed),
            )
        ):
            stats.columnconfigure(column, weight=1, uniform="stat")
            cell = tk.Frame(stats, background="white", padx=18, pady=13)
            cell.grid(row=0, column=column, sticky="ew")
            ttk.Label(cell, text=label, style="Muted.TLabel").pack(anchor="w")
            ttk.Label(cell, textvariable=variable, font=("Arial", 18, "bold")).pack(
                anchor="w", pady=(6, 0)
            )
        ttk.Label(
            preview, textvariable=self.capture_info, style="Muted.TLabel", background="#f7f9fc"
        ).grid(row=2, sticky="w", pady=(10, 2))
        performance_label = ttk.Label(
            preview,
            textvariable=self.performance,
            style="Muted.TLabel",
            background="#f7f9fc",
            wraplength=600,
            justify="left",
        )
        performance_label.grid(row=3, sticky="ew")
        preview.bind(
            "<Configure>",
            lambda event: performance_label.configure(wraplength=max(200, event.width - 10)),
        )
        footer = ttk.Label(
            content,
            textvariable=self.status,
            style="Muted.TLabel",
            background="#f7f9fc",
            wraplength=1000,
            justify="left",
        )
        footer.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(16, 0))
        self.footer = footer
        content.bind("<Configure>", lambda event: footer.configure(wraplength=event.width))
        from tools.video_recording import RecordingPage

        self.recording_page = RecordingPage(content, self, camera_input)
        self.bind_panel_scroll(panel_container)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.update_segments()
        self.refresh_cameras()
        self.next_poll = time.monotonic()
        root.after(0, self.poll)

    def show_page(self):
        recorder = self.recording_page
        if self.page.get() == "recording":
            self.close_pan_control()
            if self.motor_panel is not None:
                self.motor_panel.stop()
            self.heading.set("동영상 촬영")
            self.state_badge.configure(textvariable=recorder.state)
            self.footer.configure(textvariable=recorder.notice)
            for widget in self.dashboard_widgets:
                widget.grid_remove()
            recorder.frame.grid(row=1, column=0, columnspan=2, sticky="nsew")
            recorder.frame.focus_set()
            recorder.update_controls()
            return
        recorder.stop()
        recorder.frame.grid_remove()
        for widget in self.dashboard_widgets:
            widget.grid()
        self.state_badge.configure(textvariable=self.run_state)
        self.footer.configure(textvariable=self.status)
        learning = self.page.get() == "learning"
        motor_panel = getattr(self, "motor_panel", None)
        if learning and motor_panel is not None:
            motor_panel.stop()
        if learning:
            self.close_pan_control()
        self.heading.set("학습 · 평가" if learning else "드론 추적")
        self.tracking_panel.grid_remove()
        self.learning_panel.grid_remove()
        panel = self.learning_panel if learning else self.tracking_panel
        panel.grid(row=0, column=0, sticky="new")
        panel.focus_set()
        self.panel_view.yview_moveto(0)

    def bind_panel_scroll(self, parent):
        pending = [parent]
        while pending:
            widget = pending.pop()
            widget.bind("<MouseWheel>", self.scroll_controls)
            widget.bind("<Button-4>", self.scroll_controls)
            widget.bind("<Button-5>", self.scroll_controls)
            pending.extend(widget.winfo_children())

    def close_pan_control(self):
        if getattr(self, "pan_window", None) is not None:
            self.pan_window.close()
            self.pan_window = None

    def open_pan_control(self, channels):
        from tools.servo0_manual_gui import Servo0Window
        from tools.servo01_manual_gui import Servo01Window

        if self.closing or self.motor_panel.alive():
            self.status.set("카메라 모터 연결을 종료한 뒤 수동 조작을 열어주세요.")
            return
        panel = Servo0Window if channels == 1 else Servo01Window
        same_panel = type(self.pan_window) is panel
        self.close_pan_control()
        if not same_panel:
            self.pan_window = panel(self.manual_container, embedded=True)
            self.bind_panel_scroll(self.pan_window.body)

    def hold_panel_scroll(self, held):
        if self.panel_scroll_held != held:
            self.panel_scroll_held = held
            self.panel_scroll_until = time.monotonic() + PANEL_SCROLL_IDLE_S

    def scroll_panel(self, *args):
        self.panel_view.yview(*args)
        self.panel_scroll_until = time.monotonic() + PANEL_SCROLL_IDLE_S

    def scroll_controls(self, event):
        self.scroll_panel("scroll", -1 if event.num == 4 or event.delta > 0 else 1, "units")
        return "break"

    def update_panel_layout(self, panel):
        width, region = panel.winfo_reqwidth(), self.panel_view.bbox("all")
        if (width, region) != self.panel_layout:
            # Scrolling moves the embedded panel and also emits Configure events.
            self.panel_view.configure(width=width, scrollregion=region)
            self.panel_layout = width, region

    def update_coreml_default(self, *_args):
        if not self.coreml_overridden:
            self.use_coreml.set(coreml_ready(self.model.get()))

    def model_changed(self, *_args):
        has_model = bool(self.model.get().strip())
        if has_model != self.has_drone_model and self.mode.get() == "수동 지정":
            if self.threshold.get() == ("0.65" if has_model else "0.25"):
                self.threshold.set("0.25" if has_model else "0.65")
        self.has_drone_model = has_model
        self.update_coreml_default()
        self.update_advanced_summary()

    def keep_coreml_selection(self):
        self.coreml_overridden = True

    def update_advanced_summary(self, *_args):
        device = (
            "Core ML"
            if self.model.get().strip() and self.use_coreml.get()
            else self.device.get().upper()
        )
        self.advanced_summary.set(
            f"임계값 {self.threshold.get()} · 장치 {device}\n화면 {self.preview_fps.get()}fps"
        )

    def camera_mode_selector(self, parent):
        from tkinter import ttk

        return ttk.Spinbox(
            parent,
            values=tuple(self.camera_modes),
            textvariable=self.resolution,
            state="readonly",
            width=14,
            wrap=True,
        )

    def selected_camera_mode(self, default_fps):
        value = self.resolution.get()
        for label, (size, fps) in self.camera_modes.items():
            if value == label or value == f"{size[0]}×{size[1]}":
                return size, fps or default_fps
        raise ValueError("지원하는 카메라 입력 모드를 선택하세요.")

    def toggle_advanced(self):
        if self.advanced_fields.winfo_manager():
            self.advanced_fields.grid_remove()
            self.advanced_button.configure(text="›  고급 설정")
        else:
            self.advanced_fields.grid(row=2, sticky="ew", pady=(12, 0))
            self.advanced_button.configure(text="⌄  고급 설정")

    def change_source(self):
        if self.session is not None or self.video_thread is not None:
            return
        self.camera_row.grid_remove()
        self.video_row.grid_remove()
        video = self.source.get() == "video"
        (self.video_row if video else self.camera_row).grid(row=2, sticky="ew")
        self.flip_check.configure(
            variable=self.video_flip_vertical if video else self.flip_vertical
        )
        self.update_segments()
        self.update_input_controls()

    def update_segments(self):
        for variable, buttons in (
            (self.source, self.source_buttons),
            (self.mode, self.mode_buttons),
        ):
            for button in buttons:
                color = "white" if button.cget("value") == variable.get() else "#263851"
                button.configure(foreground=color, activeforeground=color)

    @property
    def input_idle(self):
        return (
            not self.closing
            and self.session is None
            and self.video_thread is None
            and self.recording_page.worker is None
        )

    def update_input_controls(self):
        idle = self.input_idle
        cameras_ready = bool(self.cameras) and not self.scanning_cameras
        ready = self.video_path is not None if self.source.get() == "video" else cameras_ready
        self.start_button.configure(state="normal" if idle and ready else "disabled")
        self.camera_select.configure(state="readonly" if idle and cameras_ready else "disabled")
        self.camera_mode_select.configure(
            state="readonly" if idle and cameras_ready else "disabled"
        )
        self.refresh_button.configure(
            state="normal" if idle and not self.scanning_cameras else "disabled",
            text="조회 중…" if self.scanning_cameras else "↻ 새로고침",
        )
        self.recording_page.update_controls()

    def lock_settings(self, locked):
        for widget in self.settings_widgets + self.source_buttons:
            widget.configure(
                state="disabled"
                if locked
                else "readonly"
                if widget.winfo_class() == "TSpinbox"
                else "normal"
            )

    def choose_video(self):
        from tkinter import filedialog

        if not self.input_idle:
            return
        path = filedialog.askopenfilename(
            title="추적 테스트용 로컬 드론 영상 선택 (학습하지 않음)",
            filetypes=[("동영상", "*.mp4 *.mov *.avi *.mkv *.webm"), ("모든 파일", "*.*")],
        )
        if path:
            self.video_path = Path(path).expanduser().resolve()
            self.video_name.set(self.video_path.name)
            self.source.set("video")
            self.change_source()
            self.status.set("동영상 선택 완료 · 추적 시작을 누르세요.")

    def start_selected(self):
        if self.source.get() == "video":
            if self.video_path is None:
                return
            if self.mode.get() != "YOLO 자동 검출":
                self.mode.set("YOLO 자동 검출")
                self.change_mode()
            self.start(video_path=self.video_path)
        else:
            self.start()

    def draw_empty_preview(self, _event=None):
        if self.frame is not None:
            return
        self.render_key = None
        self.canvas.delete("empty")
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        self.canvas.create_text(
            width / 2, height / 2 - 30, text="⊕", fill="#59799c", font=("Arial", 46), tags="empty"
        )
        self.canvas.create_text(
            width / 2,
            height / 2 + 26,
            text="추적할 영상을 기다리고 있습니다",
            fill="#d9e5f4",
            font=("Arial", 16, "bold"),
            tags="empty",
        )
        self.canvas.create_text(
            width / 2,
            height / 2 + 58,
            text="입력을 선택한 뒤 추적 시작을 누르세요",
            fill="#819ab8",
            font=("Arial", 11),
            tags="empty",
        )

    def set_observation(self, text, color="#a9bdd6"):
        set_if_changed(self.observation_state, f"●  {text}")
        if self.preview_badge.cget("foreground") != color:
            self.preview_badge.configure(foreground=color)
        set_if_changed(self.observed, "●  관측 중" if text == "대상 추적 중" else "—  미관측")

    def refresh_cameras(self):
        if not self.input_idle or self.scanning_cameras:
            return
        self.scanning_cameras = True
        self.update_input_controls()
        threading.Thread(
            target=self.read_camera_list, args=(self.camera_results,), daemon=True
        ).start()

    @staticmethod
    def read_camera_list(results):
        try:
            result = list_cameras(), None
        except Exception as exc:
            result = [], str(exc)
        results.put_nowait(result)

    def camera_changed(self, *_args):
        name = self.cameras.get(self.camera.get(), {}).get("name")
        if name != self.selected_camera_name:
            if FIELD_CAMERA in (name, self.selected_camera_name):
                self.flip_vertical.set(name == FIELD_CAMERA)
            self.selected_camera_name = name

    def finish_camera_refresh(self):
        if self.closing:
            return
        try:
            devices, error = self.camera_results.get_nowait()
        except queue.Empty:
            return
        self.scanning_cameras = False
        selected = self.cameras.get(self.camera.get(), {}).get("id")
        empty_label = "연결된 카메라 없음" if error is None else "카메라 목록 조회 실패"
        self.cameras = {}
        for device in devices:
            label = f"{device['kind']} · {device['name']}"
            base, number = label, 2
            while label in self.cameras:
                label, number = f"{base} ({number})", number + 1
            self.cameras[label] = device
        self.camera_select.configure(values=tuple(self.cameras))
        choice = next((d for d in devices if d["id"] == selected), None)
        if choice is None:
            choice = next((d for d in devices if d["builtin"]), devices[0] if devices else None)
        self.camera.set(
            next(label for label, d in self.cameras.items() if d is choice)
            if choice is not None
            else empty_label
        )
        self.camera_changed()
        self.update_input_controls()
        if self.session is None and self.video_thread is None and self.source.get() == "camera":
            message = (
                "카메라를 선택하고 시작하세요. USB 연결 후 목록 새로고침을 누르세요."
                if devices
                else "연결된 카메라가 없습니다. 연결 후 목록 새로고침을 누르세요."
            )
            self.status.set(message if error is None else error)

    def browse(self):
        from tkinter import filedialog

        path = filedialog.askopenfilename(
            title="신뢰하는 로컬 드론 학습 모델 선택", filetypes=[("PyTorch weights", "*.pt")]
        )
        if path:
            self.model.set(path)

    def change_mode(self, _event=None):
        self.threshold.set(
            "0.25" if self.mode.get() == "YOLO 자동 검출" or self.model.get().strip() else "0.65"
        )
        self.update_segments()

    def start(self, video_path=None):
        from tkinter import messagebox

        if not self.input_idle or (video_path is None and self.scanning_cameras):
            return
        try:
            if self.training_window is not None and self.training_window.process is not None:
                raise ValueError("학습 창의 작업을 끝내거나 중지한 뒤 추적을 시작하세요.")
            camera = self.cameras.get(self.camera.get())
            if video_path is None and camera is None:
                raise ValueError(
                    "연결된 카메라를 선택하세요. 목록 새로고침으로 확인할 수 있습니다."
                )
            threshold = float(self.threshold.get())
            if not math.isfinite(threshold) or not 0 < threshold <= 1:
                raise ValueError("임계값은 0 초과 1 이하여야 합니다.")
            resolution, capture_fps = self.selected_camera_mode(default_fps=60)
            if self.preview_fps.get() not in ("30", "60"):
                raise ValueError("화면 목표 FPS는 30 또는 60을 선택하세요.")
            model = None
            automatic = video_path is not None or self.mode.get() == "YOLO 자동 검출"
            if automatic or self.model.get().strip():
                path = Path(self.model.get().strip()).expanduser()
                if path.suffix.lower() != ".pt" or not path.is_file():
                    raise ValueError("기존 로컬 드론 학습 .pt 파일을 선택하세요.")
                model = str(path.resolve())
                self.update_coreml_default()
            recording_parent = None
            if video_path is None and self.save_with_video.get():
                from tkinter import filedialog

                recording_parent = filedialog.askdirectory(
                    title="추적 영상과 측정 기록을 저장할 폴더 선택"
                )
                if not recording_parent or not self.input_idle:
                    return
            self.frame = None
            self.result = None
            self.selection_time = time.monotonic()
            self.canvas.delete("all")
            self.draw_empty_preview()
            if video_path is not None and not video_path.is_file():
                raise ValueError("기존 로컬 동영상 파일을 선택하세요.")
            flip_vertical = (self.video_flip_vertical if video_path else self.flip_vertical).get()
            backgrounds = ()
            if video_path is None:
                backgrounds = self.background_appearances or camera_backgrounds(
                    camera, model, flip_vertical
                )
            device = self.device.get()
            use_coreml = model is not None and self.use_coreml.get()
            self.session = CameraSession(
                camera if video_path is None else None,
                model if automatic else None,
                threshold,
                "coreml" if use_coreml else device,
                resolution,
                capture_fps=capture_fps,
                recording_parent=recording_parent,
                manual_detector_path=None if automatic else model,
                video_path=video_path,
                flip_vertical=flip_vertical,
                background_appearances=backgrounds,
                coreml_fallback_device=device
                if use_coreml and not self.coreml_overridden
                else None,
            )
            self.metrics = self.session.metrics
            self.recording_label.set(
                "영상·측정 녹화 중" if recording_parent else "영상·측정 함께 저장"
            )
            self.metrics.settings["preview_target_fps"] = int(self.preview_fps.get())
            self.save_metrics_button.configure(state="disabled")
            self.evaluate_button.configure(state="disabled")
            self.collect_button.configure(state="normal" if video_path is None else "disabled")
            self.video_button.configure(state="disabled")
            self.test_video_button.configure(state="disabled")
            self.pause_button.configure(state="normal" if video_path is not None else "disabled")
            self.update_input_controls()
            self.lock_settings(True)
            self.stop_button.configure(state="normal")
            self.clear_button.configure(state="disabled" if automatic else "normal")
            self.run_state.set("●  준비 중")
            self.set_observation("입력 연결 중")
            self.actual_resolution.set("—")
            self.processing_time.set("—")
            self.status.set(
                f"영상 테스트 준비 중 · {video_path.name}"
                if video_path is not None
                else f"{self.camera.get()} 연결 중…"
            )
        except (OSError, ValueError) as exc:
            messagebox.showerror("설정 확인", str(exc))

    def stop(self):
        motor_panel = getattr(self, "motor_panel", None)
        if motor_panel is not None:
            motor_panel.stop()
        self.close_pan_control()
        if self.session is not None:
            self.session.request_stop()
            self.status.set("정지 중 · 입력 해제 대기…")
            self.run_state.set("●  정지 중")
        self.stop_button.configure(state="disabled")
        self.clear_button.configure(state="disabled")
        self.frame = None
        self.canvas.delete("all")
        self.drag_start = None
        self.result = None
        self.set_observation("입력 대기")
        self.processing_time.set("—")
        self.draw_empty_preview()

    def collect_frames(self):
        from tkinter import filedialog, messagebox

        session = self.session
        if (
            session is None
            or session.stop.is_set()
            or session.metrics.settings.get("source_type") == "video_test"
        ):
            return
        parent = filedialog.askdirectory(title="원본 학습 사진을 저장할 로컬 폴더 선택")
        if parent:
            try:
                session.start_collection(parent)
                self.collect_button.configure(state="disabled")
                self.status.set(f"학습 사진 수집 · {session.collector.root}")
            except (OSError, ValueError) as exc:
                messagebox.showerror("학습 수집 실패", str(exc))

    def test_video(self):
        from tkinter import filedialog

        if not self.input_idle:
            return
        path = filedialog.askopenfilename(
            title="추적 테스트용 로컬 드론 영상 선택 (학습하지 않음)",
            filetypes=[("동영상", "*.mp4 *.mov *.avi *.mkv *.webm"), ("모든 파일", "*.*")],
        )
        if path:
            if self.mode.get() != "YOLO 자동 검출":
                self.mode.set("YOLO 자동 검출")
                self.change_mode()
            self.start(video_path=Path(path).expanduser().resolve())

    def pause_video(self):
        session = self.session
        if (
            session is None
            or session.stop.is_set()
            or session.metrics.settings.get("source_type") != "video_test"
        ):
            return
        paused = not session.paused.is_set()
        controller = getattr(session, "pan_tilt", None)
        if controller is not None:
            controller.set_paused(paused)
        if paused:
            session.paused.set()
        else:
            session.paused.clear()
        self.pause_button.configure(text="재생" if paused else "일시정지")
        self.run_state.set("●  일시정지" if paused else "●  실행 중")

    def import_video(self, video=None, *, recorded_flip_vertical=None):
        from tkinter import filedialog

        if not self.input_idle:
            return
        if self.training_window is not None and self.training_window.process is not None:
            from tkinter import messagebox

            messagebox.showerror("학습 작업 실행 중", "학습 창의 작업을 끝내거나 중지하세요.")
            return
        if video is None:
            video = filedialog.askopenfilename(
                title="추가 학습용 로컬 동영상 선택",
                filetypes=[("동영상", "*.mp4 *.mov *.avi *.mkv *.webm"), ("모든 파일", "*.*")],
            )
        if not video:
            return
        parent = filedialog.askdirectory(title="추출한 원본 프레임을 저장할 폴더 선택")
        if not parent:
            return
        from uuid import uuid4

        output = Path(parent) / f"video-{uuid4().hex[:12]}"
        if self.page.get() == "recording":
            self.page.set("learning")
            self.show_page()
        self.video_cancel.clear()
        self.video_button.configure(state="disabled")
        self.test_video_button.configure(state="disabled")
        self.lock_settings(True)
        self.run_state.set("●  프레임 추출 중")
        self.status.set("동영상 프레임 추출 중 · 카메라 없이 로컬 파일을 읽습니다.")
        self.video_thread = threading.Thread(
            target=self.extract_video, args=(video, output, recorded_flip_vertical), daemon=True
        )
        self.update_input_controls()
        self.video_thread.start()

    def extract_video(self, video, output, recorded_flip_vertical=None):
        from tools.video_frames import extract_video

        try:
            report = extract_video(
                video,
                output,
                cancel=self.video_cancel,
                recorded_flip_vertical=recorded_flip_vertical,
            )
            self.video_results.put((output, len(report["samples"]), None))
        except Exception as exc:
            self.video_results.put((output, 0, str(exc)))

    def finish_video_import(self):
        from tkinter import messagebox

        try:
            output, count, error = self.video_results.get_nowait()
        except queue.Empty:
            return
        self.video_thread = None
        if self.closing:
            return
        self.video_button.configure(state="normal")
        self.test_video_button.configure(state="normal")
        self.lock_settings(False)
        self.run_state.set("●  대기")
        self.update_input_controls()
        if error:
            self.status.set(f"동영상 가져오기 실패 · {output}")
            messagebox.showerror("동영상 가져오기 실패", error)
        else:
            self.status.set(f"동영상 {count}장 추출 완료 · {output}")
            messagebox.showinfo(
                "라벨 검수 후 추가 학습",
                f"{count}장 저장: {output}\n\n"
                "수동 라벨 편집기에서 드론 박스와 배경을 검수 완료 저장(annotations.json)하세요.\n"
                "수동 라벨로 모델 학습에서 독립 촬영 그룹을 지정해 준비·학습합니다.\n"
                "자세한 순서: docs/retraining.md",
            )

    def save_metrics(self):
        from tempfile import NamedTemporaryFile
        from tkinter import filedialog, messagebox

        if self.session is not None or self.metrics is None:
            return
        path = filedialog.asksaveasfilename(
            title="로컬 측정 기록 저장",
            defaultextension=".json",
            initialfile=f"tracking-{self.metrics.session_id[:8]}.json",
            initialdir=self.metrics.settings.get("collection_path", ""),
            filetypes=[("JSON", "*.json")],
        )
        if path:
            temporary = None
            try:
                destination = Path(path)
                if destination.is_file():
                    paired = self.metrics.settings.get("tracking_recording")
                    if paired:
                        full_record = Path(paired["directory"]) / "measurement.json"
                        if full_record.is_file() and destination.samefile(full_record):
                            self.status.set(f"영상과 함께 저장된 전체 측정 기록 · {full_record}")
                            return
                    bundle_record = destination.parent / "measurement.json"
                    if (
                        (destination.parent / "review.html").is_file()
                        and bundle_record.is_file()
                        and destination.samefile(bundle_record)
                    ):
                        raise ValueError("영상에 연결된 측정 기록입니다. 다른 이름으로 저장하세요.")
                # Replace only the chosen name; another recording can share its inode.
                with NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=destination.parent, delete=False
                ) as file:
                    temporary = Path(file.name)
                    json.dump(
                        self.metrics.report(), file, ensure_ascii=False, indent=2, allow_nan=False
                    )
                temporary.replace(destination)
                self.status.set("측정 JSON 저장 완료")
            except (OSError, ValueError) as exc:
                messagebox.showerror("측정 저장 실패", str(exc))
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    def evaluate_metrics(self):
        from tkinter import filedialog, messagebox

        from tools.validate_config import strict_json

        if self.session is not None or self.metrics is None:
            return
        path = filedialog.askopenfilename(
            title="같은 측정 세션의 정답 파일 선택", filetypes=[("JSON", "*.json")]
        )
        if path:
            try:
                result = evaluate(
                    self.metrics.report(), strict_json(Path(path).read_text(encoding="utf-8"))
                )
                messagebox.showinfo("추적 박스 평가", evaluation_text(result))
            except (OSError, ValueError) as exc:
                messagebox.showerror("평가 실패", str(exc))

    def interrupt_manual_tracking(self):
        self.session.requested_box = None
        self.session.manual_displayed_at = None
        motor_panel = getattr(self, "motor_panel", None)
        if motor_panel is not None:
            motor_panel.stop_tilt_tracking()
        self.session.manual_target_lost = True

    def clear(self):
        if self.session and not self.session.model_path:
            self.interrupt_manual_tracking()
            self.selection_time = time.monotonic()
            put_latest(self.session.selections, None)
            self.result = None
            self.render_key = None
            self.set_observation("대상 지정 대기")
            self.status.set("대상 해제 · 드론을 다시 드래그하세요.")

    def begin_selection(self, event):
        if self.frame is not None and self.session and not self.session.model_path:
            x, y = self.display_offset
            h, w = self.frame.shape[:2]
            if not (
                x <= event.x < x + w * self.display_scale
                and y <= event.y < y + h * self.display_scale
            ):
                return
            self.interrupt_manual_tracking()
            self.canvas.focus_set()
            self.drag_start = (event.x, event.y)
            self.canvas.delete("selection")
            self.selection = self.canvas.create_rectangle(
                event.x, event.y, event.x, event.y, outline="#fbbf24", width=2, tags="selection"
            )

    def move_selection(self, event):
        if self.drag_start:
            self.canvas.coords(self.selection, *self.drag_start, event.x, event.y)

    def end_selection(self, event):
        if self.drag_start is None:
            return
        drag_x, drag_y = self.drag_start
        self.drag_start = None
        self.canvas.delete("selection")
        if self.frame is None or self.session is None:
            return
        if not 0 <= time.monotonic() - self.last_display <= MAX_AGE_S:
            self.status.set("새 영상이 표시되면 드론을 다시 지정하세요.")
            return
        import cv2

        x, y = self.display_offset
        start = (
            (drag_x - x) / self.display_scale,
            (drag_y - y) / self.display_scale,
        )
        end = ((event.x - x) / self.display_scale, (event.y - y) / self.display_scale)
        height, width = self.frame.shape[:2]
        box = selection_box(start, end, width, height)
        if box:
            x1, y1, x2, y2 = box
            template = cv2.cvtColor(self.frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
            if template.std() < 5:
                self.status.set("무늬가 너무 적습니다. 드론 외형이 들어오도록 다시 지정하세요.")
            else:
                self.selection_time = time.monotonic()
                self.session.requested_box = box
                put_latest(self.session.selections, (template, box, self.frame, self.last_display))
                self.result = None
                self.render_key = None

    def poll(self):
        self.finish_camera_refresh()
        self.finish_video_import()
        if not self.closing:
            self.recording_page.poll()
        motor_panel = getattr(self, "motor_panel", None)
        if motor_panel is not None:
            motor_panel.poll()
        session = self.session
        if session is not None:
            if "coreml_fallback" in session.metrics.settings and self.use_coreml.get():
                self.use_coreml.set(False)
            video_input = session.metrics.settings.get("source_type") == "video_test"
            recording = getattr(session.metrics, "recording", None)
            if recording is not None and (recording.error or recording.journal_error):
                set_if_changed(self.recording_label, "영상·측정 저장 오류")
            try:
                error = session.errors.get_nowait()
                self.stop()
                self.status.set(error)
            except queue.Empty:
                pass
            now = time.monotonic()
            manual_link = self.pan_window.link if self.pan_window is not None else None
            pause_preview = (
                (self.panel_scroll_held or now < self.panel_scroll_until)
                and not video_input
                and self.drag_start is None
                and (motor_panel is None or not motor_panel.alive())
                and (manual_link is None or manual_link.device is None)
            )
            refresh_preview = (
                video_input
                or self.drag_start is not None
                or now >= self.panel_scroll_until
                or now >= self.next_scroll_preview
                or self.preview_fps.get() == "30"
            )
            if session.stop.is_set():
                if not self.closing and not session.alive():
                    session.finish()
                    self.metrics = session.metrics
                    self.session = None
                    self.recording_label.set("영상·측정 함께 저장")
                    self.save_metrics_button.configure(state="normal")
                    self.evaluate_button.configure(state="normal")
                    self.collect_button.configure(state="disabled")
                    self.video_button.configure(state="normal")
                    self.test_video_button.configure(state="normal")
                    self.pause_button.configure(state="disabled", text="일시정지")
                    self.update_input_controls()
                    self.lock_settings(False)
                    self.stop_button.configure(state="disabled")
                    self.clear_button.configure(state="disabled")
                    self.run_state.set("●  오류" if session.metrics.error else "●  정지")
                    self.set_observation("입력 종료")
                    self.frame = None
                    self.result = None
                    self.drag_start = None
                    self.processing_time.set("—")
                    self.canvas.delete("all")
                    self.draw_empty_preview()
                    if video_input and session.metrics.settings.get("video_complete"):
                        self.status.set("영상 테스트 완료 · 측정 기록 저장 / 정답 파일로 평가 가능")
                    elif self.status.get().startswith("정지 중"):
                        self.status.set(
                            "영상 테스트 중단 · 전체 영상 평가는 완료 후 가능합니다."
                            if video_input
                            else "정지 · 카메라 해제 완료"
                        )
                    self.report_recording()
            elif pause_preview:
                if self.frame is not None:
                    self.set_observation("스크롤 중 · 미리보기 대기")
                    set_if_changed(self.status, "스크롤 중 · 미리보기 대기")
                    set_if_changed(self.processing_time, "—")
            elif refresh_preview:
                self.next_scroll_preview = now + SCROLL_PREVIEW_INTERVAL_S
                previous_display = getattr(self, "last_display", 0)
                previous_frame = self.frame
                try:
                    self.result = session.results.get_nowait()
                    if video_input:
                        self.last_display, self.frame = self.result[0], self.result[6]
                        self.video_progress = self.result[7]
                        self.result = self.result[:6]
                    if self.result[0] < self.selection_time:
                        self.result = None
                except queue.Empty:
                    pass
                try:
                    self.last_display, self.frame = session.previews.get_nowait()
                except queue.Empty:
                    pass
                now = time.monotonic()
                captured = getattr(self, "last_display", 0)
                age = now - captured
                if self.frame is not None and (video_input or age <= MAX_AGE_S):
                    frame = self.frame
                    h, w = frame.shape[:2]
                    if (
                        self.drag_start is not None
                        and previous_frame is not None
                        and (
                            now - previous_display > MAX_AGE_S or previous_frame.shape[:2] != (h, w)
                        )
                    ):
                        self.drag_start = None
                        self.canvas.delete("selection")
                    set_if_changed(self.actual_resolution, f"{w}×{h}")
                    paused = video_input and session.paused.is_set()
                    set_if_changed(self.run_state, "●  일시정지" if paused else "●  실행 중")
                    set_if_changed(
                        self.capture_info,
                        f"영상 원본 {w}×{h} · {self.video_progress[0]:.2f}초"
                        if video_input
                        else f"실제 {w}×{h} / 요청 {session.resolution[0]}×{session.resolution[1]}"
                        + (f" · 수동 {session.manual_engine}" if not session.model_path else ""),
                    )
                    if video_input:
                        observation = (
                            self.result
                            if self.result is not None
                            and self.result[0] == captured
                            and self.result[1] == (h, w)
                            else None
                        )
                    elif self.drag_start is None:
                        observation = observation_for_preview(self.result, captured, (h, w), now)
                    else:
                        observation = None
                    detection = observation[2] if observation else None
                    set_if_changed(
                        self.processing_time,
                        f"{observation[3] * 1000:.0f}ms" if observation else "—",
                    )
                    state = "대상 추적 중" if detection else "대상 미관측"
                    if observation and not detection:
                        if observation[5] == "지정 대기":
                            state = "대상 지정 대기"
                        elif observation[5] == "재검색":
                            state = "대상 소실 · 재검색"
                        elif observation[5].startswith("재획득 확인 중"):
                            state = observation[5]
                    self.set_observation(state, "#46df98" if detection else "#a9bdd6")
                    info = (
                        "대상 미관측"
                        if session.model_path
                        else "드론을 드래그해 지정하세요 / 대상 소실"
                    )
                    if observation and observation[5] == "재검색":
                        info = "대상 소실 · 추적 갱신 중단 · 현재 영상에서 재검색"
                    elif observation and observation[5].startswith("재획득 확인 중"):
                        info = f"{observation[5]} · 추적 갱신 중단 · 다음 관측 대기"
                    region = observation[4] if observation else None
                    if region == (0, 0, w, h):
                        region = None
                    box = tuple(int(v) for v in detection[:4]) if detection else None
                    if detection:
                        x1, y1, x2, y2 = box
                        center = ((x1 + x2) // 2, (y1 + y2) // 2)
                        info = (
                            f"최근 관측 · {observation[5]} 품질 {detection[4]:.2f} · "
                            f"중심 오차 x={center[0] - w // 2:+d}, y={center[1] - h // 2:+d}px · "
                            f"{(now - observation[0]) * 1000:.0f}ms 전"
                        )
                    canvas_size = (self.canvas.winfo_width(), self.canvas.winfo_height())
                    # Published frames stay unchanged; only pixel inputs invalidate the image.
                    render_key = (captured, id(frame), box, region, canvas_size)
                    if render_key != self.render_key:
                        import cv2
                        from PIL import Image, ImageTk

                        scale = min(canvas_size[0] / w, canvas_size[1] / h)
                        size = (max(1, int(w * scale)), max(1, int(h * scale)))
                        preview = cv2.resize(frame, size, interpolation=cv2.INTER_LINEAR)

                        def preview_point(point):
                            x, y = point
                            return x * size[0] // w, y * size[1] // h

                        # Draw after resizing so downsampling cannot erase thin overlays.
                        crosshair = preview_point((w // 2, h // 2))
                        cv2.drawMarker(
                            preview,
                            crosshair,
                            (255, 255, 255),
                            cv2.MARKER_CROSS,
                            max(1, int(20 * scale)),
                            1,
                        )
                        if region is not None:
                            cv2.rectangle(
                                preview,
                                preview_point(region[:2]),
                                preview_point(region[2:]),
                                (255, 180, 0),
                                1,
                            )
                        if box is not None:
                            cv2.rectangle(
                                preview,
                                preview_point(box[:2]),
                                preview_point(box[2:]),
                                (80, 220, 80),
                                max(1, round(2 * scale)),
                            )
                            cv2.line(preview, crosshair, preview_point(center), (80, 220, 80), 1)
                        rgb = cv2.cvtColor(preview, cv2.COLOR_BGR2RGB)
                        self.photo = ImageTk.PhotoImage(Image.fromarray(rgb))
                        offset = (
                            (canvas_size[0] - size[0]) // 2,
                            (canvas_size[1] - size[1]) // 2,
                        )
                        if self.drag_start is not None and (
                            scale != self.display_scale or offset != self.display_offset
                        ):
                            self.drag_start = None
                        self.canvas.delete("all" if self.drag_start is None else "preview")
                        self.display_scale, self.display_offset = scale, offset
                        self.canvas.create_image(
                            *offset, anchor="nw", image=self.photo, tags="preview"
                        )
                        if self.drag_start is not None:
                            self.canvas.tag_lower("preview")
                        if not session.model_path:
                            # Paint the selected frame before Tk can process a mouse release.
                            self.canvas.update_idletasks()
                        self.render_key = render_key
                        session.metrics.displayed(captured, time.monotonic())
                    if not session.model_path:
                        session.manual_displayed_at = observation[0] if detection else None
                    processing = (
                        f" · 추적 처리 {observation[3] * 1000:.0f}ms" if observation else ""
                    )
                    if observation and observation[4] != (0, 0, w, h):
                        x1, y1, x2, y2 = observation[4]
                        processing += f" · 크롭 {x2 - x1}×{y2 - y1}"
                    if video_input:
                        state = "일시정지" if session.paused.is_set() else "재생"
                        count = self.video_progress[1]
                        set_if_changed(
                            self.status,
                            f"영상 테스트 {state} · {count}/"
                            f"{session.metrics.settings['video_frame_count']}프레임 · "
                            f"{info}{processing}",
                        )
                        if observation is not None:
                            session.video_displayed = count
                            session.display_ack.set()
                    else:
                        self.status.set(f"{info}{processing} · 영상 {age * 1000:.0f}ms")
                elif self.frame is not None:
                    self.frame = None
                    self.drag_start = None
                    self.canvas.delete("all")
                    self.set_observation("새 영상 대기")
                    self.run_state.set("●  입력 대기")
                    self.processing_time.set("—")
                    self.draw_empty_preview()
                    self.status.set("새 영상 대기 · 대상 관측 무효")
            controller = getattr(session, "pan_tilt", None)
            command = controller.snapshot(blocking=False) if controller is not None else None
            performance = performance_text(session.metrics.snapshot())
            if command is not None:
                limit = " · 범위 제한" if command.saturated else ""
                if getattr(controller, "nominal_ticks", False):
                    pan_tick = round(330 - command.pan_deg / 0.72)
                    tilt_tick = round(330 - command.tilt_deg / 0.72)
                    performance += (
                        f" · 모터 목표 {command.state}: 0번 {pan_tick} / 1번 {tilt_tick}틱{limit}"
                    )
                else:
                    performance += (
                        f" · 모의 {command.state}: 팬 {command.pan_deg:.1f}° / "
                        f"틸트 {command.tilt_deg:.1f}°{limit}"
                    )
            if session.collector is not None:
                collector = session.collector
                performance += (
                    f" · 학습 PNG {len(collector.samples)}장"
                    + f" / 저장 큐 누락 {collector.dropped}"
                    + (f" · 저장 오류: {collector.error}" if collector.error else "")
                )
            set_if_changed(self.performance, performance)
        now = time.monotonic()
        fps = 30 if self.preview_fps.get() == "30" else 60
        # Keep the cadence across render time; do not queue missed refreshes.
        self.next_poll = max(self.next_poll + 1 / fps, now)
        self.root.after(max(1, math.ceil((self.next_poll - now) * 1000)), self.poll)

    def edit_labels(self):
        from tools.label_editor import LabelEditor

        if self.closing:
            return
        if self.label_editor is not None and self.label_editor.window.winfo_exists():
            self.label_editor.window.lift()
        else:
            self.label_editor = LabelEditor(self.root)

    def train_labels(self):
        from tools.training_gui import TrainingWindow

        if self.closing:
            return
        if self.training_window is not None and self.training_window.window.winfo_exists():
            self.training_window.window.lift()
        else:
            self.training_window = TrainingWindow(self.root, can_run=lambda: self.input_idle)

    def close(self):
        if self.closing:
            return
        self.closing = True
        motor_panel = getattr(self, "motor_panel", None)
        if motor_panel is not None:
            motor_panel.stop()
        self.close_pan_control()
        if (
            self.label_editor is not None
            and self.label_editor.window.winfo_exists()
            and not self.label_editor.request_close()
        ):
            self.closing = False
            return
        if (
            self.training_window is not None
            and self.training_window.window.winfo_exists()
            and not self.training_window.request_close()
        ):
            self.closing = False
            if self.training_window.closing:
                self.root.after(50, self.close)
            return
        self.video_cancel.set()
        self.recording_page.stop()
        self.stop()
        self.finish_close()

    def report_recording(self):
        saved = self.metrics.settings.get("tracking_recording") if self.metrics else None
        if saved:
            reason = saved["error"] or self.metrics.error
            if reason:
                from tkinter import messagebox

                message = f"{reason}\n기록 폴더 · {saved['directory']}"
                self.status.set(message)
                messagebox.showwarning("추적 녹화 결과 확인", message, parent=self.root)
            else:
                self.status.set(f"영상·측정 저장 완료 · {saved['directory']}")

    def finish_close(self):
        motor_panel = getattr(self, "motor_panel", None)
        self.recording_page.poll()
        if (
            self.session
            and self.session.alive()
            or self.video_thread
            and self.video_thread.is_alive()
            or motor_panel is not None
            and motor_panel.alive()
            or self.recording_page.worker is not None
        ):
            self.root.after(50, self.finish_close)
        else:
            if self.session is not None:
                self.session.finish()
                self.session = None
                self.report_recording()
            self.scanning_cameras = False
            self.root.destroy()


def main(*, manual_channels=None):
    import tkinter as tk

    root = tk.Tk()
    app = CameraGUI(root)
    if manual_channels is not None:
        app.open_pan_control(manual_channels)
    root.mainloop()


if __name__ == "__main__":
    main()
