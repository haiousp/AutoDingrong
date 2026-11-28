"""
vol_lcd.py - 屏幕显示层（板子根目录）

沿用 03_align_lcd.py 已实板验证的三路径显示探测：
  A) RGB565 -> to_grayscale() -> display    <- 亚博板实测走这条
  B) GRAYSCALE 直采 -> display              <- 部分固件报 'isplay'，次选
  C) RGB565 + 低饱和度 -> display           <- 兜底
彩色叠加统一用 RGB565 整数（draw_string 传 RGB tuple 会报
"can't convert tuple to int"）。
"""
import sensor
import lcd
import vol_config as C

W = 320
H = 240
CY = 120
LCD_W = 320
LCD_H = 240
MODE = None
INK = 255
BG_INK = 0
HAS_FILL = False
HAS_STR = False
FILL_COLORS = (C.LCD_RED, C.LCD_GREEN)
STR_COLORS = (C.LCD_GREEN, C.LCD_BLACK)
LENS_STATE = {"on": C.LENS_CORR, "reported": False}


def probe_ink(img, rgb_first=False):
    """探测画图 color 该用 int 还是 RGB tuple。"""
    order = ((255, 255, 255), 255) if rgb_first else (255, (255, 255, 255))
    for ink in order:
        try:
            img.draw_line(0, 0, 1, 0, color=ink)
            return ink
        except Exception:
            continue
    return 255


def probe_lcd():
    """返回 (w, h, has_fill, has_str, fill_colors, str_colors)。"""
    global LCD_W, LCD_H, HAS_FILL, HAS_STR, FILL_COLORS, STR_COLORS
    w, h = 320, 240
    try:
        lcd.init()
    except Exception as e:
        print("[lcd] init() failed -> %s" % e)
        try:
            lcd.init(freq=15000000)
        except Exception as e2:
            print("[lcd] init(freq=) failed too -> %s" % e2)
            return
    try:
        w = lcd.width() or 320
        h = lcd.height() or 240
    except Exception:
        pass
    LCD_W, LCD_H = w, h
    for tag, pair in (("rgb565-int", (C.LCD_RED, C.LCD_GREEN)),
                      ("rgb-tuple", (C.C_RED, C.C_GREEN))):
        try:
            lcd.fill_rectangle(0, 0, 2, 2, pair[0])
            FILL_COLORS = pair
            HAS_FILL = True
            print("[lcd] fill_rectangle OK (%s)" % tag)
            break
        except Exception as e:
            print("[lcd] fill_rectangle %s failed -> %s" % (tag, e))
    for tag, pair in (("rgb565-int", (C.LCD_GREEN, C.LCD_BLACK)),
                      ("rgb-tuple", (C.C_GREEN, (0, 0, 0)))):
        try:
            lcd.draw_string(2, 2, " ", pair[0], pair[1])
            STR_COLORS = pair
            HAS_STR = True
            print("[lcd] draw_string OK (%s)" % tag)
            break
        except Exception as e:
            print("[lcd] draw_string %s failed -> %s" % (tag, e))
    print("[lcd] %dx%d fill_rect=%s draw_string=%s" % (w, h, HAS_FILL, HAS_STR))


def probe_display():
    """依次试三条显示路径，返回 mode；全失败返回 None。"""
    try:
        sensor.set_pixformat(sensor.RGB565)
        sensor.skip_frames(time=300)
        t = sensor.snapshot()
        if hasattr(t, "to_grayscale"):
            lcd.display(t.to_grayscale())
            print("[display] A OK -> mode=rgb565_to_gray")
            return "rgb565_to_gray"
        print("[display] A skipped: no to_grayscale")
    except Exception as e:
        print("[display] A failed -> %s" % e)
    try:
        sensor.set_pixformat(sensor.GRAYSCALE)
        sensor.skip_frames(time=300)
        lcd.display(sensor.snapshot())
        print("[display] B OK -> mode=gray_direct")
        return "gray_direct"
    except Exception as e:
        print("[display] B failed -> %s" % e)
    try:
        sensor.set_pixformat(sensor.RGB565)
        try:
            sensor.set_saturation(-2)
        except Exception:
            pass
        sensor.skip_frames(time=300)
        lcd.display(sensor.snapshot())
        print("[display] C OK -> mode=rgb565_lowsat")
        return "rgb565_lowsat"
    except Exception as e:
        print("[display] C failed -> %s" % e)
    return None


def apply_mirror():
    """设置镜头镜像；不同固件参数可能是 bool 或 0/1，两种都试。"""
    for name, val in (("set_vflip", C.VFLIP), ("set_hmirror", C.HMIRROR)):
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
    print("[sensor] VFLIP=%s HMIRROR=%s" % (C.VFLIP, C.HMIRROR))


