"""
PC 端离线联调测试：打桩 sensor / lcd / UART，跑 k210/06_stream_lcd.py，
验证图传帧真的发出、参数回写真的生效。不需要板子。
运行：python tools/test_stream.py
"""
import contextlib
import io
import math
import os
import re
import struct
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "k210"))

from vol_monitor import (FrameParser, MAGIC, T_CFG, T_IMG, T_LOG, T_PROF,
                         PARAM_KEYS, parse_cfg)

SRC = io.open(os.path.join(ROOT, "k210", "06_stream_lcd.py"),
              encoding="utf-8").read()

FAKE_JPEG = b"\xff\xd8\xff\xe0FAKEJPEG\xff\xd9"


class StopLoop(Exception):
    pass


class Stat:
    def __init__(self, m):
        self.m = m

    def mean(self):
        return self.m


class JpegObj:
    def to_bytes(self):
        return FAKE_JPEG


class FakeImg:
    def __init__(self, rec, line_y=120.0):
        self.rec = rec
        self.line_y = line_y

    def width(self):
        return 320

    def height(self):
        return 240

    def get_statistics(self, roi=None):
        x, y, w, h = roi
        v = 200.0 - 70.0 * math.exp(-((y - self.line_y) ** 2) / 8.0)
        return Stat(v)

    def get_pixel(self, x, y):
        return 128

    def to_grayscale(self, copy=False):
        return FakeImg(self.rec, self.line_y) if copy else self

    def copy(self, roi=None, copy_to_fb=False):
        return FakeImg(self.rec, self.line_y)

    def compressed(self, quality=35):
        self.rec["jpeg_calls"].append(quality)
        return JpegObj()

    def compress(self, quality=35):
        self.rec["jpeg_calls"].append(quality)
        return self

    def to_bytes(self):
        return FAKE_JPEG

    def lens_corr(self, strength=1.8, zoom=1.0):
        return self

    def draw_line(self, *a, **k):
        return True

    def draw_arrow(self, *a, **k):
        return True

    def draw_rectangle(self, *a, **k):
        return True

    def draw_string(self, *a, **k):
        return True


class FakeUART:
    UART1 = 1
    UART2 = 2
    UART3 = 3
    UARTHS = 4

    def __init__(self, *a, **k):
        self.args = a
        self.kwargs = k
        self.rec = CURRENT["rec"]
        self.rec["uart_ctor"].append((a, k))

    def write(self, data):
        b = bytes(data)
        self.rec["tx"].extend(b)
        return len(b)

    def read(self, n=None):
        rec = self.rec
        rec["reads"] += 1
        if rec["reads"] == 3 and not rec["injected"]:
            rec["injected"] = True
            return b"SET MIN_STRENGTH=6.5;TOL_PX=5;LIQ_NEAREST=False\n"
        return None

    def init(self, *a, **k):
        self.rec["uart_init"].append((a, k))

    @staticmethod
    def repl_uart():
        # 板载模式：返回 REPL 所用的串口对象
        return FakeUART()


CURRENT = {"rec": None}


def make_modules():
    rec = {
        "shots": 0, "disp": 0, "tx": bytearray(), "uart_ctor": [],
        "uart_init": [], "jpeg_calls": [], "reads": 0, "injected": False,
    }
    CURRENT["rec"] = rec

    ft = types.ModuleType("time")
    ft.ticks_ms = lambda: rec["shots"] * 100
    ft.ticks_diff = lambda a, b: a - b
    ft.sleep_ms = lambda m: None

    fs = types.ModuleType("sensor")
    fs.GRAYSCALE, fs.RGB565, fs.QVGA = 1, 2, 3
    for n in ("reset", "set_pixformat", "set_framesize", "set_auto_gain",
              "set_auto_whitebal", "set_auto_exposure", "set_vflip",
              "set_hmirror", "set_saturation", "skip_frames"):
        setattr(fs, n, lambda *a, **k: None)

    def snap():
        rec["shots"] += 1
        if rec["shots"] > 12:
            raise StopLoop()
        return FakeImg(rec)

    fs.snapshot = snap

    fl = types.ModuleType("lcd")
    fl.init = lambda *a, **k: None
    fl.width = lambda: 320
    fl.height = lambda: 240
    fl.fill_rectangle = lambda *a: None
    fl.draw_string = lambda *a: None
    fl.display = lambda im: None

    fm = types.ModuleType("fpioa_manager")
    fpioa = types.SimpleNamespace(UART1_TX=101, UART1_RX=102)
    fm.fm = types.SimpleNamespace(
        fpioa=fpioa,
        register=lambda pin, func, force=False: rec.setdefault(
            "registered", []).append((pin, func, force)),
    )

    machine = types.ModuleType("machine")
    machine.UART = FakeUART

    sys.modules["time"] = ft
    sys.modules["sensor"] = fs
    sys.modules["lcd"] = fl
    sys.modules["fpioa_manager"] = fm
    sys.modules["machine"] = machine
    sys.modules["ustruct"] = struct
    return rec


