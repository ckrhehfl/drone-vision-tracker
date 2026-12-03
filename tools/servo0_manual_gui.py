"""Manual channel-zero controls for the servo0_manual_safe Arduino sketch."""

import secrets
import sys
import time

LEFT_TICKS = 330
RIGHT_TICKS = 80
JOG_TICKS = 10
JOG_INTERVAL = 0.25
HOLD_INTERVAL = 0.12
ACK_TIMEOUT = 0.3


def held_direction_keys(keys):
    """Keys already down when the pad receives focus must first be released."""
    try:
        if sys.platform == "win32":
            from tools.vision_motor_panel import _held_windows_jog_keys

            codes = {
                "a": 65,
                "d": 68,
                "w": 87,
                "s": 83,
                "left": 37,
                "up": 38,
                "right": 39,
                "down": 40,
            }
            return _held_windows_jog_keys([(key, codes[key]) for key in keys])
        if sys.platform == "darwin":
            from ctypes import CDLL, c_bool, c_int32, c_uint16

            cg = CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cg.CGPreflightListenEventAccess.restype = c_bool
            if cg.CGPreflightListenEventAccess():
                state = cg.CGEventSourceKeyState
                state.argtypes, state.restype = (c_int32, c_uint16), c_bool
                codes = {
                    "a": 0,
                    "s": 1,
                    "d": 2,
                    "w": 13,
                    "left": 123,
                    "right": 124,
                    "down": 125,
                    "up": 126,
                }
                return tuple(key for key in keys if state(0, codes[key]))
    except (OSError, AttributeError):
        pass
    return keys


def angle_to_ticks(angle):
    if not isinstance(angle, int) or not 0 <= angle <= 180:
        raise ValueError("숫자는 0~180 정수로 입력하세요.")
    return LEFT_TICKS - (angle * (LEFT_TICKS - RIGHT_TICKS) + 90) // 180


def parse_reported_ticks(field):
    if field == "-1":
        return -1
    if not field.isascii() or not field.isdecimal() or len(field) > 3 or field.startswith("0"):
        raise ValueError("PWM 틱 응답 형식이 올바르지 않습니다.")
    return int(field)


def windows_dialog_focused(window):
    from ctypes import windll
    from ctypes.wintypes import HWND, UINT

    api = windll.user32
    api.GetFocus.restype = api.GetForegroundWindow.restype = HWND
    api.GetAncestor.argtypes, api.GetAncestor.restype = (HWND, UINT), HWND
    root = api.GetAncestor(window.winfo_id(), 2)  # GA_ROOT includes Tk's native wrapper.
    return bool(
        root and api.GetForegroundWindow() == root and api.GetAncestor(api.GetFocus(), 2) == root
    )


def ask_initial_integer(title, prompt, *, parent, minvalue, maxvalue, cancel_request):
    from tkinter import simpledialog, ttk

    class InitialValueDialog(simpledialog.Dialog):
        seen_windows_focus = False
        focus_timer = None

        def body(self, master):
            # Tk may already report focus back inside the modal by the next idle callback.
            def focus_out(widget, detail):
                if widget == str(self) and detail != "NotifyInferior" and self.result is None:
                    cancel_request()

            self.tk.call("bind", self, "<FocusOut>", self.register(focus_out) + " %W %d")
            self.bind("<Deactivate>", self.deactivated)
            if sys.platform == "win32":
                self.bind("<FocusIn>", self.observe_windows_focus)
                self.focus_timer = self.after(25, self.poll_windows_focus)
            ttk.Label(master, text=prompt, wraplength=360).pack()
            self.entry = ttk.Entry(master)
            self.entry.pack(fill="x")
            self.feedback = ttk.Label(master)
            self.feedback.pack()
            return self.entry

        def observe_windows_focus(self, _event=None):
            if windows_dialog_focused(self):
                self.seen_windows_focus = True
            elif self.seen_windows_focus and self.result is None:
                self.seen_windows_focus = False
                cancel_request()

        def poll_windows_focus(self):
            self.observe_windows_focus()
            self.focus_timer = self.after(25, self.poll_windows_focus)

        def destroy(self):
            if self.focus_timer is not None:
                self.after_cancel(self.focus_timer)
            super().destroy()

        def deactivated(self, _event):
            if self.result is None:
                cancel_request()

        def validate(self):
            try:
                value = int(self.entry.get())
                if minvalue <= value <= maxvalue:
                    self.result = value
                    return True
            except ValueError:
                pass
            self.feedback.configure(text=f"{minvalue}~{maxvalue} 사이의 정수를 입력하세요.")
            return False

    return InitialValueDialog(parent, title).result


