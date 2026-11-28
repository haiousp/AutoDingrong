"""
02_target_test.py - 打印靶标调试（容量瓶的替代品，本轮核心）

把 tools/print_target.svg 用 A4 100% 比例打印，贴在瓶位，让靶标上的
「模拟刻度线」和「凹液面」都落在画面中央 ROI 内，然后运行本脚本。

实时输出：
    y_line / y_m / delta_px / delta_mm / conf / 形状二次项 a / fps

验证清单（容量瓶到货前必须全过）：
  [ ] 水平线被判为 line，U 形线被判为 meniscus_lower
  [ ] 上下平移靶标，delta_px 线性变化且符号正确（液面在刻线下方为正）
  [ ] 把靶标换成亮线/换底色，仍能检出（颜色/极性无关）
  [ ] 标尺线组能读出稳定的峰间距，算出 px_per_mm 写入 config.BASICS
  [ ] 静止时 delta_px 抖动 <=1~2 px

用法：MaixPy IDE 运行，终端输出复制到 README 调试记录表。
      Ctrl+C 停止；改 config.py 里的 VISION/BASICS 后重跑，不用改本文件。
"""
import time
import sensor

try:
    import vision_core as V
    from config import BASICS
except ImportError as e:
    print("缺少依赖模块：%s" % e)
    print("请先把 config.py / vision_core.py 上传到板子根目录，再运行本脚本。")
    print("（IDE 点「运行」不会自动上传 import 的本地 .py）")
    raise

cfg = V.CFG
x0, y0, w, h = cfg["roi"]


def list_peaks(img, ylo=None, yhi=None):
    """打印整个 ROI（或指定行范围）的所有行曲线峰，用于找标尺线组。"""
    ya = ylo if ylo is not None else y0
    yb = yhi if yhi is not None else y0 + h
    p = V.row_profile(img, x0, w, ya, yb)
    d = V.detrend(p, cfg["trend_win"])
    pk = V.top_peaks(d, 12, cfg["peak_gap"], cfg["min_strength"])
    out = [(ya + V.subpixel(d, i), round(v, 1)) for i, v in pk]
    return sorted(out)


def ruler_calibration(img):
    """若 config.BASICS['ruler_band'] 已填，用 5mm 标尺线组算 px/mm。"""
    band = BASICS["ruler_band"]
    if not band:
        return None
    ys = [p[0] for p in list_peaks(img, band[0], band[1])]
    if len(ys) < 3:
        return None
    gaps = [ys[i + 1] - ys[i] for i in range(len(ys) - 1)]
    gaps = [g for g in gaps if 3.0 <= g <= 60.0]
    if not gaps:
        return None
    gaps.sort()
    mid = gaps[len(gaps) // 2]
    return mid / BASICS["ruler_step_mm"], gaps


def main():
    print("==== 靶标调试 ====")
    print("ROI=%s  meniscus=%s" % (cfg["roi"], cfg["meniscus"]))
    print("摆放：调整工作距，让靶标 40mm 瓶颈区约占满画面中央 128 px；")
    print("      A 刻度线与 B 凹液面必须同时落在画面内（相距约 25 mm ≈ 90 px）；")
    print("      建议把 A 放在画面中心偏上，给下方的 B 留出空间。")
    print("      C 标尺区距主靶标较远，需单独移到画面中央才能标定 px/mm。")
    print("验证：上下平移卡片模拟液面上升，delta_px 应线性变化且符号一致；")
    print("      翻面/换底色验证极性无关；静止时 delta_px 抖动应 <=1~2 px。")
    V.init_sensor(cfg)

    # 先打一次全 ROI 峰位，帮助用户确定标尺所在的图像行范围
    img = sensor.snapshot()
    peaks = list_peaks(img)
    print("\n[首次峰位] %s" % [(round(y, 1), v) for y, v in peaks])
    print("把标尺线组那一段的行范围填进 config.BASICS['ruler_band'] 即可自动算 px/mm")

    band = BASICS["ruler_band"]
    if band:
        cal = ruler_calibration(img)
        print("[标尺标定] %s" % (cal if cal else "峰数不足，检查 ruler_band 范围"))
        if cal:
            px_per_mm, gaps = cal
            print("  px_per_mm = %.3f  -> 填入 config.BASICS['px_per_mm']" % px_per_mm)
            print("  相邻间距(px) = %s" % [round(g, 1) for g in gaps])

    print("\n---- 实时测量（每 %d ms 一行）----" % BASICS["loop_period_ms"])
    print("state: y_line / y_m / d_px / d_mm / conf / a_line / a_men / fps")
    last = time.ticks_ms()
    prev = last
    fps = 0.0
    y_line_ref = None
    while True:
        now = time.ticks_ms()
        if time.ticks_diff(now, last) < BASICS["loop_period_ms"]:
            time.sleep_ms(5)
            continue
        period = time.ticks_diff(now, prev)
        prev = now
        fps = 1000.0 / max(period, 1)
        last = now
        im = sensor.snapshot()
        r = V.measure(im, cfg, y_line_ref)
        if r["line"] is not None:
            y_line_ref = r["line"]["y"]
        d_px = r["delta_px"]
        ppm = BASICS["px_per_mm"]
        d_mm = (d_px / ppm) if (d_px is not None and ppm > 0) else None
        a_l = r["line"]["a"] if r["line"] else None
        a_m = r["meniscus"]["a"] if r["meniscus"] else None
        kinds = "%s/%s" % (
            r["line"]["kind"] if r["line"] else "-",
            r["meniscus"]["kind"] if r["meniscus"] else "-")
        print("%6.1f / %6.1f / %6.1f / %s / %3.0f / %s / %s / %.1f  %s" % (
            r["y_line"] if r["y_line"] is not None else -1,
            r["y_m"] if r["y_m"] is not None else -1,
            d_px if d_px is not None else -1,
            ("%6.2f" % d_mm) if d_mm is not None else "   n/a",
            r["conf"],
            ("%6.2f" % a_l) if a_l is not None else "   n/a",
            ("%6.2f" % a_m) if a_m is not None else "   n/a",
            fps, kinds))


main()