def main():
    import ast
    ast.parse(SRC, filename="06_stream_lcd.py")
    print("[1] board script syntax OK (%d lines)" % len(SRC.splitlines()))

    rec = make_modules()
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            exec(compile(SRC, "06_stream_lcd.py", "exec"),
                 {"__name__": "__main__"})
    except StopLoop:
        pass

    log = out.getvalue()
    assert "[stream] port=onboard baud=460800 OK (IDE must disconnect)" in log, log[-600:]
    assert not rec.get("registered"), "onboard mode must NOT touch fm.register"
    assert rec["uart_init"], "repl_uart().init() should be called"
    print("[2] onboard (board Type-C) mode: no wiring, no fm.register")

    p = FrameParser()
    frames = []
    # 模拟串口按 13 字节分片到达 PC
    tx = bytes(rec["tx"])
    for i in range(0, len(tx), 13):
        frames.extend(p.feed(tx[i:i + 13]))
    kinds = {}
    for typ, payload in frames:
        kinds[typ] = kinds.get(typ, 0) + 1
    assert p.crc_errors == 0, p.crc_errors
    assert kinds.get(T_LOG, 0) >= 8, kinds
    # STREAM_EVERY=4 时 12 帧循环里约 2~3 张图
    assert kinds.get(T_IMG, 0) >= 2, kinds
    assert kinds.get(T_PROF, 0) >= 2, kinds
    assert kinds.get(T_CFG, 0) >= 2, kinds
    print("[3] frames by type: %s (CRC errors=%d, %d bytes)"
          % (kinds, p.crc_errors, len(tx)))

    imgs = [pl for t, pl in frames if t == T_IMG]
    assert all(pl == FAKE_JPEG for pl in imgs), "JPEG payload mismatch"
    profs = [pl for t, pl in frames if t == T_PROF]
    y0, n, lo, span = struct.unpack("<HHff", profs[0][:12])
    assert y0 == 8 and n == 224 and len(profs[0]) == 12 + 224
    print("[4] JPEG payload + PROFILE header (y0=%d n=%d) OK" % (y0, n))

    cfgs = [parse_cfg(pl) for t, pl in frames if t == T_CFG]
    first, last = cfgs[0], cfgs[-1]
    assert first.get("MIN_STRENGTH") == "4.0", first
    assert last.get("MIN_STRENGTH") == "6.5", last
    assert last.get("TOL_PX") == "5", last
    assert last.get("LIQ_NEAREST") == "False", last
    assert rec["injected"], "SET command never injected"
    print("[5] PC SET command applied on board: MIN_STRENGTH 4.0 -> 6.5, "
          "TOL_PX -> 5, LIQ_NEAREST -> False")

    # 状态文本应包含 hold / lock 字段
    logs = [pl.decode() for t, pl in frames if t == T_LOG]
    assert any("state=ADD" in x and "sig=" in x and "hold=" in x
               for x in logs), logs[:2]
    print("[6] LOG frames carry full status line")

    # 可选 uart1 模式：外接 USB-TTL 时才需要 fm.register
    src2 = SRC.replace('STREAM_PORT = "onboard"', 'STREAM_PORT = "uart1"')
    assert src2 != SRC
    rec2 = make_modules()
    out2 = io.StringIO()
    try:
        with contextlib.redirect_stdout(out2):
            exec(compile(src2, "06_uart1.py", "exec"),
                 {"__name__": "__main__"})
    except StopLoop:
        pass
    assert rec2["registered"], "uart1 mode must map pins via fm.register"
    assert "[stream] port=uart1" in out2.getvalue()
    p2 = FrameParser()
    f2 = p2.feed(bytes(rec2["tx"]))
    assert any(t == T_IMG for t, _ in f2) and p2.crc_errors == 0
    print("[7] optional uart1 mode still works (fm.register + IMG frames)")
    print("ALL PASS - board stream + PC parser work together")
    return 0


if __name__ == "__main__":
    sys.exit(main())
