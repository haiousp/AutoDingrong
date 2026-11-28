# -*- coding: utf-8 -*-
"""
k210/08_color_probe.py -- 彩色通道探测 / 彩色 LCD 预览（单文件零依赖）

用途（2026-11-08 现场定案后的下一步）：
  1. sensor 保持 RGB565，LCD 直接显示彩色画面，不再 to_grayscale()
  2. 自适应探测板上 get_statistics() 实际提供哪些通道均值
     (LAB 的 l_mean/a_mean/b_mean)

  官方文档依据（2026-11-08 查证，不再靠猜）：
  * Sipeed MaixPy image API（wiki.sipeed.com/.../image/image.html）：
    「灰度统计数据有一个通道；RGB565 有三个通道，使用 l_/a_/b_ 方法」
    且明确签名是 statistics.l_mean() / a_mean() / b_mean()，即 **方法要加括号**；
    也可用索引 s[0] / s[8] / s[16]。
  * OpenMV omv.image 文档：RGB565 statistics 有 LAB 三通道，
    l_mean() / a_mean() / b_mean() 为方法；旧版 v5 为 attrtuple 属性。
  * CanMV 官方 automatic_rgb565_color_tracking 示例用
    img.get_histogram(roi=r).get_percentile(...).l_value()/a_value()/b_value()
    -> 该固件确实具备 RGB565 彩色/LAB 通道能力。
  * get_pixel(x, y)：Sipeed 文档称 RGB565 返回 RGB888 元组 (r,g,b)；
    OpenMV v4.6 称默认返回 RGB565 整数、get_pixel(x,y,True) 返回元组。
    本脚本两种都兼容。
  3. 只扫「刻线上方」那段（现场确认：真液面在刻线上方且很淡；
     刻线下方那团对称亮弧是瓶壁/底部液体固定反光，不采）
  4. 逐通道算垂直梯度，自动找出最强跃变位置并排序，推荐最适合
     找液面 / 找刻线的通道
  5. LCD 上用黄线标出最强峰，加水时看它跟不跟着动，直接验证
     那是不是真液面

用法：CanMV IDE 打开本文件点运行即可，不需要上传任何其他文件。
把串口开头打印的 channels: / 逐行表格 / [rank] 那几段贴回来即可定案。

本文件只做探测与验证，不改状态机、不控制泵、不发 UART 图传。
确认通道有效后，再基于它把 05 改造成完整彩色定容版。
"""

import time
import sensor
import lcd

# ---------------- 配置区（现场只改这里） ----------------
VFLIP = True            # 沿用 03/05 实板验证值
HMIRROR = True
AUTO_WB = False         # 关自动白平衡，色度读数才稳；画面偏色严重再改 True
AUTO_EXPOSURE = True    # 别关：之前固定曝光实测全黑
AUTO_GAIN = True

SAMPLE_X = 120          # 取样窗左边界，沿用 05 的 x=120 w=80
SAMPLE_W = 80
SCAN_UP = 80            # 从刻线往上扫多少像素
SCAN_GAP = 4            # 扫到 CY-4 为止，避开刻线本身
STEP = 4                # 每 4 行采一次 -> 约 20 个点
SCAN_EVERY = 20         # 每 20 帧做一次通道扫描（逐行统计较慢）
FULL_EVERY = 5          # 每 5 次扫描打印一次完整表格，其余只打一行摘要
SHOW_MARK = True        # LCD 上画参考线/峰线

# RGB565 整数颜色（03/05 实板验证：画图用 int，不用 tuple）
C_RED = 0xF800
C_GREEN = 0x07E0
C_YELLOW = 0xFFE0
C_CYAN = 0x07FF
C_WHITE = 0xFFFF
C_BLACK = 0x0000

CHANNEL_CANDIDATES = (
    "l_mean", "a_mean", "b_mean",      # LAB：a/b 是色度，免疫中性灰
    "r_mean", "g_mean", "b_mean",      # RGB（b_mean 与 LAB 同名，取到即用）
    "mean",                            # 退化：只有灰度均值
)

# ---------------- 全局 ----------------
W = 320
H = 240
CY = 120
LCD_W = 320
LCD_H = 240
HAS_FILL = False
HAS_STR = False
FILL_C = C_RED
STR_FG = C_GREEN
STR_BG = C_BLACK
DISPLAY_MODE = "unknown"
CHANNELS = []
PIXEL_MODE = False
PIXEL_FMT = "unknown"
SCAN_Y0 = 40
SCAN_Y1 = 116
YS = []
FRAME = 0
SCAN_COUNT = 0
BEST = None


