"""Direct /dev/uinput virtual keyboard + absolute/relative mouse helper (zero sudo)."""
import fcntl
import glob
import os
import select
import struct
import threading
import time

EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03
EV_LED = 0x11

SYN_REPORT = 0

LED_NUML = 0x00
LED_CAPSL = 0x01
LED_SCROLLL = 0x02

REL_X = 0x00
REL_Y = 0x01
REL_HWHEEL = 0x06
REL_WHEEL = 0x08

ABS_X = 0x00
ABS_Y = 0x01

BTN_LEFT = 0x110
BTN_RIGHT = 0x111
BTN_MIDDLE = 0x112
BTN_SIDE = 0x113
BTN_EXTRA = 0x114
BTN_FORWARD = 0x115
BTN_BACK = 0x116

BUS_USB = 0x03

# ioctl numbers for Linux x86_64 / arm64
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
UI_DEV_SETUP = 0x405C5503     # _IOW('U', 3, struct uinput_setup)
UI_ABS_SETUP = 0x401C5504     # _IOW('U', 4, struct uinput_abs_setup)
UI_SET_EVBIT = 0x40045564     # _IOW('U', 100, int)
UI_SET_KEYBIT = 0x40045565    # _IOW('U', 101, int)
UI_SET_RELBIT = 0x40045566    # _IOW('U', 102, int)
UI_SET_ABSBIT = 0x40045567    # _IOW('U', 103, int)
UI_SET_LEDBIT = 0x40045569    # _IOW('U', 105, int)
UI_SET_PROPBIT = 0x4004556E   # _IOW('U', 110, int)

INPUT_PROP_DIRECT = 0x01
ABS_MAX = 65535
INPUT_EVENT_SIZE = struct.calcsize("llHHi")


def _pack_event(ev_type: int, code: int, value: int) -> bytes:
    return struct.pack("llHHi", 0, 0, ev_type, code, int(value))


def _write_events(fd: int, events: list[tuple[int, int, int]]) -> None:
    buf = b"".join(_pack_event(t, c, v) for t, c, v in events)
    buf += _pack_event(EV_SYN, SYN_REPORT, 0)
    os.write(fd, buf)


def _setup_device(fd: int, name: str, product: int) -> None:
    name_bytes = name.encode("utf-8")[:79].ljust(80, b"\x00")
    payload = struct.pack("HHHH80sI", BUS_USB, 0x1630, product, 1, name_bytes, 0)
    fcntl.ioctl(fd, UI_DEV_SETUP, payload)
    fcntl.ioctl(fd, UI_DEV_CREATE)


