"""
PC 端离线自测：不需要 K210 开发板。

用打桩的 sensor / lcd + 合成灰度图，验证 04_volumetric.py 的完整状态机：
  ADD / SLOW ADD / DONE(合拢) / OVER / 空瓶 ADD / NO LINE / SEEK / 极性反转
  + 多干扰峰 / 强印刷刻线滤弱峰 / 液面远强于刻线时的门控
基线按 2026-11-08 实拍瓶设定：深棕色印刷刻线（强） + 无色水弯月面（弱）。
运行：python tools/test_volumetric.py
"""
import ast
import contextlib
import glob
import io
import math
import os
import re
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "k210"))

SRC_MOD = io.open(os.path.join(ROOT, "k210", "04_volumetric.py"),
                  encoding="utf-8").read()
SRC_SINGLE = io.open(os.path.join(ROOT, "k210", "05_volumetric_lcd.py"),
                     encoding="utf-8").read()


class StopLoop(Exception):
    pass


class Stat:
    def __init__(self, m):
        self.m = m

    def mean(self):
        return self.m


class FakeImg:
    """合成图：按 roi 的 x/w 决定这是中央带还是左右窄带。"""

    def __init__(self, center, left, right, rec):
        self.center = center      # [(y, amp), ...]
        self.left = left
        self.right = right
        self.rec = rec

    def width(self):
        return 320

    def height(self):
        return 240

    def get_statistics(self, roi=None):
        x, y, w, h = roi
        if w >= 40:
            data = self.center
        elif x < 150:
            data = self.left
        else:
            data = self.right
        v = 200.0
        for L, amp in data:
            v -= amp * math.exp(-((y - L) ** 2) / 8.0)
        return Stat(v)

    def get_pixel(self, x, y):
        return 128

    def to_grayscale(self, copy=False):
        if copy:
            return FakeImg(self.center, self.left, self.right, self.rec)
        return self

    def draw_line(self, *a, **k):
        return True

    def draw_arrow(self, *a, **k):
        return True

    def draw_rectangle(self, *a, **k):
        return True

    def draw_string(self, *a, **k):
        self.rec["text"].append(str(a[2]) if len(a) > 2 else "")
        return True


def make_harness(center, left, right, frames=8, script=None):
    """script(n) 可返回 (center, left, right) 让每帧图像不同，用于模拟信号闪烁。"""
    rec = {"shots": 0, "disp": 0, "text": [], "fill": []}

    ft = types.ModuleType("time")
    ft.ticks_ms = lambda: 0
    ft.ticks_diff = lambda a, b: a - b
    ft.sleep_ms = lambda m: None

    fs = types.ModuleType("sensor")
    fs.GRAYSCALE, fs.RGB565, fs.QVGA = 1, 2, 3
    fs.reset = lambda *a, **k: None
    fs.set_pixformat = lambda *a, **k: None
    fs.set_framesize = lambda *a, **k: None
    fs.set_auto_gain = lambda *a, **k: None
    fs.set_auto_whitebal = lambda *a, **k: None
    fs.set_auto_exposure = lambda *a, **k: None
    fs.set_vflip = lambda *a, **k: None
    fs.set_hmirror = lambda *a, **k: None
    fs.set_saturation = lambda *a, **k: None
    fs.skip_frames = lambda *a, **k: None

    def snap():
        rec["shots"] += 1
        if rec["shots"] > frames:
            raise StopLoop()
        if script is not None:
            c, l, r = script(rec["shots"])
            return FakeImg(c, l, r, rec)
        return FakeImg(center, left, right, rec)

    fs.snapshot = snap

    fl = types.ModuleType("lcd")
    fl.init = lambda *a, **k: None
    fl.width = lambda: 320
    fl.height = lambda: 240

    def fill_rect(*a):
        rec["fill"].append(a)

    def draw_str(*a):
        rec["text"].append(str(a[2]) if len(a) > 2 else "")

    def display(im):
        rec["disp"] += 1

    fl.fill_rectangle = fill_rect
    fl.draw_string = draw_str
    fl.display = display

    sys.modules["time"] = ft
    sys.modules["sensor"] = fs
    sys.modules["lcd"] = fl
    return rec


