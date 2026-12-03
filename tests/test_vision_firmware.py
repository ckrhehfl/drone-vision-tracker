"""Actual vision sketch executed against a byte-level PCA9685 ACK-latch model."""

import os
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def vision_firmware(tmp_path_factory):
    compiler = shutil.which("c++") or shutil.which("g++") or shutil.which("clang++")
    if compiler is None and Path("C:/msys64/mingw64/bin/g++.exe").is_file():
        compiler = "C:/msys64/mingw64/bin/g++.exe"
    assert compiler, "Native C++ compiler required"
    env = {**os.environ, "PATH": str(Path(compiler).parent) + os.pathsep + os.environ["PATH"]}
    folder, binaries = tmp_path_factory.mktemp("vision-native"), {}
    for enabled in (0, 1):
        binary = folder / (f"vision-{enabled}" + (".exe" if os.name == "nt" else ""))
        subprocess.run(
            [
                compiler,
                "-std=c++11",
                "-Wall",
                "-Wextra",
                "-Werror",
                f"-DVISION_HARDWARE_ENABLED={enabled}",
                "-I",
                str(ROOT / "tests/fixtures/vision_follow"),
                "-I",
                str(ROOT / "firmware/vision_follow"),
                str(ROOT / "tests/fixtures/vision_follow/harness.cpp"),
                "-o",
                str(binary),
            ],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )
        binaries[enabled] = binary
    return binaries, env


@pytest.mark.parametrize(
    "scenario",
    [
        "retained",
        "endpoints",
        "full-off",
        "bad-mode",
        "bad-clock",
        "bad-tick",
        "diag-mode",
        "diag-off",
        "diag-range",
        "diag-clock",
        "diag-restart",
        "diag-i2c",
        "diag-normal",
        "diag-normal-alt",
        "diag-armed",
        "hold",
        "watchdog",
        "ping",
        "replay",
        "rearm",
        "rearm-delayed",
        "rearm-split",
        "expired-at-loop-entry",
        "expired-queued",
        "expired-queued-prefix",
        "expired-past-disarm",
        "v2-expired-queued",
        "session",
        "stale",
        "malformed",
        "overflow",
        "bounds-low",
        "bounds-high",
        "cross",
        "reverse-cross",
        "slow-read",
        "slow-command",
        "hello",
        "fail0",
        "fail1",
        "fail2",
        "fail3",
        "fail4",
        "rate-invalid",
        "rate-slow-check",
        "rate-slow-write",
        "rate-watchdog",
        "rate-legacy",
        *(f"rate-fail{i}" for i in range(5)),
    ],
)
def test_real_vision_firmware_guards(vision_firmware, scenario):
    binaries, env = vision_firmware
    subprocess.run([str(binaries[1]), scenario], check=True, env=env)


def test_default_vision_build_cannot_arm(vision_firmware):
    binaries, env = vision_firmware
    subprocess.run([str(binaries[0]), "disabled"], check=True, env=env)
    subprocess.run([str(binaries[0]), "diag-normal"], check=True, env=env)