class UInputController:
    """Creates virtual keyboard, absolute pointer, and relative pointer via /dev/uinput."""

    def __init__(self, logger=print) -> None:
        self._log = logger
        self.kbd_fd: int | None = None
        self.abs_fd: int | None = None
        self.rel_fd: int | None = None
        self._rel_acc_x = 0.0
        self._rel_acc_y = 0.0
        self._wheel_acc_x = 0.0
        self._wheel_acc_y = 0.0
        self._last_open_attempt = 0.0
        self._caps_lock = False
        self._num_lock = False
        self._led_seen_caps = False
        self._led_seen_num = False
        self._led_stop = threading.Event()
        self._led_thread: threading.Thread | None = None
        self._init_leds_from_sysfs()
        self._open_devices()

    def ensure_open(self) -> bool:
        if self.kbd_fd is not None and self.abs_fd is not None and self.rel_fd is not None:
            return True
        now = time.monotonic()
        if now - self._last_open_attempt < 1.0:
            return False
        self._last_open_attempt = now
        self._open_devices()
        return self.kbd_fd is not None

    @staticmethod
    def _read_sysfs_led(suffix: str) -> bool | None:
        paths = sorted(glob.glob(f"/sys/class/leds/*::{suffix}/brightness"))
        if not paths:
            return None
        for p in paths:
            try:
                with open(p, "r", encoding="utf-8") as f:
                    if int(f.read().strip()) > 0:
                        return True
            except (OSError, ValueError):
                continue
        return False

    def _init_leds_from_sysfs(self) -> None:
        caps = self._read_sysfs_led("capslock")
        num = self._read_sysfs_led("numlock")
        if caps is not None:
            self._caps_lock = caps
        if num is not None:
            self._num_lock = num

    def _start_led_reader(self) -> None:
        if self.kbd_fd is None:
            return
        self._led_stop.clear()
        fd = self.kbd_fd

        def _loop() -> None:
            while not self._led_stop.is_set() and self.kbd_fd == fd:
                try:
                    rlist, _, _ = select.select([fd], [], [], 0.5)
                    if not rlist:
                        continue
                    data = os.read(fd, INPUT_EVENT_SIZE * 16)
                    if not data:
                        break
                    for off in range(0, len(data) - (len(data) % INPUT_EVENT_SIZE), INPUT_EVENT_SIZE):
                        _sec, _usec, ev_type, code, value = struct.unpack_from("llHHi", data, off)
                        if ev_type == EV_LED:
                            if code == LED_CAPSL:
                                self._caps_lock = bool(value)
                                self._led_seen_caps = True
                            elif code == LED_NUML:
                                self._num_lock = bool(value)
                                self._led_seen_num = True
                except BlockingIOError:
                    continue
                except OSError:
                    break

        self._led_thread = threading.Thread(target=_loop, daemon=True)
        self._led_thread.start()

    def get_caps_lock(self) -> bool:
        if not self._led_seen_caps:
            val = self._read_sysfs_led("capslock")
            if val is not None:
                self._caps_lock = val
        return self._caps_lock

    def get_num_lock(self) -> bool:
        if not self._led_seen_num:
            val = self._read_sysfs_led("numlock")
            if val is not None:
                self._num_lock = val
        return self._num_lock

    def _open_devices(self) -> None:
        self._last_open_attempt = time.monotonic()
        try:
            self.kbd_fd = self._create_keyboard()
            self.abs_fd = self._create_abs_pointer()
            self.rel_fd = self._create_rel_pointer()
            self._start_led_reader()
            time.sleep(0.1)
            self._log("uinput devices ready (virtual keyboard + abs/rel mouse + LED sync)")
        except PermissionError:
            self._log(
                "ERROR: Permission denied opening /dev/uinput. "
                "Ensure 70-uuyc-uinput.rules is installed and run: "
                "sudo udevadm control --reload-rules && sudo udevadm trigger /dev/uinput"
            )
            self.close()
        except OSError as e:
            self._log(f"ERROR: Failed to initialize /dev/uinput: {e}")
            self.close()

    @staticmethod
    def _create_keyboard() -> int:
        fd = os.open("/dev/uinput", os.O_RDWR | os.O_NONBLOCK)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_LED)
        for code in range(1, 249):
            fcntl.ioctl(fd, UI_SET_KEYBIT, code)
        for led in (LED_NUML, LED_CAPSL, LED_SCROLLL):
            fcntl.ioctl(fd, UI_SET_LEDBIT, led)
        _setup_device(fd, "uuyc-cosmic-keyboard", 0x0001)
        return fd

    @staticmethod
    def _create_abs_pointer() -> int:
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_ABS)
        fcntl.ioctl(fd, UI_SET_PROPBIT, INPUT_PROP_DIRECT)
        for btn in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE, BTN_SIDE, BTN_EXTRA, BTN_FORWARD, BTN_BACK):
            fcntl.ioctl(fd, UI_SET_KEYBIT, btn)
        fcntl.ioctl(fd, UI_SET_ABSBIT, ABS_X)
        fcntl.ioctl(fd, UI_SET_ABSBIT, ABS_Y)
        for axis in (ABS_X, ABS_Y):
            abs_setup = struct.pack("HHiiiiii", axis, 0, 0, 0, ABS_MAX, 0, 0, 0)
            fcntl.ioctl(fd, UI_ABS_SETUP, abs_setup)
        _setup_device(fd, "uuyc-cosmic-abs-pointer", 0x0002)
        return fd

    @staticmethod
    def _create_rel_pointer() -> int:
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_REL)
        for btn in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE, BTN_SIDE, BTN_EXTRA, BTN_FORWARD, BTN_BACK):
            fcntl.ioctl(fd, UI_SET_KEYBIT, btn)
        for rel in (REL_X, REL_Y, REL_WHEEL, REL_HWHEEL):
            fcntl.ioctl(fd, UI_SET_RELBIT, rel)
        _setup_device(fd, "uuyc-cosmic-rel-pointer", 0x0003)
        return fd

    def move_abs(self, x: float, y: float, width: int, height: int) -> None:
        if not self.ensure_open() or self.abs_fd is None:
            return
        w = max(1.0, float(width))
        h = max(1.0, float(height))
        cx = max(0.0, min(w, float(x)))
        cy = max(0.0, min(h, float(y)))
        ax = int(round((cx / w) * ABS_MAX))
        ay = int(round((cy / h) * ABS_MAX))
        _write_events(self.abs_fd, [(EV_ABS, ABS_X, ax), (EV_ABS, ABS_Y, ay)])

    def move_rel(self, dx: float, dy: float) -> None:
        if not self.ensure_open() or self.rel_fd is None:
            return
        self._rel_acc_x += float(dx)
        self._rel_acc_y += float(dy)
        ix = int(self._rel_acc_x)
        iy = int(self._rel_acc_y)
        self._rel_acc_x -= ix
        self._rel_acc_y -= iy
        evs = []
        if ix:
            evs.append((EV_REL, REL_X, ix))
        if iy:
            evs.append((EV_REL, REL_Y, iy))
        if evs:
            _write_events(self.rel_fd, evs)

    def nudge_wake(self) -> None:
        """Send a 1px relative pointer jiggle to wake idle monitors and trigger frame damage."""
        if not self.ensure_open() or self.rel_fd is None:
            return
        _write_events(self.rel_fd, [(EV_REL, REL_X, 1)])
        _write_events(self.rel_fd, [(EV_REL, REL_X, -1)])

    def button(self, code: int, pressed: bool) -> None:
        if not self.ensure_open() or self.rel_fd is None:
            return
        _write_events(self.rel_fd, [(EV_KEY, int(code), 1 if pressed else 0)])

    def axis(self, dx: float, dy: float) -> None:
        if not self.ensure_open() or self.rel_fd is None:
            return
        self._wheel_acc_x += float(dx) / 10.0
        self._wheel_acc_y += -float(dy) / 10.0
        ix = int(self._wheel_acc_x)
        iy = int(self._wheel_acc_y)
        self._wheel_acc_x -= ix
        self._wheel_acc_y -= iy
        if ix == 0 and abs(dx) >= 1.0:
            ix = 1 if dx > 0 else -1
            self._wheel_acc_x = 0.0
        if iy == 0 and abs(dy) >= 1.0:
            iy = -1 if dy > 0 else 1
            self._wheel_acc_y = 0.0
        evs = []
        if ix:
            evs.append((EV_REL, REL_HWHEEL, ix))
        if iy:
            evs.append((EV_REL, REL_WHEEL, iy))
        if evs:
            _write_events(self.rel_fd, evs)

    def key(self, code: int, pressed: bool) -> None:
        if not self.ensure_open() or self.kbd_fd is None:
            return
        c = int(code)
        if 1 <= c <= 248:
            _write_events(self.kbd_fd, [(EV_KEY, c, 1 if pressed else 0)])

    def close(self) -> None:
        self._led_stop.set()
        thread = self._led_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._led_thread = None
        for attr in ("kbd_fd", "abs_fd", "rel_fd"):
            fd = getattr(self, attr, None)
            if fd is not None:
                try:
                    fcntl.ioctl(fd, UI_DEV_DESTROY)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, attr, None)
