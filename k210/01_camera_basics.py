"""
01_camera_basics.py - 视觉地基自检（不需要容量瓶、不需要靶标、不需要 STM32）

跑这个脚本只需要：K210 板 + 摄像头 + 任意静态场景（一张白纸/桌面即可）。

它会回答四个基础问题：
  1. 摄像头能不能稳定出灰度图，帧率多少
  2. 行均值曲线走的是哪个后端（get_statistics / copy / 逐像素）
  3. 镜头对焦是否到位（用行曲线锐度打分，转镜头时让这个数最大）
  4. 固定曝光后，静止场景的峰位抖动和亮度漂移有多大

用法：MaixPy IDE 连接开发板 -> 打开本文件 -> 运行 -> 保存终端输出。
"""
import time
import sensor

try:
    import vision_core as V
    from config import BASICS, PINS
except ImportError as e:
    print("缺少依赖模块：%s" % e)
    print("IDE 点「运行」只发送当前脚本，不会自动上传 import 的本地 .py。")
    print("请把 config.py 和 vision_core.py 上传到板子【根目录】（不是 k210/ 子目录），")
    print("用 uos.listdir('/') 确认能看到这两个文件；")
    print("或者先运行 01_standalone.py（单文件零依赖版）完成成像自检。")
    raise

cfg = V.CFG


def section(t):
    print("\n==== %s ====" % t)


def open_dump_uart():
    """可选：把行曲线以 CSV 送到串口，PC 端用串口助手存成 .csv 画图。"""
    if not BASICS["dump_to_uart"]:
        return None
    from fpioa_manager import fm
    from machine import UART
    try:
        fm.register(PINS["tx"], fm.fpioa.UART1_TX, force=True)
        fm.register(PINS["rx"], fm.fpioa.UART1_RX, force=True)
    except TypeError:
        fm.register(PINS["tx"], fm.fpioa.UART1_TX, forceTrue=True)
        fm.register(PINS["rx"], fm.fpioa.UART1_RX, forceTrue=True)
    return UART(UART.UART1, PINS["baud"], 8, 0, 0, timeout=50, read_buf_len=4096)


def mid_band():
    x0, y0, w, h = cfg["roi"]
    bw = max(4, w // 5)
    bx = x0 + w // 2 - bw // 2
    return bx, bw, y0, y0 + h


def profile(img):
    bx, bw, ya, yb = mid_band()
    return V.row_profile(img, bx, bw, ya, yb)


def sharpness(p):
    """相邻行差分能量：线条越锐利，值越大。用于手动调焦。"""
    e = 0.0
    for i in range(1, len(p)):
        d = p[i] - p[i - 1]
        e += d * d
    return e


def dump_profile(p, tag="mid"):
    step = max(1, BASICS["dump_decimate"])
    ya = mid_band()[2]
    lines = []
    for i in range(0, len(p), step):
        lines.append("ROW,%s,%d,%.2f" % (tag, ya + i, p[i]))
    print("\n".join(lines))
    u = open_dump_uart()
    if u:
        u.write(("\n".join(lines) + "\n").encode())


def main():
    section("0. 配置")
    print("ROI        %s" % (cfg["roi"],))
    print("exposure   %s us (固定，自动曝光/增益/白平衡已关)" % cfg["exposure_us"])
    print("dump_uart  %s" % BASICS["dump_to_uart"])

    section("1. 初始化与帧率")
    V.init_sensor(cfg)
    img = None
    t0 = time.ticks_ms()
    for _ in range(BASICS["fps_frames"]):
        img = cam_snapshot()
    dt = time.ticks_diff(time.ticks_ms(), t0)
    fps = 1000.0 * BASICS["fps_frames"] / max(dt, 1)
    print("image      %dx%d" % (img.width(), img.height()))
    print("fps        %.1f   (%d 帧 / %d ms，ticks_ms 实测，不依赖 time.clock)"
          % (fps, BASICS["fps_frames"], dt))

    section("2. 行曲线后端")
    t1 = time.ticks_ms()
    p = profile(img)
    dt_prof = time.ticks_diff(time.ticks_ms(), t1)
    print("backend    %s   (get_statistics 最快；pixel 极慢需换固件/改算子)" % V._backend)
    print("rows       %d   mean=%.1f  min=%.1f  max=%.1f"
          % (len(p), sum(p) / len(p), min(p), max(p)))
    print("cost       row_profile=%d ms；snapshot 约 56ms -> 合计约 %.1f fps"
          % (dt_prof, 1000.0 / max(56 + dt_prof, 1)))
    print("           若合计 <8 fps：缩小 VISION['roi'] 高度，或改成隔行采样")
    d = V.detrend(p, cfg["trend_win"])
    peaks = V.top_peaks(d, cfg["top_k"], cfg["peak_gap"], cfg["min_strength"])
    print("peaks      %s" % [(int(i), round(v, 1)) for i, v in peaks])
    print("sharpness  %.0f   <- 转动镜头，让这个数尽量大（对焦评价）"
          % sharpness(p))

    section("3. 行曲线数值（可复制到 PC 画折线图）")
    dump_profile(p)

    section("4. 静止场景稳定性")
    pos, bri, diffs = [], [], []
    base = None
    for _ in range(BASICS["stability_frames"]):
        im = cam_snapshot()
        q = profile(im)
        if base is None:
            base = q
        sq = [q[i] - base[i] for i in range(len(q))]
        diffs.append((sum(v * v for v in sq) / len(sq)) ** 0.5)
        dd = V.detrend(q, cfg["trend_win"])
        pk = V.top_peaks(dd, cfg["top_k"], cfg["peak_gap"], cfg["min_strength"])
        pos.append(pk[0][0] if pk else -1)
        bri.append(sum(q) / len(q))
    valid = [v for v in pos if v >= 0]
    spread = (max(valid) - min(valid)) if valid else -1
    drift = max(bri) - min(bri)
    print("profile RMS diff = %.2f 灰阶  (应 <3，不依赖峰选取)" % max(diffs))
    print("brightness drift = %.2f 灰阶  (自动模式必须 <2)" % drift)
    print("peak_row spread = %d px  [仅参考] 任意场景多峰竞争时会跳，靶标阶段用 02 测"
          % spread)
    if not valid:
        print("peak_row   未检出峰：场景太均匀，放一张有横线的纸再试")

    section("5. 结论 / 下一步")
    print("当前为 auto 曝光 + 自动增益模式（固定曝光各档实测全黑，见 README §0.8）。")
    print("黑白画面正常（GRAYSCALE）；mean 目标 50~180，看 ROI 内均匀性而非全图四角。")
    print("*** 稳定性门槛：brightness drift <2 灰阶 且 profile RMS diff <3 ***")
    print("若 drift 大 -> 加遮光罩 / 固定面光源，挡住环境光变化；仍不稳再考虑切 fixed 模式")
    print("若 mean 偏低或光照不匀 -> 加稳定补光 + 漫射板，不要只靠加大曝光")
    print("若 fps 明显偏低或 backend=pixel -> 先解决 00_check_board.py 里的 API 问题")
    print("若 peak_row spread 大 -> 固定相机/光源，排除振动")
    print("下一步：打印 tools/print_target.svg（A4 100%比例），运行 02_target_test.py")


def cam_snapshot():
    return sensor.snapshot()


main()