def init():
    """完成 LCD / sensor / 镜像 / 显示路径的全部初始化，设置模块级全局。"""
    global W, H, CY, MODE, INK, BG_INK
    print("==== volumetric LCD v3.1 ====")
    probe_lcd()
    sensor.reset()
    sensor.set_framesize(sensor.QVGA)
    try:
        sensor.set_auto_gain(True)
        sensor.set_auto_whitebal(True)
        sensor.set_auto_exposure(True)
    except Exception as e:
        print("[sensor] auto settings skipped -> %s" % e)
    apply_mirror()
    MODE = probe_display()
    if MODE is None:
        raise Exception("all 3 display paths failed, paste [display] lines")
    sensor.skip_frames(time=1500)
    a0, d0 = prepare(sensor.snapshot())
    W, H = d0.width(), d0.height()
    CY = H // 2
    INK = probe_ink(d0, rgb_first=(MODE == "rgb565_lowsat"))
    BG_INK = 0 if isinstance(INK, int) else (0, 0, 0)
    print("[cfg] display=%s ink=%s bg=%s" % (MODE, INK, BG_INK))
    print("[cfg] image=%dx%d center=%d sample x=%d w=%d tol=%d"
          % (W, H, CY, C.AX, C.AW, C.TOL_PX))
    print("[cfg] liquid: DELTA_SIGN=%d ADD_SLOW_PX=%d MEN_CURVE_PX=%.1f"
          % (C.DELTA_SIGN, C.ADD_SLOW_PX, C.MEN_CURVE_PX))
    print("[cfg] strong printed mark: floor>=%.1f weak<%.1f liq>=%.1f"
          % (C.MIN_STRENGTH, C.WEAK_LINE_HINT, C.MIN_LIQ_STRENGTH))
    print("[hint] delta>0 = liquid below mark -> ADD; add water, delta must decrease")
    print("[hint] if delta increases while adding, set DELTA_SIGN=+1 in the config section")
    print("[hint] empty flask shows ADD/EMPTY; set EMPTY_AS_ADD=False for NO LIQUID")
    print("[hint] brown mark has low luma contrast; blue light or blue filter boosts sig")
    print("[hint] signal dips are held for %d frames (hold=Y in serial)" % C.LOST_HOLD_FRAMES)
    if abs(LCD_H - H) > 4:
        print("[warn] LCD height %d != image height %d, line drawn at %d"
              % (LCD_H, H, CY))
    return CY


def prepare(raw):
    """返回 (algo, disp)：algo 用于行曲线，disp 用于叠加与显示。"""
    if MODE == "gray_direct":
        return raw, raw
    if MODE == "rgb565_to_gray":
        g = raw.to_grayscale()
        return g, g
    try:
        g = raw.to_grayscale(copy=True)
    except Exception:
        g = raw.to_grayscale()
        return g, g
    return g, raw


def apply_lens_corr(algo, disp):
    """可选几何校正；任何异常自动关闭并降级，不中断。"""
    if not LENS_STATE["on"]:
        return algo, disp
    try:
        if not hasattr(algo, "lens_corr"):
            print("[lens] no img.lens_corr -> disabled")
            LENS_STATE["on"] = False
            return algo, disp
        a2 = algo.lens_corr(strength=C.LENS_STRENGTH, zoom=C.LENS_ZOOM) or algo
        d2 = a2 if disp is algo else (
            disp.lens_corr(strength=C.LENS_STRENGTH, zoom=C.LENS_ZOOM) or disp)
        if not LENS_STATE["reported"]:
            print("[lens] lens_corr active")
            LENS_STATE["reported"] = True
        return a2, d2
    except Exception as e:
        print("[lens] failed -> %s, disabled" % e)
        LENS_STATE["on"] = False
        return algo, disp


def draw_hline(img, y, thickness, ink=None):
    fg = INK if ink is None else ink
    try:
        img.draw_line(0, y, img.width() - 1, y, color=fg, thickness=thickness)
    except Exception:
        pass


def label(img, x, y, text, ink=None):
    """黑底白字小标签。"""
    fg = INK if ink is None else ink
    try:
        img.draw_rectangle(x - 2, y - 2, len(text) * 8 + 6, 14,
                           color=BG_INK, thickness=1, fill=True)
        img.draw_string(x, y, text, color=fg, scale=1)
    except Exception:
        pass


def label_big(img, x, y, text):
    """状态大字：优先 scale=2，固件不支持时回退 scale=1。"""
    try:
        w = len(text) * 16 + 8
        img.draw_rectangle(x - 3, y - 3, w, 22,
                           color=BG_INK, thickness=1, fill=True)
        try:
            img.draw_string(x, y, text, color=INK, scale=2)
        except Exception:
            img.draw_string(x, y, text, color=INK, scale=1)
    except Exception:
        pass


def draw_arrow(img, cx, cy, up):
    """白色上下箭头；draw_arrow 不可用时用三条线段兜底。"""
    try:
        if up:
            img.draw_arrow(cx, cy + 24, cx, cy, color=INK, size=12, thickness=3)
        else:
            img.draw_arrow(cx, cy - 24, cx, cy, color=INK, size=12, thickness=3)
        return
    except Exception:
        pass
    try:
        s = 1 if up else -1
        img.draw_line(cx, cy + s * 24, cx, cy, color=INK, thickness=3)
        img.draw_line(cx - 10, cy + s * 10, cx, cy, color=INK, thickness=3)
        img.draw_line(cx + 10, cy + s * 10, cx, cy, color=INK, thickness=3)
    except Exception:
        pass


def overlay(color, y, thickness):
    """刷屏之后在 LCD 层叠加彩色横线（红/绿/黄）。"""
    if not HAS_FILL:
        return False
    try:
        lcd.fill_rectangle(0, int(y) - 1, min(W, LCD_W), thickness,
                           color)
        return True
    except Exception:
        return False


def big_text(text):
    """LCD 层显示大字（draw_string 可用时）。"""
    if not HAS_STR:
        return False
    try:
        lcd.draw_string(W // 2 - 30, CY - 34, text,
                        STR_COLORS[0], STR_COLORS[1])
        return True
    except Exception:
        return False