def run(name, center, left, right, src, frames=8, script=None):
    rec = make_harness(center, left, right, frames, script)
    # 每个场景强制重导入：MicroPython 模块会缓存首个打桩的 sensor/lcd 绑定
    for m in ("vol_config", "vol_core", "vol_lcd"):
        sys.modules.pop(m, None)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            exec(compile(src, "volumetric.py", "exec"),
                 {"__name__": "__main__"})
    except StopLoop:
        pass
    lines = [l for l in out.getvalue().splitlines() if l.startswith("f=")]
    last = lines[-1] if lines else ""
    state = ""
    delta = ""
    m = re.search(r"state=(.+?)\s+\w+=", last)
    if m:
        state = m.group(1).strip()
    for tok in last.split():
        if tok.startswith("delta="):
            delta = tok[6:]
    return state, delta, out.getvalue()


def bands(line_y, liq_y, curve, amp_line=70.0, amp_liq=30.0):
    """构造三带：刻线水平，液面下凹（VFLIP 后中央比两侧靠上）。

    amp_line=70 / amp_liq=30 对应实拍瓶：棕色印刷刻线是高对比暗带，
    无色水弯月面明显更弱。旧版 18/55 是按「弱蚀刻线 + 强液面」设的，
    与这只瓶相反，会掩盖刻线被液面拉偏的问题。
    """
    line = [(line_y, amp_line)]
    if liq_y is None:
        return line, line, line
    side = liq_y + curve
    return ([(line_y, amp_line), (liq_y, amp_liq)],
            [(line_y, amp_line), (side, amp_liq)],
            [(line_y, amp_line), (side, amp_liq)])