class Servo0Link:
    """One session and one pending serial command, with no queued movement."""

    sketch = "SERVO0_SAFE"

    channel_count = 1

    def valid_current_ticks(self, ticks):
        return self.in_range(0, ticks)

    def in_range(self, channel, ticks):
        return (
            self.bounds is not None and self.bounds[channel][0] <= ticks <= self.bounds[channel][1]
        )

    def __init__(self, device, clock=time.monotonic):
        self.device = device
        self.bounds = None
        self.clock = clock
        self.started = clock()
        self.deadline = self.started + 5
        self.pending = "startup"
        self.expected_state = ""
        self.expected_ticks = None
        self.pending_sequence = 0
        self.sequence = 0
        self.session = secrets.token_hex(4).upper()
        self.last_sent = self.started
        self.ticks = None
        self.ready = False
        self.armed = False
        self.error = ""
        self.buffer = bytearray()

    def close(self):
        self.ready = False
        self.armed = False
        if self.device is not None:
            try:
                self.device.close()
            finally:
                self.device = None

    def fail(self, message, *, stop=True):
        self.error = message
        if stop and self.ready and self.device is not None:
            # The board may have accepted the command even when its ACK was damaged.
            try:
                self.device.write(f"STOP,{self.session}\n".encode("ascii"))
            except (OSError, ValueError):
                pass
        try:
            self.close()
        except OSError:
            pass  # Keep the original fault; close() already discarded the device.

    def send(self, command, state, expected_ticks, value=None):
        if self.device is None or not self.ready or self.pending:
            raise ValueError("장치 준비 또는 이전 명령 응답을 기다리세요.")
        if self.sequence >= 0xFFFFFFFF:
            self.fail("명령 순서가 끝났습니다. 다시 연결하세요.")
            return False
        self.sequence += 1
        message = f"{command},{self.session},{self.sequence}"
        if value is not None:
            message += f",{value}"
        if not self.write(message):
            return False
        self.pending = command
        self.pending_sequence = self.sequence
        self.expected_state = state
        self.expected_ticks = expected_ticks
        self.deadline = self.clock() + ACK_TIMEOUT
        return True

    def write(self, message):
        data = (message + "\n").encode("ascii")
        try:
            if self.device.write(data) != len(data):
                raise OSError("시리얼 전송이 완료되지 않았습니다.")
        except (OSError, ValueError) as exc:
            self.fail(str(exc), stop=not message.startswith("STOP,"))
            return False
        self.last_sent = self.clock()
        return True

    def jog(self, direction):
        if not self.armed or direction not in (-1, 1) or self.ticks is None:
            raise ValueError("이동 방향 또는 현재 출력 명령이 올바르지 않습니다.")
        return self.send("STEP", "STEP", "current", "+" if direction == 1 else "-")

    def initialize(self, angle):
        if self.ticks is not None or self.armed:
            raise ValueError("초기 출력은 이전 PWM 명령이 없을 때만 설정합니다.")
        ticks = angle_to_ticks(angle)
        if not self.in_range(0, ticks):
            raise ValueError("0번 초기 출력이 확인된 범위를 벗어났습니다.")
        return self.send("INIT", "INITIALIZED", ticks, angle)

    def arm(self):
        if self.ticks is None:
            raise ValueError("먼저 초기 출력을 직접 설정하세요.")
        return self.send("ARM", "ARMED", self.ticks)

    def disarm(self):
        return self.send("DISARM", "DISARMED", "current")

    def hold(self):
        return self.send("HOLD", "HOLD", "current")

    def interrupt_motion(self):
        if self.ready and self.armed and self.device is not None:
            return self.write(f"STOP,{self.session}")
        return False

    def move_to(self, angle):
        if not self.armed:
            raise ValueError("먼저 구동 허가를 누르세요.")
        if not self.in_range(0, angle_to_ticks(angle)):
            raise ValueError("0번 목표가 확인된 범위를 벗어났습니다.")
        return self.send("SET", "TARGET", "current", angle)

    def handle_line(self, line):
        if "I2C error" in line:
            self.fail(line)
            return
        if line == f"BOOT,{self.sketch}":
            if self.pending != "startup":
                self.fail("Uno가 재시작되었습니다. 다시 연결하고 구동을 허가하세요.")
            return
        fields = line.split(",")
        if fields[0] == "LIMITS":
            values = fields[2:]
            if (
                self.pending != "HELLO"
                or self.bounds is not None
                or fields[1:2] != [self.session]
                or len(values) != 2 * self.channel_count
                or not all(v.isascii() and v.isdecimal() and len(v) <= 3 for v in values)
            ):
                self.fail("수동 모터의 범위 응답이 올바르지 않습니다.")
                return
            bounds = tuple(zip(map(int, values[::2]), map(int, values[1::2]), strict=False))
            if not all(RIGHT_TICKS <= lo < hi <= LEFT_TICKS for lo, hi in bounds):
                self.fail("설치별 운용 범위를 확인할 수 없습니다.")
                return
            self.bounds = bounds
            return
        if fields[0] == "READY":
            if self.bounds is None:
                self.fail("설치별 운용 범위를 보고하는 수동 펌웨어가 필요합니다.")
                return
            if (
                self.pending != "HELLO"
                or len(fields) != 5
                or fields[:4] != ["READY", self.sketch, self.session, "OK"]
            ):
                self.fail("안전 스케치의 준비 응답이 올바르지 않습니다.")
                return
            try:
                ticks = parse_reported_ticks(fields[4])
            except ValueError:
                self.fail("초기 PWM 응답이 올바르지 않습니다.")
                return
            if ticks != -1 and not self.valid_current_ticks(ticks):
                self.fail("초기 PWM이 80~330틱 범위를 벗어났습니다.")
                return
            self.ticks = None if ticks == -1 else ticks
            self.pending = None
            self.ready = True
        elif fields[0] in {"ACK", "ERR"}:
            if (
                len(fields) != 5
                or fields[0] != "ACK"
                or fields[1] != self.session
                or fields[2] != str(self.pending_sequence)
                or fields[3] != self.expected_state
                or not self.pending
            ):
                self.fail("스케치의 명령 응답이 올바르지 않습니다.")
                return
            try:
                ticks = parse_reported_ticks(fields[4])
            except ValueError:
                self.fail("PWM 응답이 올바르지 않습니다.")
                return
            expected = self.expected_ticks if self.expected_ticks is not None else -1
            if self.expected_ticks == "current":
                valid = self.valid_current_ticks(ticks)
            else:
                valid = ticks == expected
            if not valid:
                self.fail("스케치의 출력 응답이 요청한 값과 다릅니다.")
                return
            self.ticks = None if ticks == -1 else ticks
            self.armed = self.pending in {"ARM", "HOLD", "STEP", "SET"}
            self.pending = None
        elif self.ready and self.pending:
            self.fail("스케치의 명령 응답을 해석할 수 없습니다.")

    def poll(self):
        if self.device is None:
            return
        try:
            now = self.clock()
            if self.pending and now >= self.deadline:
                self.fail("스케치 응답 시간 초과. 다시 연결하세요.")
                return
            data = self.device.read(512)
            self.buffer.extend(data)
            while b"\n" in self.buffer:
                line, _, remainder = self.buffer.partition(b"\n")
                self.buffer = bytearray(remainder)
                self.handle_line(line.removesuffix(b"\r").decode("ascii", errors="replace"))
                if self.device is None:
                    return
            if len(self.buffer) > 512:
                self.fail("시리얼 응답이 너무 깁니다.")
                return
            now = self.clock()
            if self.pending == "startup" and now - self.started >= 2:
                if self.write(f"HELLO,{self.session}"):
                    self.pending = "HELLO"
                    self.deadline = self.clock() + 2
        except (OSError, ValueError) as exc:
            self.fail(str(exc))