def rgb565(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


def probe_lcd():
    """探测 LCD 层画图接口与颜色格式；失败不中断，只是不叠加。"""
    global LCD_W, LCD_H, HAS_FILL, HAS_STR, FILL_C, STR_FG, STR_BG
    try:
        lcd.init()
    except Exception:
        try:
            lcd.init(freq=15000000)
        except Exception as e:
            print("[lcd] init failed -> %s" % e)
            return
    try:
        LCD_W = lcd.width() or 320
        LCD_H = lcd.height() or 240
    except Exception:
        pass
    for tag, col in (("rgb565-int", C_RED), ("rgb-tuple", (255, 0, 0))):
        try:
            lcd.fill_rectangle(0, 0, 2, 2, col)
            FILL_C = col
            HAS_FILL = True
            print("[lcd] fill_rectangle OK (%s)" % tag)
            break
        except Exception as e:
            print("[lcd] fill_rectangle %s failed -> %s" % (tag, e))
    fg_int = C_GREEN
    bg_int = C_BLACK
    fg_tup = (0, 255, 0)
    bg_tup = (0, 0, 0)
    for tag, fg, bg in (("rgb565-int", fg_int, bg_int),
                        ("rgb-tuple", fg_tup, bg_tup)):
        try:
            lcd.draw_string(2, 2, " ", fg, bg)
            STR_FG, STR_BG = fg, bg
            HAS_STR = True
            print("[lcd] draw_string OK (%s)" % tag)
            break
        except Exception as e:
            print("[lcd] draw_string %s failed -> %s" % (tag, e))
    print("[lcd] %dx%d fill_rect=%s draw_string=%s"
          % (LCD_W, LCD_H, HAS_FILL, HAS_STR))


def apply_mirror():
    for name, val in (("set_vflip", VFLIP), ("set_hmirror", HMIRROR)):
        fn = getattr(sensor, name, None)
        if fn is None:
            print("[sensor] %s missing, skipped" % name)
            continue
        for arg in (val, 1 if val else 0):
            try:
                fn(arg)
                break
            except Exception:
                pass
    print("[sensor] VFLIP=%s HMIRROR=%s" % (VFLIP, HMIRROR))


def probe_display():
    """优先彩色直出；不行再退回 05 已验证的 rgb565_to_gray 路径。"""
    global DISPLAY_MODE
    try:
        sensor.set_pixformat(sensor.RGB565)
        sensor.skip_frames(time=300)
        t = sensor.snapshot()
        lcd.display(t)
        DISPLAY_MODE = "rgb565_direct"
        print("[display] A OK -> mode=rgb565_direct (COLOR)")
        return
    except Exception as e:
        print("[display] rgb565_direct failed -> %s" % e)
    try:
        t = sensor.snapshot()
        lcd.display(t.to_grayscale())
        DISPLAY_MODE = "rgb565_to_gray"
        print("[display] B OK -> mode=rgb565_to_gray (灰度降级，通道统计仍可用)")
        return
    except Exception as e:
        print("[display] to_grayscale failed -> %s" % e)
    try:
        # 注意：不要把 sensor 切成 GRAYSCALE，否则后面拿不到彩色通道统计
        lcd.display(sensor.snapshot().to_grayscale())
        DISPLAY_MODE = "gray_only_view"
        print("[display] C OK -> mode=gray_only_view (仅显示是灰度，统计仍是 RGB565)")
    except Exception as e:
        print("[display] all failed -> %s" % e)
        DISPLAY_MODE = "none"


def init():
    global W, H, CY, SCAN_Y0, SCAN_Y1, YS
    print("==== color probe v1 ====")
    probe_lcd()
    sensor.reset()
    sensor.set_pixformat(sensor.RGB565)
    sensor.set_framesize(sensor.QVGA)
    try:
        sensor.set_auto_exposure(AUTO_EXPOSURE)
        sensor.set_auto_gain(AUTO_GAIN)
        sensor.set_auto_whitebal(AUTO_WB)
        print("[sensor] auto_exp=%s auto_gain=%s auto_wb=%s"
              % (AUTO_EXPOSURE, AUTO_GAIN, AUTO_WB))
    except Exception as e:
        print("[sensor] auto settings skipped -> %s" % e)
    apply_mirror()
    probe_display()
    sensor.skip_frames(time=1500)
    img = sensor.snapshot()
    W, H = img.width(), img.height()
    CY = H // 2
    SCAN_Y1 = max(1, CY - SCAN_GAP)
    SCAN_Y0 = max(0, CY - SCAN_UP)
    YS = list(range(SCAN_Y0, SCAN_Y1, STEP))
    print("[cfg] pixformat=RGB565 image=%dx%d center=%d" % (W, H, CY))
    print("[cfg] display=%s sample x=%d w=%d" % (DISPLAY_MODE, SAMPLE_X, SAMPLE_W))
    print("[cfg] scan y=%d..%d step=%d (%d rows), 只扫刻线上方"
          % (SCAN_Y0, SCAN_Y1, STEP, len(YS)))
    print("[hint] 刻线下方那团对称亮弧是固定反光，本脚本不采那段")


def stat_at(img, y):
    """取一行的统计量对象；RGB565 不支持时退回灰度副本。"""
    try:
        return img.get_statistics(roi=(SAMPLE_X, y, SAMPLE_W, 1))
    except Exception as e:
        print("[warn] get_statistics on RGB565 failed -> %s" % e)
        try:
            return img.to_grayscale().get_statistics(
                roi=(SAMPLE_X, y, SAMPLE_W, 1))
        except Exception:
            return None


def unpack_pixel(p):
    """把 get_pixel 返回值解成 (r, g, b)，统一放大到 0..255。"""
    if isinstance(p, (tuple, list)) and len(p) >= 3:
        return float(p[0]), float(p[1]), float(p[2])
    if isinstance(p, int):
        r = (p >> 11) & 0x1F          # RGB565 打包整数：5/6/5
        g = (p >> 5) & 0x3F
        b = p & 0x1F
        return (r * 255.0 / 31.0, g * 255.0 / 63.0, b * 255.0 / 31.0)
    return None


def get_pixel_rgb(img, x, y):
    """官方文档两种形态都试：rgbtuple=True 返回 RGB888 元组，否则 RGB565 整数。"""
    try:
        p = img.get_pixel(x, y, True)
    except Exception:
        try:
            p = img.get_pixel(x, y)
        except Exception:
            return None, None
    return p, unpack_pixel(p)


def probe_pixel(img):
    """确认 get_pixel 是否真能拿到彩色像素。"""
    global PIXEL_FMT
    p, rgb = get_pixel_rgb(img, SAMPLE_X + SAMPLE_W // 2, CY)
    if p is None:
        print("[pixel] get_pixel failed")
        return None
    print("[pixel] get_pixel(...) =", p)
    if rgb is None:
        print("[pixel] 无法解析像素格式，彩色通道不可用")
        return None
    PIXEL_FMT = "tuple" if isinstance(p, (tuple, list)) else "rgb565-int"
    return rgb


def pixel_row(img, y):
    """逐像素手算一行 RGB 均值 + 派生通道，绕过固件的假 LAB。"""
    sums = [0.0, 0.0, 0.0]
    n = 0
    for x in range(SAMPLE_X, SAMPLE_X + SAMPLE_W):
        p, rgb = get_pixel_rgb(img, x, y)
        if rgb is None:
            continue
        for i in range(3):
            sums[i] += rgb[i]
        n += 1
    if n == 0:
        return None
    r = sums[0] / n
    g = sums[1] / n
    b = sums[2] / n
    return {"R": r, "G": g, "B": b,
            "R-B": r - b, "L": (r + g + b) / 3.0}


def read_channels(img, y):
    """统一入口：返回 {通道名: 数值}，两种模式都走这里。"""
    if PIXEL_MODE:
        return pixel_row(img, y)
    s = stat_at(img, y)
    if s is None:
        return None
    out = {}
    for k in CHANNELS:
        out[k] = read_row(s, k)
    return out


def inspect_stat(s):
    """按官方文档逐项核对：这些名字到底是方法还是属性。"""
    print("[stat] ---- 官方 API 形态核对 ----")
    for k in CHANNELS:
        try:
            v = getattr(s, k)
            if callable(v):
                kind = "method()"
                shown = v()
            else:
                kind = "attr"
                shown = v
            print("[stat] %-8s %-9s = %s" % (k, kind, shown))
        except Exception as e:
            print("[stat] %-8s ERR %s" % (k, e))
    for idx in (0, 8, 16):
        try:
            print("[stat] s[%d] = %s" % (idx, s[idx]))
        except Exception as e:
            print("[stat] s[%d] N/A (%s)" % (idx, e))


def detect_channels(img):
    """优先用官方 get_statistics 的 LAB 彩色通道；拿不到才退逐像素。"""
    global CHANNELS, PIXEL_MODE
    s = stat_at(img, CY)
    if s is not None:
        try:
            all_names = [n for n in dir(s)
                         if n == "mean" or n.endswith("_mean")]
            print("[dir] %s" % all_names)
        except Exception:
            print("[dir] dir() unavailable, use hasattr fallback")
            all_names = []
        CHANNELS = []
        for n in CHANNEL_CANDIDATES:
            if n in CHANNELS:
                continue
            if n in all_names or hasattr(s, n):
                CHANNELS.append(n)
        if not CHANNELS:
            CHANNELS = ["mean"]
        print("channels(get_statistics): %s" % CHANNELS)
        inspect_stat(s)
        vals = {}
        for k in CHANNELS:
            vals[k] = read_row(s, k)
        print("[vals] " + " ".join("%s=%.1f" % (k, vals[k]) for k in CHANNELS))
        # 文档：l_mean 本来就镜像 mean，只有 a/b 是真正的色度通道
        base = vals.get("mean", vals[CHANNELS[0]])
        chroma_ok = False
        for k in ("a_mean", "b_mean"):
            if k in vals and abs(vals[k] - base) > 0.5:
                chroma_ok = True
        if chroma_ok:
            print("[ok] get_statistics 的 LAB 色度通道可用（官方写法，速度快）")
            print("[hint] l_mean 与 mean 相同是文档规定的镜像行为，不是故障")
            PIXEL_MODE = False
            return True
        print("[warn] 正确调用后 a/b 仍等于灰度值，再试逐像素 RGB 兜底")
    else:
        print("[warn] get_statistics 不可用，直接试逐像素")
    if probe_pixel(img) is None:
        print("[fatal] 拿不到彩色像素；退路 img.binary() 棕色掩膜 / 蓝色玻璃纸")
        PIXEL_MODE = False
        return True
    PIXEL_MODE = True
    CHANNELS = ["R", "G", "B", "R-B", "L"]
    print("channels(pixel): %s fmt=%s" % (CHANNELS, PIXEL_FMT))
    print("[hint] R-B 是色差：棕色刻线强，黑白反光与亮度变化自动抵消")
    print("[hint] L 等价于灰度曲线，用来对照液面阶跃")
    print("[warn] 逐像素比 get_statistics 慢，画面会掉几帧，不影响取样")
    return True


STAT_INDEX = {"mean": 0, "l_mean": 0, "a_mean": 8, "b_mean": 16}


def read_row(s, key):
    """兼容三种固件形态：方法是方法 / 属性是属性 / 索引可用。

    MaixPy·OpenMV·CanMV 文档里 l_mean/a_mean/b_mean 是「方法」，
    新版 OpenMV 则是 attrtuple「属性」。旧实现直接 float(getattr(...))，
    拿到 bound method 会抛异常并错误地退回灰度 mean，导致四列全同。
    """
    try:
        v = getattr(s, key)
        if callable(v):
            v = v()
        return float(v)
    except Exception:
        pass
    try:
        return float(s[STAT_INDEX.get(key, 0)])
    except Exception:
        pass
    try:
        m = s.mean
        if callable(m):
            m = m()
        return float(m)
    except Exception:
        return 0.0


def analyze(curves):
    """逐通道做 3 点平滑 + 垂直梯度，返回 [(通道, 峰y, 强度, 动态范围)]。"""
    out = []
    for k in CHANNELS:
        c = curves.get(k)
        if not c or len(c) < 5:
            continue
        sm = []
        for i in range(len(c)):
            a = c[max(0, i - 1)]
            b = c[i]
            d = c[min(len(c) - 1, i + 1)]
            sm.append((a + b + d) / 3.0)
        best, best_y = 0.0, YS[0]
        for i in range(1, len(sm) - 1):
            g = abs(sm[i + 1] - sm[i - 1]) / 2.0
            if g > best:
                best, best_y = g, YS[i]
        rng = max(c) - min(c)
        out.append((k, best_y, best, rng))
    try:
        out.sort(key=lambda t: -t[2])
    except Exception:
        pass
    return out


def scan(img, full):
    """扫刻线上方所有行，打印表格并给出通道排名。"""
    curves = {}
    for k in CHANNELS:
        curves[k] = []
    for y in YS:
        row = read_channels(img, y)
        for k in CHANNELS:
            curves[k].append(0.0 if row is None else row.get(k, 0.0))
    rank = analyze(curves)

    if full:
        print("---- 刻线上方逐行通道值（y=%d..%d）----" % (SCAN_Y0, SCAN_Y1))
        print("y     " + "  ".join("%8s" % k for k in CHANNELS))
        for i, y in enumerate(YS):
            print("%-5d " % y + "  ".join("%8.1f" % curves[k][i]
                                          for k in CHANNELS))
        # 刻线附近的色度信号：验证棕色印刷线是否在 a/b 通道变强
        print("---- 刻线附近（验证色差找刻线）----")
        print("y     " + "  ".join("%8s" % k for k in CHANNELS))
        for y in (CY - 6, CY - 2, CY, CY + 2, CY + 6):
            if y < 0 or y >= H:
                continue
            row = read_channels(img, y)
            if row is None:
                continue
            print("%-5d " % y + "  ".join("%8.1f" % row.get(k, 0.0)
                                          for k in CHANNELS))
        print("[rank] " + " | ".join("%d.%s y=%d s=%.2f rng=%.1f"
                                     % (i + 1, r[0], r[1], r[2], r[3])
                                     for i, r in enumerate(rank)))
        if rank:
            print("[best] %s @ y=%d (强度 %.2f) -- 把这几段贴回来"
                  % (rank[0][0], rank[0][1], rank[0][2]))
    else:
        print("[scan] #%d " % SCAN_COUNT +
              " ".join("%s@%d:%.1f" % (r[0], r[1], r[2]) for r in rank))
    return rank[0] if rank else None


def draw_overlay():
    if not HAS_FILL:
        return
    width = min(W, LCD_W)
    try:
        lcd.fill_rectangle(0, SCAN_Y0, width, 1, FILL_C)
        lcd.fill_rectangle(0, SCAN_Y1, width, 1, FILL_C)
        lcd.fill_rectangle(0, CY - 1, width, 2, C_CYAN)
        if SHOW_MARK and BEST is not None:
            lcd.fill_rectangle(0, int(BEST[1]) - 1, width, 2, C_YELLOW)
    except Exception:
        pass
    if HAS_STR:
        try:
            lcd.draw_string(4, 4, "COLOR %s" % DISPLAY_MODE,
                            STR_FG, STR_BG)
            if BEST is not None:
                lcd.draw_string(4, 20, "%s y=%d s=%.1f"
                                % (BEST[0], BEST[1], BEST[2]),
                                STR_FG, STR_BG)
        except Exception:
            pass


def show(img):
    try:
        lcd.display(img)
    except Exception:
        try:
            lcd.display(img.to_grayscale())
        except Exception:
            pass


def main():
    global FRAME, SCAN_COUNT, BEST
    init()
    img = sensor.snapshot()
    if not detect_channels(img):
        return
    print("[hint] 黄线 = 最强梯度/阶跃；加 1cm 水，看 [scan] 里的 y 是否移动")
    print("[hint] 青线 = 刻线参考高度；红线 = 扫描区上下边界")
    print("[hint] 液面通常是水平明暗『阶跃』，不是局部峰；脚本已按梯度找")
    t0 = time.ticks_ms()
    while True:
        img = sensor.snapshot()
        show(img)
        FRAME += 1
        if FRAME == 1 or FRAME % SCAN_EVERY == 0:
            SCAN_COUNT += 1
            full = (SCAN_COUNT == 1) or (SCAN_COUNT % FULL_EVERY == 0)
            BEST = scan(img, full)
            if full:
                dt = (time.ticks_ms() - t0) / 1000.0
                print("[info] t=%.1fs frame=%d scans=%d" %
                      (dt, FRAME, SCAN_COUNT))
        draw_overlay()


try:
    main()
except Exception as e:
    msg = str(e)
    if "interrupt" in msg.lower():
        print("[stop] IDE interrupt, bye (不是程序崩溃)")
    else:
        print("[fatal] %s" % msg)
        try:
            import sys
            sys.print_exception(e)
        except Exception:
            pass
