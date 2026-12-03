"""Manual controls for the two-channel servo01_manual_safe sketch."""

import json

from tools.local_preferences import LOCAL_CONFIG, write_preference
from tools.servo0_manual_gui import (
    HOLD_INTERVAL,
    LEFT_TICKS,
    RIGHT_TICKS,
    ManualControl,
    Servo0Link,
    Servo0Window,
    angle_to_ticks,
)

TILT_MIN_TICKS = 80
TILT_MAX_TICKS = 330
PAN_CENTER_TICKS = (RIGHT_TICKS + LEFT_TICKS) // 2
TILT_CENTER_TICKS = (TILT_MIN_TICKS + TILT_MAX_TICKS) // 2
HOME_PREFERENCE = LOCAL_CONFIG / "servo01-auto-home.json"


def load_auto_home(path=HOME_PREFERENCE):
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(record, dict) and record.get("auto_home") is True
    except (OSError, ValueError):
        return False


def save_auto_home(enabled, path=HOME_PREFERENCE):
    write_preference(path, {"auto_home": enabled})


class Servo01Link(Servo0Link):
    sketch = "SERVO01_PAIR"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.boot_sketch = None
        self.channel = 0
        self.pending_channel = None
        self.initialized = [False, False]
        self.channel_ticks = [None, None]
        self.bounds = None

    def valid_current_ticks(self, ticks):
        channel = self.pending_channel if self.pending == "CHANNEL" else self.channel
        return self.in_range(channel, ticks)

    def in_range(self, channel, ticks):
        return (
            self.bounds is not None and self.bounds[channel][0] <= ticks <= self.bounds[channel][1]
        )

    def home_in_range(self):
        return self.in_range(0, PAN_CENTER_TICKS) and self.in_range(1, TILT_CENTER_TICKS)

    def initialize(self, angle):
        if self.channel != 0 or not self.in_range(0, angle_to_ticks(angle)):
            raise ValueError("0번 초기 출력이 확인된 범위를 벗어났습니다.")
        return super().initialize(angle)

    def move_to(self, angle):
        if self.channel != 0 or not self.in_range(0, angle_to_ticks(angle)):
            raise ValueError("0번 목표가 확인된 범위를 벗어났습니다.")
        return super().move_to(angle)

    def select(self, channel):
        if channel not in (0, 1):
            raise ValueError("잘못된 채널입니다.")
        if self.armed and not self.initialized[channel]:
            raise ValueError("먼저 해당 모터의 초기 출력을 설정하세요.")
        self.pending_channel = channel
        expected = "current" if self.initialized[channel] else None
        return self.send("CHANNEL", "SELECTED", expected, channel)

    def initialize_tilt(self, ticks):
        if self.channel != 1 or self.ticks is not None or self.armed:
            raise ValueError("1번 모터를 잠금 상태에서 초기화하세요.")
        if not isinstance(ticks, int) or not self.in_range(1, ticks):
            raise ValueError("1번 초기 출력이 확인된 범위를 벗어났습니다.")
        return self.send("INIT", "INITIALIZED", ticks, ticks)

    def pair(self, pan, tilt):
        if not self.armed or pan not in (-1, 0, 1) or tilt not in (-1, 0, 1):
            raise ValueError("두 축의 이동 명령이 올바르지 않습니다.")
        values = "".join(
            "+" if direction > 0 else "-" if direction < 0 else "0" for direction in (pan, tilt)
        )
        return self.send("PAIR", "PAIR", "current", values)

    def home(self):
        if self.sketch != "SERVO01_HOME" or not self.armed or not all(self.initialized):
            raise ValueError("두 축 영점 복귀를 지원하는 스케치와 초기 출력이 필요합니다.")
        if not self.home_in_range():
            raise ValueError("205틱이 확인된 두 축 범위를 벗어났습니다.")
        return self.send("HOME", "HOME", "current")

    def write(self, message):
        last_sent = self.last_sent
        result = super().write(message)
        if message.startswith("STOP,"):
            self.last_sent = last_sent
        return result

    def interrupt_axis(self, channel):
        if self.ready and self.armed and self.device is not None:
            return self.write(f"STOP,{self.session},{channel}")
        return False

    def handle_line(self, line):
        command = self.pending
        previous_armed = self.armed
        fields = line.split(",")
        if fields[0] == "LIMITS":
            if (
                command != "HELLO"
                or self.bounds is not None
                or len(fields) != 6
                or fields[1] != self.session
                or not all(v.isascii() and v.isdecimal() and len(v) <= 3 for v in fields[2:])
            ):
                self.fail("수동 모터의 범위 응답이 올바르지 않습니다.")
                return
            low0, high0, low1, high1 = map(int, fields[2:])
            if not (
                RIGHT_TICKS <= low0 < high0 <= LEFT_TICKS
                and TILT_MIN_TICKS <= low1 < high1 <= TILT_MAX_TICKS
            ):
                self.fail("두 축 운용 범위를 확인할 수 없습니다.")
                return
            self.bounds = ((low0, high0), (low1, high1))
            return
        if len(fields) >= 2 and fields[1] in {"SERVO01_PAIR", "SERVO01_HOME"}:
            if fields[0] == "BOOT":
                if command != "startup":
                    self.fail("Uno가 재시작되었습니다. 다시 연결하고 구동을 허가하세요.")
                    return
                self.boot_sketch = self.sketch = fields[1]
            elif fields[0] == "READY" and command == "HELLO":
                if self.boot_sketch is not None and self.boot_sketch != fields[1]:
                    self.fail("스케치 시작 및 준비 응답이 다릅니다.")
                    return
                self.sketch = fields[1]
        if fields[0] == "READY" and self.bounds is None:
            self.fail("설치별 두 축 범위를 보고하는 수동 펌웨어가 필요합니다.")
            return
        if command in {"PAIR", "DISARM", "SET", "HOME"} and fields[0] == "ACK":
            if (
                len(fields) != 5
                or fields[1] != self.session
                or fields[2] != str(self.pending_sequence)
                or fields[3]
                != {"PAIR": "PAIR", "DISARM": "DISARMED", "SET": "TARGET", "HOME": "HOME"}[command]
            ):
                self.fail("두 축의 명령 응답이 올바르지 않습니다.")
                return
            try:
                values = [int(value) for value in fields[4].split(":")]
            except ValueError:
                values = []
            if len(values) != 2 or any(
                not (self.in_range(channel, ticks) if self.initialized[channel] else ticks == -1)
                for channel, ticks in enumerate(values)
            ):
                self.fail("두 축의 PWM 응답이 올바르지 않습니다.")
                return
            self.channel_ticks = [None if value == -1 else value for value in values]
            self.ticks = self.channel_ticks[self.channel]
            self.armed = command != "DISARM"
            self.pending = None
            return
        super().handle_line(line)
        if self.ready and command and self.pending is None:
            if command == "CHANNEL":
                self.channel = self.pending_channel
                self.pending_channel = None
                self.armed = previous_armed
            self.initialized[self.channel] = self.ticks is not None
            self.channel_ticks[self.channel] = self.ticks