class ManualControl:
    def __init__(self, link, clock=time.monotonic):
        self.link = link
        self.clock = clock
        self.keys = set()
        self.blocked_keys = set()
        self.lock_requested = False
        self.needs_hold = False
        self.goal = None
        self.goal_unsent = False
        self.next_step = 0.0

    def arm(self):
        if not self.link.ready or self.link.pending or self.link.armed:
            return False
        self.keys.clear()
        self.lock_requested = False
        return self.link.arm()

    def stop(self):
        self.blocked_keys.update(self.keys)
        self.keys.clear()
        self.goal = None
        self.lock_requested = True
        self.link.interrupt_motion()

    def can_press(self, key):
        if not self.link.armed or self.lock_requested:
            self.blocked_keys.add(key)
        return key not in self.blocked_keys

    def press(self, key):
        if self.can_press(key):
            if self.goal is not None:
                self.goal = None
                self.needs_hold = True
                self.link.interrupt_motion()
            self.keys.add(key)
            left = bool(self.keys & {"a", "left"})
            right = bool(self.keys & {"d", "right"})
            if left and right:
                self.needs_hold = True
                self.link.interrupt_motion()

    def release(self, key):
        self.blocked_keys.discard(key)
        if key in self.keys:
            self.keys.remove(key)
            self.needs_hold = True
            self.link.interrupt_motion()

    def release_all(self):
        self.blocked_keys.update(self.keys)
        if self.keys:
            self.keys.clear()
            self.needs_hold = True
            self.link.interrupt_motion()

    def move_to(self, angle):
        if not self.link.in_range(0, angle_to_ticks(angle)):
            raise ValueError("0번 목표가 확인된 범위를 벗어났습니다.")
        if not self.link.armed or self.lock_requested:
            raise ValueError("먼저 구동 허가를 누르세요.")
        if self.keys or self.goal is not None:
            self.link.interrupt_motion()
        self.keys.clear()
        self.needs_hold = False
        self.goal = angle
        self.goal_unsent = True

    def poll(self):
        self.link.poll()
        if not self.link.ready:
            self.keys.clear()
            self.goal = None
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
        left = bool(self.keys & {"a", "left"})
        right = bool(self.keys & {"d", "right"})
        direction = int(left) - int(right)
        if self.link.armed and not self.link.pending:
            now = self.clock()
            if self.needs_hold:
                self.link.hold()
                self.needs_hold = False
            elif direction and now >= self.next_step:
                self.link.jog(direction)
                self.next_step = now + JOG_INTERVAL
            elif self.goal is not None:
                if self.link.ticks == angle_to_ticks(self.goal) and not self.goal_unsent:
                    self.goal = None
                    self.link.hold()
                elif self.goal_unsent or now - self.link.last_sent >= HOLD_INTERVAL:
                    self.link.move_to(self.goal)
                    self.goal_unsent = False
            elif now - self.link.last_sent >= HOLD_INTERVAL:
                self.link.hold()


