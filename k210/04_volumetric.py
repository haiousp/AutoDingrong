"""
04_volumetric.py - 完整定容视觉（板子根目录）

在 03_align_lcd.py 的对线助手基础上加液体识别：
  刻线未对齐 -> 红色横线 + 上下箭头（沿用已实板验证的逻辑）
  已对齐、液面低于刻线 -> ADD / SLOW ADD，横线黄色
  液面与刻线齐平       -> DONE + YES，横线绿色
  液面超过刻线         -> OVER，横线红色
  找不到液面           -> NO LIQUID

依赖（必须一起上传到板子根目录，不能放子目录）：
  vol_config.py / vol_core.py / vol_lcd.py
本文件用 IDE 打开点「运行」；或另存为 main.py 上电自启。

上板第一步校准 DELTA_SIGN：往瓶里加一点水，串口 delta 应该变小；
若变大，把 vol_config.py 的 DELTA_SIGN 改成 +1 并重启板子。
"""
import time
import sensor
import lcd

try:
    import vol_config as C
    import vol_core as V
    import vol_lcd as L
except ImportError as e:
    print("[err] missing module -> %s" % e)
    print("[err] upload vol_config.py / vol_core.py / vol_lcd.py to board ROOT")
    raise

CY = L.init()

hist = []
smooth_err = 0.0
smooth_delta = None
ema_profile = None
stable = 0
merge_hold = 0
prev_aligned = False
frame = 0
display_fail = 0
clock_start = time.ticks_ms()


def choose_line_color(state):
    """按状态选 LCD 层横线颜色，自动匹配探测到的 int / tuple 形式。"""
    if isinstance(L.FILL_COLORS[0], int):
        red, green, yellow = C.LCD_RED, C.LCD_GREEN, C.LCD_YELLOW
    else:
        red, green, yellow = C.C_RED, C.C_GREEN, (255, 220, 0)
    if state == "DONE":
        return green
    if state in ("ADD", "SLOW ADD"):
        return yellow
    return red