class Servo01Control(ManualControl):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.reverse_tilt = False
        self.homing = False
        self.home_sent = False

    def begin_home(self):
        if not self.link.armed or not all(self.link.initialized):
            raise ValueError("먼저 두 축의 초기 출력과 구동 허가가 필요합니다.")
        if not self.link.home_in_range():
            raise ValueError("205틱이 확인된 두 축 범위를 벗어났습니다.")
        self.keys.clear()
        self.goal = None
        self.link.interrupt_motion()
        self.homing, self.home_sent = True, False

    def cancel_home(self):
        if self.homing:
            self.homing = False
            self.link.interrupt_motion()

    def stop(self):
        self.homing = False
        super().stop()

    def press(self, key):
        if not self.can_press(key):
            return
        if key in self.keys:
            return
        self.cancel_home()
        if self.goal is not None:
            self.goal = None
            self.link.interrupt_motion()
        self.keys.add(key)
        channel = 0 if key in {"a", "d", "left", "right"} else 1
        if self.directions()[channel] == 0:
            self.link.interrupt_axis(channel)

    def directions(self):
        pan = int(bool(self.keys & {"a", "left"})) - int(bool(self.keys & {"d", "right"}))
        tilt = int(bool(self.keys & {"w", "up"})) - int(bool(self.keys & {"s", "down"}))
        if self.reverse_tilt:
            tilt = -tilt
        return (pan if self.link.initialized[0] else 0, tilt if self.link.initialized[1] else 0)

    def release(self, key):
        self.blocked_keys.discard(key)
        if key in self.keys:
            self.keys.remove(key)
            channel = 0 if key in {"a", "d", "left", "right"} else 1
            self.link.interrupt_axis(channel)

    def release_all(self):
        self.blocked_keys.update(self.keys)
        if self.keys:
            self.keys.clear()
            self.link.interrupt_motion()

    def move_to(self, angle):
        if not self.link.initialized[0]:
            raise ValueError("먼저 0번 모터의 초기 출력을 설정하세요.")
        if not self.link.in_range(0, angle_to_ticks(angle)):
            raise ValueError("0번 목표가 확인된 범위를 벗어났습니다.")
        self.cancel_home()
        super().move_to(angle)

    def poll(self):
        self.link.poll()
        if not self.link.ready:
            self.keys.clear()
            self.goal = None
            self.homing = False
            self.lock_requested = False
            return
        if self.lock_requested:
            self.keys.clear()
            if not self.link.pending:
                if self.link.armed:
                    self.link.disarm()
                else:
                    self.lock_requested = False
            return
        if not self.link.armed or self.link.pending:
            return
        now = self.clock()
        if self.homing:
            if self.home_sent and self.link.channel_ticks == [PAN_CENTER_TICKS, TILT_CENTER_TICKS]:
                self.homing = False
                self.link.hold()
            elif now - self.link.last_sent >= HOLD_INTERVAL:
                self.home_sent = self.link.home()
        elif self.goal is not None:
            if self.link.channel != 0:
                self.link.select(0)
            elif self.link.ticks == angle_to_ticks(self.goal) and not self.goal_unsent:
                self.goal = None
                self.link.hold()
            elif self.goal_unsent or now - self.link.last_sent >= HOLD_INTERVAL:
                self.link.move_to(self.goal)
                self.goal_unsent = False
        elif now - self.link.last_sent >= HOLD_INTERVAL:
            self.link.pair(*self.directions())