class Servo0Window:
    direction_keys = ("a", "d", "left", "right")
    firmware_confirmation = ""
    link_class = Servo0Link
    control_class = ManualControl
    title = "0번 모터 수동 조작"
    heading = "0번 모터 · A/← 왼쪽, D/→ 오른쪽"
    sketch_name = "servo0_manual_safe"
    pad_text = "◀ A / ←       D / → ▶\n이 영역을 선택한 뒤 키를 누르세요"
    footer = (
        "80~330틱 임시 범위 · 숫자는 명령 눈금이며 입력한 목표로 단계 이동합니다.\n"
        "통신 지연 시 키 해제·잠금 뒤에도 PWM이 잠시 바뀔 수 있으며,\n"
        "모터는 마지막 PWM 목표까지 움직일 수 있습니다."
    )

    def __init__(self, parent, *, embedded=False):
        import tkinter as tk
        from tkinter import ttk

        self.embedded = embedded
        self.closed = False
        self.window = parent.winfo_toplevel() if embedded else tk.Toplevel(parent)
        if not embedded:
            self.window.title(self.title)
            self.window.geometry("580x500")
        self.link = None
        self.control = None
        self.init_request = None
        self.release_jobs = {}
        try:
            from serial.tools.list_ports import comports

            ports = [port.device for port in comports() if "usbmodem" in port.device]
        except (ImportError, OSError):
            ports = []
        self.port = tk.StringVar(value=ports[0] if len(ports) == 1 else "")
        self.number = tk.StringVar()
        self.safe_firmware = tk.BooleanVar(value=False)
        self.power_reset = tk.BooleanVar(value=False)
        self.reported_fault = False
        self.status = tk.StringVar(value="포트를 확인하고 연결을 누르세요.")
        self.notice = tk.StringVar()
        body = ttk.Frame(parent if embedded else self.window, padding=8 if embedded else 16)
        self.body = body
        body.pack(fill="both", expand=True)
        wraplength = 270 if embedded else 510
        ttk.Label(body, text=self.heading, wraplength=wraplength).pack(anchor="w")
        ttk.Checkbutton(
            body,
            text=self.firmware_confirmation
            or (
                f"{self.sketch_name} 업로드 확인"
                if embedded
                else f"안전 스케치 {self.sketch_name}를 Uno에 업로드했습니다."
            ),
            variable=self.safe_firmware,
        ).pack(anchor="w")
        ttk.Checkbutton(
            body,
            text=(
                "서보 전원 분리 후 로직 재시작 확인"
                if embedded
                else "서보 전원을 끄고 Uno와 PCA9685 로직 전원을 다시 켰습니다."
            ),
            variable=self.power_reset,
        ).pack(anchor="w")
        row = ttk.Frame(body)
        row.pack(fill="x", pady=6)
        ttk.Entry(row, textvariable=self.port, width=12 if embedded else 20).pack(
            side="left", fill="x", expand=True
        )
        ttk.Button(row, text="연결", command=self.connect).pack(side="left")
        if embedded:
            row = ttk.Frame(body)
            row.pack(fill="x", pady=2)
        self.controls_row = row
        ttk.Button(row, text="초기 출력", command=self.initialize).pack(side="left")
        if embedded:
            row = ttk.Frame(body)
            row.pack(fill="x", pady=2)
        ttk.Button(row, text="구동 허가", command=self.arm).pack(side="left")
        ttk.Button(row, text="추가 명령 잠금", command=self.stop).pack(side="left")
        ttk.Label(
            body,
            text="기존 servo0_manual 스케치는 연결 시 움직일 수 있습니다. "
            "연결 전 안전 스케치를 업로드하세요.",
            wraplength=wraplength,
        ).pack(anchor="w")
        row = ttk.Frame(body)
        row.pack(fill="x", pady=8)
        ttk.Label(row, text="0번 목표 " if embedded else "목표 숫자 0~180 ").pack(side="left")
        number = ttk.Entry(row, textvariable=self.number, width=5 if embedded else 8)
        number.pack(side="left")
        number.bind("<Return>", self.move_to_number)
        ttk.Button(row, text="이동", command=self.move_to_number).pack(side="left")
        ttk.Label(body, textvariable=self.notice, wraplength=wraplength).pack(anchor="w")
        self.pad = tk.Canvas(
            body,
            width=260 if embedded else 480,
            height=90 if embedded else 110,
            background="#182c43",
            takefocus=1,
        )
        self.pad.pack(fill="x", pady=6)
        pad_label = self.pad.create_text(0, 0, text=self.pad_text, fill="white")
        self.pad.bind(
            "<Configure>",
            lambda event: self.pad.coords(pad_label, event.width / 2, event.height / 2),
        )
        self.pad.bind("<ButtonPress-1>", lambda _event: self.pad.focus_set())
        self.pad.bind("<KeyPress>", self.press)
        self.pad.bind("<KeyRelease>", self.release)
        self.pad.bind("<FocusIn>", self.block_preheld_keys)
        self.pad.bind("<FocusOut>", self.release_all)
        if not embedded:
            self.window.bind("<FocusOut>", self.schedule_focus_check)
            self.window.bind("<Escape>", lambda _event: self.stop())
        if embedded:
            ttk.Label(
                body, text="파란 영역을 클릭한 뒤 영문 키로 조작", wraplength=wraplength
            ).pack(anchor="w")
        ttk.Label(body, textvariable=self.status, wraplength=wraplength).pack(anchor="w")
        ttk.Label(
            body,
            text=self.footer,
            wraplength=wraplength,
        ).pack(anchor="w")
        if not embedded:
            self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.poll_id = self.window.after(25, self.poll)

    def connect(self):
        if self.link is not None and self.link.device is not None:
            return
        if not self.safe_firmware.get():
            self.status.set("안전 스케치 업로드를 확인한 뒤 연결하세요.")
            return
        if not self.power_reset.get():
            self.status.set("서보 전원을 끄고 Uno와 PCA9685 로직 전원을 다시 켜세요.")
            return
        try:
            from serial import Serial

            device = Serial(self.port.get().strip(), 115200, timeout=0, write_timeout=0.2)
        except ImportError:
            self.status.set(
                "pyserial이 없습니다. .venv/bin/python -m pip install pyserial 을 실행하세요."
            )
            return
        except (OSError, ValueError) as exc:
            self.status.set(f"연결 실패: {exc}")
            return
        self.link = self.link_class(device)
        self.control = self.control_class(self.link)
        self.reported_fault = False
        self.safe_firmware.set(False)
        self.status.set("스케치 재시작 및 상태 확인 중")

    def ask_initial_value(self, title, prompt, minimum, maximum):
        link = self.link
        if getattr(self, "init_request", None) is not None:
            return None
        request = self.init_request = object()
        try:
            value = ask_initial_integer(
                title,
                prompt,
                minvalue=minimum,
                maxvalue=maximum,
                parent=self.window,
                cancel_request=self.stop,
            )
            if (
                self.init_request is request
                and self.link is link
                and link.ready
                and not link.armed
                and not link.pending
                and not self.control.lock_requested
            ):
                return value
            return None
        finally:
            if self.init_request is request:
                self.init_request = None

    def initialize(self):
        if self.link is None or not self.link.ready or self.link.ticks is not None:
            self.notice.set("이전 PWM이 없는 연결 상태에서 초기 출력을 설정하세요.")
            return
        angle = self.ask_initial_value(
            "초기 출력",
            "0~180 명령값을 직접 선택하세요. 현재 위치와 다르면 즉시 움직일 수 있습니다.",
            0,
            180,
        )
        if angle is not None:
            try:
                self.link.initialize(angle)
                self.notice.set("초기 PWM 명령을 보냈습니다.")
            except ValueError as exc:
                self.notice.set(str(exc))

    def arm(self):
        try:
            self.block_preheld_keys()
            if self.control is not None and self.control.arm():
                self.notice.set("이미 누른 키는 한 번 놓고 다시 누르세요.")
                self.pad.focus_set()
            else:
                self.notice.set("장치 상태와 이전 명령 응답을 확인하세요.")
        except ValueError as exc:
            self.notice.set(str(exc))

    def stop(self):
        self.init_request = None
        if self.control is not None:
            self.control.stop()

    def release_all(self, _event=None):
        if self.control is not None:
            self.control.release_all()

    def schedule_focus_check(self, _event):
        self.window.after_idle(self.check_focus)

    def check_focus(self):
        import tkinter as tk
        from tkinter import simpledialog

        if getattr(self, "closed", False):
            return

        try:
            focus = self.window.focus_get()
            if getattr(self, "init_request", None) is not None and focus is not None:
                top = focus.winfo_toplevel()
                if isinstance(top, simpledialog.Dialog) and top.master is self.window:
                    return
            if focus is not None and focus.winfo_toplevel() == self.window:
                if not self.embedded:
                    return
                while focus is not None and focus is not self.body:
                    focus = focus.master
                if focus is self.body:
                    return
        except (KeyError, tk.TclError):
            pass
        self.stop()

    def press(self, event):
        key = event.keysym.lower()
        if key in {"a", "d", "left", "right"} and not event.state & 0x0C:
            if self.control is not None:
                self.cancel_key_release(key)
                self.control.press(key)
            return "break"

    def release(self, event):
        if self.control is not None:
            key = event.keysym.lower()
            if key in self.control.blocked_keys and key not in self.release_jobs:
                # X11 autorepeat can deliver a release immediately followed by the same press.
                self.release_jobs[key] = self.pad.after_idle(
                    self.finish_key_release, key, self.control
                )
            elif key not in self.control.blocked_keys:
                self.control.release(key)

    def finish_key_release(self, key, control):
        self.release_jobs.pop(key, None)
        if self.control is control:
            control.release(key)

    def cancel_key_release(self, key):
        job = getattr(self, "release_jobs", {}).pop(key, None)
        if job is not None:
            self.pad.after_cancel(job)

    def block_preheld_keys(self, _event=None):
        if self.control is None:
            return
        for key in held_direction_keys(self.direction_keys):
            self.cancel_key_release(key)
            self.control.blocked_keys.add(key)

    def move_to_number(self, _event=None):
        if self.control is None or not self.link.armed or self.control.lock_requested:
            self.notice.set("연결 후 구동 허가를 누르세요.")
            return
        try:
            text = self.number.get().strip()
            if not text.isascii() or not text.isdecimal():
                raise ValueError("숫자는 0~180 정수로 입력하세요.")
            self.control.move_to(int(text))
            self.notice.set("목표 명령을 보냈습니다.")
        except ValueError as exc:
            self.notice.set(str(exc))

    def poll(self):
        if getattr(self, "closed", False):
            return
        if self.control is not None:
            self.control.poll()
            if self.link.error:
                if not self.reported_fault:
                    self.power_reset.set(False)
                    self.reported_fault = True
                self.status.set(f"잠금: {self.link.error}")
            elif self.link.ready:
                state = (
                    "구동 허가" if self.link.armed and not self.control.lock_requested else "잠금"
                )
                ticks = self.link.ticks if self.link.ticks is not None else "미설정"
                self.status.set(self.format_status(state, ticks))
        self.poll_id = self.window.after(25, self.poll)

    def format_status(self, state, ticks):
        low, high = self.link.bounds[0]
        return f"{state} · 마지막 PWM 명령 {ticks}틱 · 설치 범위 {low}~{high}틱"

    def close(self):
        if self.closed:
            return
        self.stop()
        for key in tuple(getattr(self, "release_jobs", {})):
            self.cancel_key_release(key)
        if self.link is not None:
            if self.link.ready and self.link.armed and not self.link.pending:
                self.link.disarm()
            self.link.close()
        self.closed = True
        self.window.after_cancel(self.poll_id)
        if self.embedded:
            self.body.destroy()
        else:
            self.window.destroy()


def main():
    from tools.camera_gui import main as camera_main

    camera_main(manual_channels=1)


if __name__ == "__main__":
    main()