while True:
    raw = sensor.snapshot()
    algo, disp = L.prepare(raw)
    algo, disp = L.apply_lens_corr(algo, disp)

    # 门控：把上一帧的对线结果传进去，未对线时完全不做液体识别，
    # 避免刻线/液面/反光在同一帧里抢峰（v2 修复）。
    r, ema_profile = V.analyze(algo, CY, ema_profile, prev_aligned)

    # 1) err 平滑（沿用 03 的丢线清零逻辑，避免 NO LINE 显示过期数值）
    if r["y_line"] is None:
        smooth_err = 0.0
        smooth_delta = None
        hist = []
        stable = 0
        valid = False
        prev_aligned = False
        V.reset_lock()
    else:
        valid = True
        hist.append(r["err"])
        if len(hist) > C.HIST_LEN:
            hist.pop(0)
        m = V.median(hist)
        smooth_err = C.SMOOTH_ALPHA * m + (1 - C.SMOOTH_ALPHA) * smooth_err

    aligned = valid and abs(smooth_err) <= C.TOL_PX
    if (C.REQUIRE_SINGLE_LINE and r["two_lines"]
            and r["gap"] is not None and r["gap"] > C.MERGE_GAP_PX):
        aligned = False
    prev_aligned = aligned

    # 2) delta 平滑 + 状态机
    if r["delta"] is None:
        # 液面刚与刻线合拢时两个峰会并成一个，core 已尽量用「弯曲单峰」
        # 识别；这里再兜一层：若上一帧 delta 已逼近 0，短暂保持合拢态，
        # 避免液面贴线时状态在 DONE / NO LIQUID 之间来回跳。
        if smooth_delta is not None and -C.TOL_PX <= smooth_delta <= C.ADD_SLOW_PX:
            smooth_delta = 0.0
            merge_hold += 1
            if merge_hold > C.MERGE_HOLD_FRAMES:
                smooth_delta = None
                merge_hold = 0
        else:
            smooth_delta = None
            merge_hold = 0
            stable = 0
    else:
        merge_hold = 0
        if smooth_delta is None:
            smooth_delta = r["delta"]
        else:
            a = C.LIQ_SMOOTH_ALPHA
            smooth_delta = a * r["delta"] + (1 - a) * smooth_delta

    if not valid:
        state = "NO LINE"
    elif not aligned:
        state = "SEEK"
    elif smooth_delta is None:
        # 空瓶 / 液面还在视野外时找不到弯月面，按用户要求也提示 ADD；
        # 想看诊断状态把 EMPTY_AS_ADD 改成 False。合拢态已被上面兜底为 0.0，
        # 会走 DONE 分支，不会误进这里。
        state = "ADD" if C.EMPTY_AS_ADD else "NO LIQUID"
    elif smooth_delta > C.ADD_SLOW_PX:
        state = "ADD"
    elif smooth_delta > C.TOL_PX:
        state = "SLOW ADD"
    elif smooth_delta >= C.OVER_PX:
        state = "DONE"
    else:
        state = "OVER"

    if state == "DONE":
        stable += 1
    else:
        stable = 0
    green_ok = (state == "DONE" and stable >= C.STABLE_FRAMES)

    # 3) 图像层叠加：参考线兜底 / 液面标记 / 箭头 / 大字 / 状态栏
    L.draw_hline(disp, CY, 3 if green_ok else 1)
    if aligned and r["y_m"] is not None and C.SHOW_LIQ_MARK:
        L.draw_hline(disp, int(r["y_m"]), 1)
    if state == "SEEK" and valid:
        need_up = smooth_err < -C.TOL_PX
        if C.ARROW_INVERT:
            need_up = not need_up
        L.draw_arrow(disp, L.W - 46, L.H // 2 - 12, need_up)
        L.label(disp, L.W - 78, L.H // 2 + 30,
                "MOVE UP" if need_up else "MOVE DOWN")
    if state == "DONE":
        L.label_big(disp, L.W // 2 - 30, CY - 34, "YES")
    else:
        L.label_big(disp, 8, CY - 34, state)

    dtxt = ("%+.1f" % smooth_delta) if smooth_delta is not None else "--"
    L.label(disp, 4, 4, "ERR %+d D %s S%.1f F%.1f"
            % (int(smooth_err), dtxt, r["signal"], r["floor"]))
    L.label(disp, 4, 22, "%s  LOCK %s  LIQ %.1f"
            % (state, "Y" if r["locked"] else "N", r["liq_signal"]))
    if state == "NO LINE":
        L.label(disp, 4, 40, "NO LINE FOUND - CHECK LIGHT")
    elif r["held"]:
        L.label(disp, 4, 40, "LINE HELD (SIGNAL DIP)")
    elif r["signal"] < C.WEAK_LINE_HINT:
        L.label(disp, 4, 40, "WEAK LINE / TRY BLUE LIGHT")
    elif state == "NO LIQUID":
        L.label(disp, 4, 40, "NO MENISCUS - CHECK BACKLIGHT")
    elif C.EMPTY_AS_ADD and aligned and r["liq_signal"] <= 0:
        L.label(disp, 4, 40, "EMPTY / NO MENISCUS YET")

    # 4) 刷底图（运行时偶发失败不立刻退出）
    try:
        lcd.display(disp)
        display_fail = 0
    except Exception as e:
        display_fail += 1
        print("[lcd] display failed (%d/3) -> %s" % (display_fail, e))
        if display_fail >= 3:
            print("[lcd] 3 consecutive failures, stopped")
            break

    # 5) LCD 层彩色叠加（必须在刷屏之后，否则会被底图覆盖）
    L.overlay(choose_line_color(state), CY, 3)
    if aligned and r["y_m"] is not None and C.SHOW_LIQ_MARK:
        L.overlay(C.LCD_YELLOW if isinstance(L.FILL_COLORS[0], int)
                  else (255, 220, 0), int(r["y_m"]), 2)
    if green_ok:
        L.big_text("YES")

    frame += 1
    if frame <= C.PRINT_WARMUP or frame % C.PRINT_EVERY == 0:
        dt = time.ticks_diff(time.ticks_ms(), clock_start)
        print("f=%d err=%+.2f delta=%s state=%s sig=%.1f liq=%.1f floor=%.1f "
              "lock=%s hold=%s peaks=%d aligned=%s fps=%.1f"
              % (frame, smooth_err, dtxt, state, r["signal"],
                 r["liq_signal"], r["floor"],
                 "Y" if r["locked"] else "N", "Y" if r["held"] else "N",
                 len(r["items"]), aligned,
                 1000.0 * frame / max(dt, 1)))