def main():
    import vol_config as C

    py = sorted(glob.glob(os.path.join(ROOT, "k210", "*.py")) +
                glob.glob(os.path.join(ROOT, "tools", "*.py")))
    for f in py:
        ast.parse(io.open(f, encoding="utf-8").read(), filename=f)
    print("[1] syntax OK (%d .py files)" % len(py))

    # y_m = line_y + delta / DELTA_SIGN；DELTA_SIGN=-1 时 ADD 的液面在刻线上方
    def ym(d):
        return 120.0 + d / C.DELTA_SIGN

    cases = []
    c, l, r = bands(120, ym(30), 4)
    cases.append(("ADD (delta 30)", c, l, r, "ADD"))
    c, l, r = bands(120, ym(8), 4)
    cases.append(("SLOW ADD (delta 8)", c, l, r, "SLOW"))
    # 合拢：只有一条弯曲带，中央 120、两侧 124
    merged = ([(120.0, 55.0)], [(124.0, 55.0)], [(124.0, 55.0)])
    cases.append(("DONE (merged)", merged[0], merged[1], merged[2], "DONE"))
    c, l, r = bands(120, ym(-8), 4)
    cases.append(("OVER (delta -8)", c, l, r, "OVER"))
    c, l, r = bands(120, None, 0)
    cases.append(("EMPTY FLASK -> ADD", c, l, r, "ADD"))
    cases.append(("NO LINE", [], [], [], "NO LINE"))
    c, l, r = bands(100, ym(30) - 20, 4)
    cases.append(("SEEK (line off center)", c, l, r, "SEEK"))
    c, l, r = bands(120, ym(30), 4, amp_line=-70.0, amp_liq=-30.0)
    cases.append(("ADD polarity flipped", c, l, r, "ADD"))
    # 真实画面里的多峰打架：中央带塞几个反光/标签干扰峰
    c, l, r = bands(120, ym(30), 4)
    c = c + [(40.0, 30.0), (60.0, 40.0), (180.0, 35.0)]
    cases.append(("ADD with clutter", c, l, r, "ADD"))
    c, l, r = bands(100, ym(30) - 20, 4)
    c = c + [(40.0, 35.0), (150.0, 30.0)]
    cases.append(("SEEK with clutter", c, l, r, "SEEK"))
    # 液面比刻线强很多（极端对照），寻线仍必须锁定刻线、不能锁到液面
    c, l, r = bands(120, ym(30), 4, amp_line=25.0, amp_liq=120.0)
    cases.append(("ADD bright liquid", c, l, r, "ADD"))
    # 实拍瓶：强印刷刻线 + 多个弱干扰峰（反光/印字），新阈值应把弱峰滤掉
    c, l, r = bands(120, ym(30), 4)
    c = c + [(40.0, 5.0), (60.0, 6.0), (180.0, 4.0)]
    cases.append(("strong mark, weak clutter", c, l, r, "ADD"))

    print("[2] state machine cases (single-file vs modular)")
    failures = []
    for name, c, l, r, want in cases:
        s1, d1, raw1 = run(name, c, l, r, SRC_SINGLE)
        s2, d2, raw2 = run(name, c, l, r, SRC_MOD)
        ok1 = (want in s1) if want == "SLOW" else (s1 == want)
        ok2 = (want in s2) if want == "SLOW" else (s2 == want)
        print("  %-24s single=%-11s mod=%-11s delta=%s"
              % (name, s1 or "?", s2 or "?", d1))
        if not ok1:
            failures.append((name + " [single]", want, s1, raw1))
        if not ok2:
            failures.append((name + " [modular]", want, s2, raw2))
        # v3 核心：强印刷刻线 + 弱干扰峰，抬高阈值后弱峰应被滤掉
        if name == "strong mark, weak clutter":
            for tag, raw in (("single", raw1), ("modular", raw2)):
                fl = [x for x in raw.splitlines() if x.startswith("f=")]
                m = re.search(r"peaks=(\d+)", fl[-1]) if fl else None
                pk = int(m.group(1)) if m else -1
                print("     %s peaks=%d (want <=4)" % (tag, pk))
                if pk > 4:
                    failures.append((name + " [peaks/%s]" % tag,
                                     "<=4", str(pk), raw))
    if failures:
        for name, want, got, raw in failures:
            print("     FAIL %-24s want=%-10s got=%s" % (name, want, got))
            print("     tail: %s" % raw.replace("\n", " | ")[-300:])
        raise AssertionError("%d cases failed" % len(failures))
    print("[3] all %d cases PASS in BOTH builds" % len(cases))

    # delta 数值正确性（单文件版）
    c, l, r = bands(120, ym(30), 4)
    state, delta, _ = run("delta check", c, l, r, SRC_SINGLE)
    assert abs(float(delta) - 30.0) < 2.0, delta
    print("[4] delta numeric OK (%.1f px)" % float(delta))

    # v3.1：真实上板出现「peaks 在 0/1 之间跳、频繁闪 NO LINE」，
    # 用短暂丢线验证保持逻辑。注意 init() 会先消耗 1~2 张 snapshot，
    # 主循环首帧约从 shots=3 开始，所以空帧放在 shots=4/5。
    c0, l0, r0 = bands(120, None, 0)

    def flicker(n):
        return ([], [], []) if n in (4, 5) else (c0, l0, r0)

    for src, tag in ((SRC_SINGLE, "single"), (SRC_MOD, "modular")):
        st, dl, raw = run("dropout", c0, l0, r0, src,
                          frames=16, script=flicker)
        fl = [x for x in raw.splitlines() if x.startswith("f=")]
        bad = [x for x in fl if "state=NO LINE" in x]
        held = [x for x in fl if "hold=Y" in x]
        print("     %-7s dropout: f-lines=%d NO_LINE=%d hold=Y=%d"
              % (tag, len(fl), len(bad), len(held)))
        assert not bad, (tag, bad[:2])
    print("[5] signal dropout: no NO LINE flicker in BOTH builds")

    # 纯函数级验证 HOLD 分支（绕过 PROFILE_EMA：EMA 会跨帧保留峰，
    # 使空帧仍检出 peaks=1，主循环里 HOLD 未必触发）
    import vol_core as V
    V.reset_lock()
    rec0 = {"text": []}
    good = FakeImg(c0, l0, r0, rec0)
    first, _ = V.find_line(good, 120, None)
    assert first["y_line"] is not None, first
    empty = FakeImg([], [], [], rec0)
    held_res, _ = V.find_line(empty, 120, None)
    assert held_res["y_line"] is not None and held_res["held"] is True, held_res
    for _ in range(C.LOST_HOLD_FRAMES):
        held_res, _ = V.find_line(empty, 120, None)
    assert held_res["y_line"] is None, "超过保持帧数应真正判丢线"
    print("[6] HOLD branch: keeps line for %d frames then drops"
          % C.LOST_HOLD_FRAMES)
    print("ALL PASS - volumetric module ready to upload")


if __name__ == "__main__":
    main()
