"""
offline_selftest.py - 不接板子、不接容量瓶，在 PC 上验证视觉核心逻辑

用合成的行均值曲线喂给 vision_core，验证：
  - 水平直线判为刻度线、下凹曲线判为弯月面、最低点位置正确
  - 亮带/暗带（极性反转）都能检出 -> 溶液颜色/照明方式无关
  - 上凸液面能判为 meniscus_upper
  - 只有刻线时不会凭空造出液面
  - 加噪声后亚像素误差仍在 1 px 内

运行： python tools/offline_selftest.py
"""
import math
import os
import random
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "k210"))
sys.modules["sensor"] = types.SimpleNamespace()   # 绕过 MaixPy 依赖

import vision_core as V


class Stat:
    def __init__(self, mean):
        self._mean = mean

    def mean(self):
        return self._mean


class FakeImg:
    """按 (列中心, 行) 返回灰度均值，模拟三条列带上的暗带/亮带。"""

    def __init__(self, fn):
        self.fn = fn

    def height(self):
        return 240

    def get_statistics(self, roi):
        x, y, w, h = roi
        return Stat(self.fn(x + w / 2.0, y))


def gauss(y, center, sigma=2.0):
    return math.exp(-((y - center) ** 2) / (2.0 * sigma * sigma))


def make_fn(line_y, side_y, mid_y, base, amp, polarity, noise=0.0):
    def fn(cx, y):
        v = base + polarity * amp * gauss(y, line_y)
        if side_y is not None:
            my = mid_y if 140 < cx < 180 else side_y
            v += polarity * amp * gauss(y, my)
        if noise:
            v += random.gauss(0.0, noise)
        return v
    return fn


def run():
    cfg = dict(V.CFG)
    cases = [
        ("暗线 + 凹液面", make_fn(100, 140, 150, 200, 70, -1), 100, 150, "meniscus_lower"),
        ("亮线 + 亮液面（极性反转）", make_fn(100, 140, 150, 60, 70, +1), 100, 150, "meniscus_lower"),
        ("上凸液面", make_fn(100, 150, 140, 200, 70, -1), 100, 140, "meniscus_upper"),
        ("只有水平线（无液面）", make_fn(100, None, None, 200, 70, -1), 100, None, None),
        ("暗线 + 凹液面 + 噪声", make_fn(100, 140, 150, 200, 70, -1, noise=3.0), 100, 150, "meniscus_lower"),
    ]

    print("%-28s %-9s %-9s %-8s %-8s %s" % (
        "case", "y_line", "y_m", "delta", "conf", "kind"))
    print("-" * 88)
    ok = True
    for name, fn, exp_line, exp_men, exp_kind in cases:
        random.seed(7)
        r = V.measure(FakeImg(fn), cfg)
        yl = r["y_line"]
        ym = r["y_m"]
        kind = r["meniscus"]["kind"] if r["meniscus"] else None
        print("%-28s %-9s %-9s %-8s %-8.0f %s" % (
            name,
            ("%.2f" % yl) if yl is not None else "-",
            ("%.2f" % ym) if ym is not None else "-",
            ("%.2f" % r["delta_px"]) if r["delta_px"] is not None else "-",
            r["conf"], kind or "-"))
        try:
            assert yl is not None and abs(yl - exp_line) < 1.5, "刻线位置偏差过大"
            if exp_men is None:
                assert ym is None, "不该凭空检出液面"
            else:
                assert ym is not None and abs(ym - exp_men) < 1.5, "液面位置偏差过大"
                assert kind == exp_kind, "液面形状分类错误"
        except AssertionError as e:
            ok = False
            print("   FAIL: %s" % e)

    score = V.horizontal_line_score(FakeImg(make_fn(100, 140, 150, 200, 70, -1)), cfg)
    ppm = V.mm_per_px_from_z(2.5, 10.0)
    print("\n水平线评分 = %.2f (应 >0)" % score)
    print("Z 轴自标定 2.5mm / 10px = %.3f mm/px (应为 0.250)" % ppm)
    ok = ok and score > 0 and abs(ppm - 0.25) < 1e-9

    print("\n%s" % ("ALL PASS - 算法逻辑可上板" if ok else "FAILED - 先修算法再上板"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(run())