@pytest.fixture
def firmware_port(vision_firmware):
    binaries, env = vision_firmware
    process = subprocess.Popen(
        [str(binaries[1]), "protocol"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=env,
    )

    class Device:
        def __init__(self):
            self.buffer = bytearray(self.exchange("@POLL"))
            self.commands = []

        def exchange(self, line):
            process.stdin.write(line + "\n")
            process.stdin.flush()
            result = process.stdout.readline()
            assert result
            return bytes.fromhex(result.strip())

        def reset_input_buffer(self):
            self.buffer.clear()

        def write(self, data):
            self.commands.append(data.split(b",", 1)[0])
            self.buffer.extend(self.exchange(data.decode().strip()))
            return len(data)

        def read(self, count):
            data = bytes(self.buffer[:count])
            del self.buffer[:count]
            return data

        def state(self):
            process.stdin.write("@STATE\n")
            process.stdin.flush()
            return tuple(map(int, process.stdout.readline().strip().split(",")))

        def close(self):
            process.stdin.close()
            assert process.wait(timeout=3) == 0, process.stderr.read()

    device = Device()
    try:
        yield device
    finally:
        if not process.stdin.closed:
            device.close()


@pytest.mark.parametrize(
    ("pan_rate", "tilt_rate", "expected"),
    [(100, 12.5, (228, 203)), (12.5, 100, (210, 185)), (100, 100, (228, 185)), (5, 20, (209, 201))],
)
def test_app_sets_independent_rates_on_actual_sketch(firmware_port, pan_rate, tilt_rate, expected):
    from tools.vision_motors import MotorProfile, TicksLink

    link = TicksLink(firmware_port, MotorProfile(pan_rate=pan_rate, tilt_rate=tilt_rate))
    link.connect()
    assert not link.armed and link.ticks == (208, 205)
    link.request("ARM")
    link.request("SET_TICKS", 330, 80)
    firmware_port.exchange("@TICK,19")
    assert firmware_port.state()[:2] == (208, 205)
    firmware_port.exchange("@TICK,1")
    firmware_port.exchange("@TICK,180")
    assert link.request("HOLD") == expected
    firmware_port.exchange("@TICK,100")
    assert firmware_port.state()[:2] == expected
    link.request("SET_TICKS", expected[0] - 1, expected[1] + 1)
    firmware_port.exchange("@TICK,200")
    assert link.request("DISARM") == (expected[0] - 1, expected[1] + 1)
    assert firmware_port.state()[2:] == (0, 4)


@pytest.mark.parametrize("center_after_ack", [False, True])
def test_controller_to_real_vision_sketch_tracks_both_axes_and_holds(
    firmware_port, center_after_ack
):
    from tools.vision_motors import MotorProfile, MotorWorker, TicksLink

    class Clock:
        now = 0.0

        def __call__(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    device, profile, clock = firmware_port, MotorProfile(), Clock()
    link = TicksLink(device, profile, clock=clock, sleep=clock.sleep)
    try:
        link.connect()
        assert link.ticks == (208, 205) and not link.armed
        controller = profile.controller(link.ticks)
        controller._clock = clock
        link.request("ARM")
        if center_after_ack:
            worker = MotorWorker("fake", profile)
            worker.controller = controller
            worker.ticks = link.ticks
            worker.session = SimpleNamespace(
                stop=threading.Event(), serial_write_lock=threading.Lock()
            )
            for _ in range(3):
                clock.sleep(0.045)
                controller.update(clock(), (100, 100), (70, 40, 90, 60))
            assert profile.command_ticks(controller.snapshot()) == (207, 205)
            worker._follow_both_cycle(link)
            assert device.commands[-1] == b"SET_TICKS" and worker.ticks == (208, 205)
            device.exchange("@TICK,100")
            clock.sleep(0.04)
            controller.update(clock(), (100, 100), (30, 40, 50, 60))
            clock.sleep(0.01)
            controller.update(clock(), (100, 100), (40, 40, 60, 60))
            assert profile.command_ticks(controller.snapshot()) == (208, 205)
            worker._follow_both_cycle(link)
            assert device.commands[-1] == b"HOLD" and worker.ticks == (207, 205)
            assert profile.command_ticks(controller.snapshot()) == (207, 205)
            device.exchange("@TICK,100")
            assert link.request("HOLD") == (207, 205)
            return

        for _ in range(12):
            clock.sleep(0.05)
            command = controller.update(clock(), (100, 100), (70, 20, 80, 30))
            if command.state == "TRACK":
                link.request("SET_TICKS", *profile.command_ticks(command))
            else:
                link.request("HOLD")
            device.exchange("@TICK,50")
        link.request("HOLD")
        pan, tilt = link.ticks
        assert pan < 208 and tilt > 205  # Rightward and upward camera motion on installed signs.
        device.exchange("@TICK,100")
        assert link.request("HOLD") == (pan, tilt)
        clock.sleep(0.2)
        assert controller.snapshot().state == "HOLD"
        link.request("DISARM")
        assert device.state() == (pan, tilt, 0, 4)
    finally:
        link.close()


@pytest.mark.parametrize("fixed_pan", [False, True])
@pytest.mark.parametrize("outside", [199, 221])
def test_host_and_sketch_enforce_the_same_bounds(firmware_port, fixed_pan, outside):
    from tools.vision_motors import MotorProfile, TicksLink

    link = TicksLink(
        firmware_port, MotorProfile(tilt_min=200, tilt_max=220, tilt_only=fixed_pan, tilt_rate=2)
    )
    link.connect()
    link.request("ARM")
    for limit in (200, 220):
        link.request("SET_TICKS", 208, limit)
        firmware_port.exchange("@TICK,50")
        link.request("HOLD")
    before = firmware_port.state()[:2]
    command = f"SET_TICKS,{link.token},{link.sequence + 1},208,{outside}"
    assert b"OUT_OF_RANGE" in firmware_port.exchange(command)
    firmware_port.exchange("@TICK,100")
    assert firmware_port.state() == (*before, 0, 4)
    if fixed_pan:
        link.sequence += 1
        link.request("DISARM")
        link.request("ARM")
        assert b"OUT_OF_RANGE" in firmware_port.exchange(
            f"SET_TICKS,{link.token},{link.sequence + 1},209,205"
        )
        assert firmware_port.state() == (*before, 0, 4)


@pytest.mark.parametrize(
    "bounds",
    ["", ",80,330,206,220", ",209,209,200,220", ",80,330,220,200", ",80,4294967296,200,220"],
)
def test_sketch_rejects_missing_invalid_or_incompatible_arm_bounds(firmware_port, bounds):
    firmware_port.exchange("HELLO,1,ABCDEF12")
    assert b"ERR,ABCDEF12,1," in firmware_port.exchange("ARM,ABCDEF12,1" + bounds)
    assert firmware_port.state() == (208, 205, 0, 4)