class Servo01Window(Servo0Window):
    direction_keys = ("a", "d", "left", "right", "w", "s", "up", "down")
    firmware_confirmation = "장착 상태에 맞는 두 축 범위가 설정된 수동 스케치 업로드 확인"
    link_class = Servo01Link
    control_class = Servo01Control
    title = "0·1번 모터 수동 조작"
    heading = "0번: A/D, ←/→    ·    1번: W/S, ↑/↓"
    sketch_name = "servo01_manual_safe"
    pad_text = "W / ↑\nA / ←             D / →\nS / ↓"
    footer = (
        "두 축은 장치가 보고한 설치별 명령 범위에서만 움직입니다.\n"
        "1번의 실제 위쪽 방향을 확인하세요. 0~180 숫자는 0번 명령 눈금입니다.\n"
        "키를 놓거나 잠근 뒤에도 마지막 PWM 목표까지 움직일 수 있습니다."
    )

    def __init__(self, parent, *, embedded=False):
        import tkinter as tk
        from tkinter import ttk

        self.pending_init = None
        self.auto_start_pending = False
        self.home_flow = None
        self.range_confirmed = tk.BooleanVar(master=parent, value=False)
        self.auto_home_saved = load_auto_home()
        super().__init__(parent, embedded=embedded)
        if not embedded:
            self.window.geometry("760x560")
        ttk.Button(self.controls_row, text="1번 초기 출력", command=self.initialize_tilt).pack(
            side="left"
        )
        self.auto_home = tk.BooleanVar(value=self.auto_home_saved)
        ttk.Checkbutton(
            self.controls_row.master,
            text="표시된 두 축 범위의 모든 조합에서 간섭이 없음을 확인",
            variable=self.range_confirmed,
            command=self.range_confirmation_changed,
        ).pack(anchor="w", before=self.controls_row)
        ttk.Checkbutton(
            self.pad.master,
            text="구동 허가 시 두 축 205틱 복귀",
            variable=self.auto_home,
            command=self.toggle_auto_home,
        ).pack(anchor="w", before=self.controls_row)
        ttk.Label(
            self.pad.master,
            text="연결 후 이번 세션의 구동 허가를 눌러 복귀합니다.\n"
            "첫 출력이나 서보 전원 연결 시 바로 움직일 수 있습니다.\n"
            "실제 축 위치는 감지하지 않습니다.",
            wraplength=270 if embedded else 510,
        ).pack(anchor="w", before=self.controls_row)
        self.reverse = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            self.pad.master,
            text="1번 W/S 방향 반전",
            variable=self.reverse,
            command=self.set_reverse,
        ).pack(anchor="w")

    def set_reverse(self):
        self.stop()
        if self.control is not None:
            self.control.reverse_tilt = self.reverse.get()

    def connect(self):
        previous_link = getattr(self, "link", None)
        super().connect()
        if self.control is not None:
            self.control.reverse_tilt = self.reverse.get()
            if getattr(self, "link", None) is not previous_link:
                self.range_confirmed.set(False)
                self.auto_start_pending = False
                self.home_flow = None
                self.pending_init = None

    def stop(self):
        self.pending_init = None
        self.auto_start_pending = False
        self.home_flow = None
        super().stop()

    def toggle_auto_home(self):
        enabled = self.auto_home.get()
        self.stop()
        try:
            save_auto_home(enabled)
        except OSError as exc:
            self.auto_home.set(self.auto_home_saved)
            self.notice.set(f"영점 설정 저장 실패 · 다음 연결에는 이전 설정 유지: {exc}")
            return
        self.auto_home_saved = enabled
        self.notice.set(
            "구동 허가 시 두 축을 205틱으로 보냅니다." if enabled else "영점 자동 복귀를 껐습니다."
        )

    def start_auto_home(self):
        self.auto_start_pending = False
        self.pending_init = None
        self.control.stop()
        if not self.profile_confirmed():
            return
        if self.link.sketch != "SERVO01_HOME":
            self.notice.set("영점 기능을 사용하려면 최신 servo01_manual_safe 스케치가 필요합니다.")
            return
        if not self.link.home_in_range():
            self.notice.set("205틱이 확인된 범위를 벗어나 영점 복귀를 시작할 수 없습니다.")
            return
        self.home_flow = "prepare"
        self.notice.set("두 축 영점 복귀 준비 중 · 각 205틱")

    def advance_auto_home(self):
        if getattr(self, "auto_start_pending", False) and self.link is not None:
            if self.link.ready:
                self.start_auto_home()
            elif self.link.device is None:
                self.auto_start_pending = False
        if getattr(self, "home_flow", None) is None:
            return
        if self.link is None or not self.link.ready:
            self.home_flow = None
            self.auto_start_pending = False
            return
        if self.control.lock_requested:
            return
        try:
            if self.home_flow == "arming" and self.link.armed:
                self.control.begin_home()
                self.home_flow = "moving"
                self.notice.set("두 축을 205틱으로 복귀 중")
            elif self.home_flow == "moving" and not self.control.homing:
                self.home_flow = None
                if self.control.goal is not None or self.control.keys:
                    return
                if self.link.armed and self.link.channel_ticks == [
                    PAN_CENTER_TICKS,
                    TILT_CENTER_TICKS,
                ]:
                    self.notice.set("두 축 205틱 명령 완료 · 실제 위치는 측정되지 않습니다.")
                else:
                    self.notice.set("영점 복귀가 중단됐습니다.")
            elif self.link.pending:
                return
            elif self.home_flow == "prepare":
                if self.link.armed:
                    self.control.stop()
                    return
                for channel in (0, 1):
                    if not self.link.initialized[channel]:
                        if self.link.channel != channel:
                            self.link.select(channel)
                        elif channel == 0:
                            self.link.initialize(90)
                        else:
                            self.link.initialize_tilt(TILT_CENTER_TICKS)
                        return
                if self.control.arm():
                    self.home_flow = "arming"
            elif self.home_flow == "arming":
                self.home_flow = None
                self.notice.set("영점 구동 허가가 취소됐습니다.")
        except ValueError as exc:
            self.stop()
            self.notice.set(str(exc))

    def profile_confirmed(self):
        if self.link is not None and self.link.bounds is not None and self.range_confirmed.get():
            return True
        self.notice.set("연결 후 표시된 두 축 운용 범위를 확인하세요.")
        return False

    def range_confirmation_changed(self):
        if self.range_confirmed.get() and (self.link is None or not self.link.ready):
            self.range_confirmed.set(False)
            self.notice.set("장치가 범위를 보고한 뒤 확인하세요.")
        if not self.range_confirmed.get():
            self.stop()

    def begin_initialize(self, channel):
        if getattr(self, "home_flow", None) is not None or getattr(
            self, "auto_start_pending", False
        ):
            self.notice.set("영점 복귀가 끝나거나 잠긴 뒤 초기 출력을 설정하세요.")
            return
        if (
            self.link is None
            or not self.link.ready
            or self.link.armed
            or self.link.pending
            or self.pending_init is not None
            or self.link.initialized[channel]
        ):
            self.notice.set("연결 후 잠금 상태에서 아직 설정하지 않은 모터를 선택하세요.")
            return
        if not self.profile_confirmed():
            return
        link = self.link
        if channel == 0:
            value = self.ask_initial_value(
                "0번 초기 출력",
                "0~180 명령값을 선택하세요. 첫 출력 때 움직일 수 있습니다.",
                0,
                180,
            )
        else:
            low, high = link.bounds[1]
            value = self.ask_initial_value(
                "1번 초기 출력",
                f"{low}~{high}틱을 선택하세요. 현재 위치와 다르면 첫 출력 때 움직일 수 있습니다.",
                low,
                high,
            )
        if value is None:
            return
        self.pending_init = (link, channel, value)
        if self.embedded:
            self.pad.focus_set()
        if self.pending_init is None or self.link is not link or self.control.lock_requested:
            return
        if self.link.channel != channel:
            self.link.select(channel)
        self.notice.set("초기 출력 준비 중")

    def initialize(self):
        self.begin_initialize(0)

    def initialize_tilt(self):
        self.begin_initialize(1)

    def arm(self):
        if getattr(self, "home_flow", None) is not None or getattr(
            self, "auto_start_pending", False
        ):
            self.notice.set("영점 복귀가 끝날 때까지 기다리거나 잠그세요.")
            return
        if not self.profile_confirmed():
            return
        if self.link is not None and self.link.ready and self.auto_home.get():
            self.block_preheld_keys()
            self.auto_start_pending = True
        else:
            super().arm()

    def interrupt_auto_home(self):
        if getattr(self, "home_flow", None) is None and not getattr(
            self, "auto_start_pending", False
        ):
            return False
        if self.home_flow == "moving" and self.control is not None:
            self.control.cancel_home()
            self.home_flow = None
            self.auto_start_pending = False
        else:
            self.stop()
        self.notice.set("영점 복귀를 중단했습니다.")
        return True

    def move_to_number(self, event=None):
        interrupted = self.interrupt_auto_home()
        if interrupted and (
            self.control is None or not self.link.armed or self.control.lock_requested
        ):
            self.notice.set("영점 복귀 중단 · 구동 허가 후 숫자 목표를 입력하세요.")
            return
        super().move_to_number(event)

    def press(self, event):
        key = event.keysym.lower()
        if key in {"a", "d", "left", "right", "w", "s", "up", "down"} and not event.state & 0x0C:
            if self.control is not None:
                self.cancel_key_release(key)
                self.interrupt_auto_home()
                channel = 0 if key in {"a", "d", "left", "right"} else 1
                if self.control.link.ready and not self.control.link.initialized[channel]:
                    button = "초기 출력" if channel == 0 else "1번 초기 출력"
                    self.notice.set(f"{channel}번 미설정 · 잠금 후 '{button}'을 설정하세요.")
                self.control.press(key)
            return "break"

    def format_status(self, state, ticks):
        values = [value if value is not None else "미설정" for value in self.link.channel_ticks]
        pan, tilt = self.link.bounds
        return (
            f"{state} · 마지막 PWM 명령: 0번 {values[0]}틱 · 1번 {values[1]}틱\n"
            f"설치 범위: 0번 {pan[0]}~{pan[1]}틱 · 1번 {tilt[0]}~{tilt[1]}틱"
        )

    def poll(self):
        super().poll()
        self.advance_auto_home()
        if getattr(self, "home_flow", None) is not None:
            return
        if self.pending_init is None:
            return
        if self.link is None or not self.link.ready:
            self.pending_init = None
            return
        if self.link.pending:
            return
        link, channel, value = self.pending_init
        self.pending_init = None
        if (
            self.link is not link
            or self.link.channel != channel
            or self.link.armed
            or self.control.lock_requested
            or not self.profile_confirmed()
        ):
            self.notice.set("초기 출력 설정이 취소됐습니다.")
            return
        try:
            if channel == 0:
                self.link.initialize(value)
            else:
                self.link.initialize_tilt(value)
            self.notice.set(f"{channel}번 초기 PWM 명령을 보냈습니다.")
        except ValueError as exc:
            self.notice.set(str(exc))


def main():
    from tools.camera_gui import main as camera_main

    camera_main(manual_channels=2)


if __name__ == "__main__":
    main()
