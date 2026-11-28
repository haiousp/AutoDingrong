"""
03_align_lcd.py - 屏幕对线助手（单文件、零本地依赖，点运行即可）

用途：LCD 实时显示灰度画面，屏幕中央画一条参考横线。上下移动相机（或滑台），
      让容量瓶/锥形瓶刻度线落在这条线上；程序实时判断对齐状态并给出方向箭头。

显示规则：
  * 未对齐：横线为红色，按需要移动的相机方向显示向上 / 向下箭头
  * 对齐  ：横线变绿，屏幕显示 YES
  * 检测到「两条曲线」（环形刻线前后壁双影 / 俯仰视差）：提示 2 LINES 并保持未对齐

方向约定（用户原话有笔误，按物理含义解读）：
  刻线在参考线上方 (err < -TOL) -> 相机偏低，需要相机上移 -> 向上箭头
  刻线在参考线下方 (err >  TOL) -> 相机偏高，需要相机下移 -> 向下箭头
  实际装反了把 ARROW_INVERT 改成 True 即可，不用改别的。

镜头镜像：
  VFLIP=True  = 上下翻转（竖直镜像，摄像头倒装/画面上下颠倒时用）
  HMIRROR=True = 左右翻转（水平镜像），两个都开 = 画面旋转 180 度
  注意只有 VFLIP 会翻转图像 y 轴、可能影响箭头方向；HMIRROR 只翻 x 轴，
  不影响上下判定。若屏幕箭头与实际该移动的方向相反，改 ARROW_INVERT=True。

双线检测 v2（精度改进）：
  小去趋势窗口 + 小峰间距 + 亚像素插值 + 左右带交叉验证 + 分离量量化。
  详见下方 signed_peaks / subpixel / confirm_double 与常量注释。

镜头畸变适配 v5（本次实拍）：
  摄像头有明显桶形畸变（矩形边向外鼓）+ 四角亮斑/暗角。畸变是径向的，
  画面中心几乎为零，而对齐目标正是把刻线放到中心，所以对最终对齐精度
  影响有限；但弧线弯曲会让左右带测到的 y 与中央带不一致，容易干扰双线
  交叉验证。对策：三带一致性容差随离中心距离自适应放宽，局部窗口加大，
  并可选启用 img.lens_corr(strength=1.8, zoom=1.0) 做几何校正
  （默认关闭：会额外分配图像缓冲、明显掉帧）。
  注意：sensor.set_lens_correction 在自检里存在但签名未确认，暂不调用。

实物容量瓶适配 v4（本次）：
  实拍 1000mL A 级瓶的刻度线是玻璃蚀刻圈，白背景 + 正面漫射光下只是一条
  极淡灰线（灰度差可能仅 2~8），而瓶颈两侧的深色玻璃壁反而更显眼。
  对策：采样区左右内缩避开瓶壁、阈值降到 3 并按噪声自适应、行曲线跨帧
  指数平滑降噪、主峰过弱时屏幕提示改用侧光。双影分离量常 <4px，本来就
  不会触发 veto；双重影像不再作为主要对齐依据，主判据仍是刻线峰是否居中。

灰度画面 + 彩色横线的实现（v2：多路径自动探测）：
  实测亚博 CanMV 固件对「sensor 直采 GRAYSCALE -> lcd.display」会报
  "'module' object has no attribute 'isplay'"，因此启动时依次探测：
    A) RGB565 采集 + to_grayscale() + display   <- 官方例程验证过的灰度路径
    B) GRAYSCALE 直采 + display                  <- 部分固件可用
    C) RGB565 采集 + 低饱和度 + display          <- 近似灰度的兜底
  选中哪条会打印 [display] mode=...，三条都失败才退出。
  彩色横线用 LCD 层 lcd.fill_rectangle 在刷屏后叠加；颜色统一用 RGB565 整数
  （实测 lcd.draw_string 不接受 RGB tuple，会报 can't convert tuple to int）。

调参：ROI_X / ROI_W / TOL_PX / MIN_STRENGTH / DOUBLE_* 都在下面常量区。
"""
import time
import sensor
import lcd
try:
    import image
except Exception:
    image = None

# ---------------- 参数 ----------------
VFLIP = True          # 上下翻转（竖直镜像）
HMIRROR = True        # 左右翻转（水平镜像）—— 两个都开相当于画面旋转 180 度
ROI_X = 96            # 中央列带起点，与 config.VISION 的 ROI 一致
ROI_W = 128           # 中央列带宽度
SKIP_NECK_WALLS = True   # 收窄采样区，避开瓶颈两侧深色玻璃壁（实拍验证）
NECK_MARGIN = 24      # 左右各内缩 px；ROI 128 -> 实际采样 80 px
Y0 = 8                # 行曲线起始行
Y1 = 232              # 行曲线结束行
TREND_WIN = 9         # 去趋势窗口：21 太大会把相近双线糊成一个，改 9
PEAK_GAP = 3          # 峰间最小间隔：8 会吃掉 4~7px 双线的第二个峰，改 3
MIN_STRENGTH = 3.0    # 6.0 -> 3.0：蚀刻刻线对比度极低，阈值必须降下来
ADAPTIVE_FLOOR = True    # 按行曲线噪声(MAD)自适应峰阈值，弱线下更稳
PROFILE_EMA = 0.45    # 行曲线跨帧指数平滑降噪；0 = 关闭
WEAK_LINE_HINT = 6.0  # 主峰强度低于此值显示 WEAK LINE / USE SIDE LIGHT
TOL_PX = 3            # 对齐容差（像素）
DOUBLE_MIN_GAP = 3    # 可分辨的最小双线间距（亚像素）
DOUBLE_MAX_GAP = 30   # 超过就当成刻线+液面两个不同物体
DOUBLE_RATIO = 0.30   # 两峰强度比下限（放宽，靠三带交叉验证来去伪）
MERGE_GAP_PX = 4.0    # 分离量 <= 此值视为「已合拢」，允许判对齐
REQUIRE_SINGLE_LINE = True   # 未合拢的双线强制判未对齐
LOCAL_HALF = 8        # 左右带局部验证窗口半宽（行）；6->8 兼顾畸变弧线弯曲
LOCAL_CONSIST = 2.5   # 三带间距一致性基础容差（px）
CURVATURE_COEF = 0.02  # 每远离画面中心 1px，容差增加 0.02px（补偿径向畸变）
LENS_CORR = False     # 桶形畸变校正开关：额外分配图像缓冲、掉帧，默认关
LENS_STRENGTH = 1.8   # img.lens_corr 强度，2.8mm 广角镜头推荐 1.8
LENS_ZOOM = 1.0       # 校正后缩放，1.0 = 不变
ARROW_INVERT = False  # 方向反了就改 True
SMOOTH_ALPHA = 0.4    # 一阶低通系数，抑制箭头抖动
HIST_LEN = 5
PRINT_EVERY = 15      # 稳态时每 N 帧往串口打一次状态
PRINT_WARMUP = 3      # 启动后前 N 帧每帧都打，立刻看到 sig/floor，不用等 15 帧

def rgb565(r, g, b):
    """RGB888 -> RGB565 整数。lcd.draw_string / fill_rectangle 都接受这种形式。"""
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


LCD_RED = rgb565(255, 0, 0)       # 0xF800
LCD_GREEN = rgb565(0, 255, 0)     # 0x07E0
LCD_WHITE = 0xFFFF
LCD_BLACK = 0x0000
C_RED = (255, 0, 0)              # 备用：部分固件的 fill_rectangle 只吃 tuple
C_GREEN = (0, 255, 0)
INK = 255             # 灰度图上的「白色」叠加（运行时按固件探测）
BG_INK = 0            # 与 INK 同类型的「黑色」背景


# ---------------- 算法 ----------------
# 实际采样区：左右内缩，避开瓶颈两侧深色玻璃壁
AX = ROI_X + (NECK_MARGIN if SKIP_NECK_WALLS else 0)
AW = ROI_W - (2 * NECK_MARGIN if SKIP_NECK_WALLS else 0)


def adaptive_floor(d):
    """按行曲线噪声(MAD)自适应峰阈值，弱刻线也能检出又不被噪声淹。

    固定阈值在「刻线灰度差只有 2~8」时要么漏检要么满屏假峰；用中位数
    绝对偏差估计背景噪声，取 max(MIN_STRENGTH, 2.5*noise) 更稳。
    """
    if not ADAPTIVE_FLOOR or not d:
        return MIN_STRENGTH
    s = sorted(d)
    med = s[len(s) // 2]
    dev = sorted([abs(v - med) for v in d])
    noise = 1.4826 * dev[len(dev) // 2]
    return max(MIN_STRENGTH, 2.5 * noise)


LENS_STATE = {"on": LENS_CORR, "reported": False}


def curvature_tol(y):
    """径向畸变随离光轴距离增大，三带一致性容差相应放宽。

    桶形畸变把水平直线弯成弧：离画面中心越远，左右带测到的 y 与中央带
    差得越多。用固定容差会把这种弧线误判/漏判，故按 |y-CY| 线性放宽。
    """
    return LOCAL_CONSIST + CURVATURE_COEF * abs(y - CY)


def apply_lens_corr(algo, disp):
    """可选几何校正。返回 (algo, disp)；任何异常都自动关闭并降级，不中断。"""
    if not LENS_STATE["on"]:
        return algo, disp
    try:
        if not hasattr(algo, "lens_corr"):
            print("[lens] 固件无 img.lens_corr -> 校正关闭")
            LENS_STATE["on"] = False
            return algo, disp
        a2 = algo.lens_corr(strength=LENS_STRENGTH, zoom=LENS_ZOOM) or algo
        d2 = a2 if disp is algo else (disp.lens_corr(
            strength=LENS_STRENGTH, zoom=LENS_ZOOM) or disp)
        if not LENS_STATE["reported"]:
            print("[lens] lens_corr 生效 strength=%.2f zoom=%.2f"
                  % (LENS_STRENGTH, LENS_ZOOM))
            LENS_STATE["reported"] = True
        return a2, d2
    except Exception as e:
        print("[lens] lens_corr 失败 -> %s，已自动关闭" % e)
        LENS_STATE["on"] = False
        return algo, disp


def row_mean(img, x, y, w):
    try:
        return img.get_statistics(roi=(x, y, w, 1)).mean()
    except Exception:
        s = 0
        for i in range(x, x + w):
            s += img.get_pixel(i, y)
        return float(s) / w


def row_profile(img, x, w, y0, y1):
    return [row_mean(img, x, y, w) for y in range(y0, y1)]


def detrend(p, win=21):
    n = len(p)
    half = win // 2
    out = [0.0] * n
    for i in range(n):
        a = i - half if i - half > 0 else 0
        b = i + half + 1 if i + half + 1 < n else n
        out[i] = p[i] - sum(p[a:b]) / (b - a)
    return out


def signed_peaks(d, k=3, gap=3, floor=6.0):
    """返回 (peaks, sd, sign)。

    peaks=[(idx, strength)]，strength 恒正；sd 是按主峰极性翻正后的曲线，
    供亚像素插值用；sign 用于左右带局部验证时保持同极性。
    只看 |d| 会把单条暗线的「去趋势肩部」当成第二条线，故先按最强峰符号翻正。
    """
    if not d:
        return [], [], 1.0
    best = 0
    for i in range(1, len(d)):
        if abs(d[i]) > abs(d[best]):
            best = i
    sign = 1.0 if d[best] > 0 else -1.0
    sd = [sign * v for v in d]
    cand = []
    for i in range(1, len(sd) - 1):
        v = sd[i]
        if v >= sd[i - 1] and v >= sd[i + 1]:
            cand.append((i, v))
    cand.sort(key=lambda t: -t[1])
    out = []
    for i, v in cand:
        if v < floor:
            break
        if all(abs(i - j) >= gap for j, _ in out):
            out.append((i, v))
            if len(out) >= k:
                break
    return out, sd, sign


def subpixel(sd, i):
    """峰值附近 3 点抛物线拟合，返回亚像素索引。"""
    if i <= 0 or i >= len(sd) - 1:
        return float(i)
    a, b, c = sd[i - 1], sd[i], sd[i + 1]
    den = a - 2.0 * b + c
    if abs(den) < 1e-9:
        return float(i)
    off = 0.5 * (a - c) / den
    if off < -1.0 or off > 1.0:
        off = 0.0
    return i + off


def window_peaks(img, x, w, ya, yb, sign):
    """返回窗口内的同极性局部极大 [(亚像素行, 强度), ...]。"""
    if yb - ya < 5:
        return []
    q = row_profile(img, x, w, ya, yb)
    base = (q[0] + q[-1]) / 2.0
    vals = [sign * (v - base) for v in q]
    out = []
    for i in range(1, len(vals) - 1):
        if (vals[i] >= vals[i - 1] and vals[i] >= vals[i + 1]
                and vals[i] >= MIN_STRENGTH * 0.5):
            out.append((ya + subpixel(vals, i), vals[i]))
    return out


def local_peak(img, x, w, center, sign, half=8):
    """取离 center 最近的局部极大，返回 (亚像素行, 强度) 或 None。

    只采样 2*half+1 行，避免为左右带各扫全 224 行把帧率拉垮。
    """
    ya = max(Y0, int(center) - half)
    yb = min(Y1, int(center) + half + 1)
    cands = window_peaks(img, x, w, ya, yb, sign)
    if not cands:
        return None
    return min(cands, key=lambda t: abs(t[0] - center))


def side_pair(img, x, w, ys, sign):
    """在覆盖两个候选峰的窗口里找全部局部极大，给两个 center 各分配一个不同的峰。

    弧线弯曲较大时两个谷会落在同一窗口；若对每个 center 独立取最近峰，
    两个 center 可能都匹配到同一个峰、把间距算成 0，导致真双线漏检。
    """
    lo = max(Y0, int(min(ys[0], ys[1])) - LOCAL_HALF)
    hi = min(Y1, int(max(ys[0], ys[1])) + LOCAL_HALF + 1)
    cands = window_peaks(img, x, w, lo, hi, sign)
    if len(cands) < 2:
        return None
    assigned, used = [], set()
    for c in ys[:2]:
        best = None
        for k, (pos, st) in enumerate(cands):
            if k in used:
                continue
            d = abs(pos - c)
            if best is None or d < best[0]:
                best = (d, k, pos)
        if best is None:
            return None
        used.add(best[1])
        assigned.append(best[2])
    return abs(assigned[1] - assigned[0])


def confirm_double(img, ys, sign):
    """左右窄带交叉验证双线，返回三带平均间距(px) 或 None。

    至少一条侧带要在两个预期位置都找到同极性特征，且间距与中央带一致；
    这样单带噪声、宽线肩部、只在局部出现的伪峰都不会被当成第二条线。
    """
    bw = max(4, AW // 5)
    bands = (AX + AW // 5 - bw // 2,
             AX + 4 * AW // 5 - bw // 2)
    g0 = abs(ys[1] - ys[0])
    limit = curvature_tol((ys[0] + ys[1]) / 2.0)
    gaps = []
    for bx in bands:
        g = side_pair(img, bx, bw, ys, sign)
        if g is not None and abs(g - g0) <= limit:
            gaps.append(g)
    if not gaps:
        return None
    vals = [g0] + gaps
    return sum(vals) / len(vals)


def pick_primary(img, ys, sign):
    """双线未通过交叉验证时，用左右带投票选出真正的刻线峰。

    中央带可能因噪声/肩部出现两个峰，此时不能盲取 ys[0]（它未必是真线）；
    哪一侧带能在该位置找到同极性特征，哪个峰就是真的。
    """
    bw = max(4, AW // 5)
    bands = (AX + AW // 5 - bw // 2,
             AX + 4 * AW // 5 - bw // 2)
    scores = []
    for c in ys[:2]:
        s = 0
        for bx in bands:
            r = local_peak(img, bx, bw, c, sign)
            if r is not None and abs(r[0] - c) <= curvature_tol(c):
                s += 1
        scores.append(s)
    return ys[0] if scores[0] >= scores[1] else ys[1]


def median(v):
    s = sorted(v)
    return s[len(s) // 2]


def probe_ink(img, rgb_first=False):
    """探测画图 color 该用 int 还是 RGB tuple，固定下来给所有叠加用。

    GRAYSCALE 图优先 int(255)；RGB565 图优先 tuple，否则 int 255 会被当成
    RGB565 的颜色值（偏蓝）而不是白色。
    """
    order = ((255, 255, 255), 255) if rgb_first else (255, (255, 255, 255))
    for ink in order:
        try:
            img.draw_line(0, 0, 1, 0, color=ink)
            return ink
        except Exception:
            continue
    return 255


# ---------------- 绘制 ----------------
def draw_arrow(img, cx, cy, up, ink):
    """在灰度图上画白色箭头；draw_arrow 不可用时用三条线段兜底。"""
    try:
        if up:
            img.draw_arrow(cx, cy + 24, cx, cy, color=ink, size=12, thickness=3)
        else:
            img.draw_arrow(cx, cy - 24, cx, cy, color=ink, size=12, thickness=3)
        return
    except Exception:
        pass
    try:
        if up:
            img.draw_line(cx, cy + 24, cx, cy, color=ink, thickness=3)
            img.draw_line(cx - 10, cy + 10, cx, cy, color=ink, thickness=3)
            img.draw_line(cx + 10, cy + 10, cx, cy, color=ink, thickness=3)
        else:
            img.draw_line(cx, cy - 24, cx, cy, color=ink, thickness=3)
            img.draw_line(cx - 10, cy - 10, cx, cy, color=ink, thickness=3)
            img.draw_line(cx + 10, cy - 10, cx, cy, color=ink, thickness=3)
    except Exception:
        pass


def label(img, x, y, text, ink=None):
    """黑底白字，保证在亮背景上也读得清。"""
    fg = INK if ink is None else ink
    bg = BG_INK
    try:
        img.draw_rectangle(x - 2, y - 2, len(text) * 8 + 6, 14,
                           color=bg, thickness=1, fill=True)
        img.draw_string(x, y, text, color=fg, scale=1)
    except Exception:
        pass


def draw_hline(img, y, thickness, ink):
    try:
        img.draw_line(0, y, img.width() - 1, y, color=ink, thickness=thickness)
    except Exception:
        pass


# ---------------- LCD 能力探测 ----------------
def probe_lcd():
    """返回 (w, h, has_fill, has_str, FILL_COLORS, STR_COLORS)。

    实测：fill_rectangle 吃 RGB565 整数或 RGB tuple 都行，
    但 draw_string 只吃 RGB565 整数（传 tuple 会报 can't convert tuple to int）。
    所以两种形式都探测，把验证可用的那组颜色留到主循环用。
    """
    w, h = 320, 240
    has_fill, has_str = False, False
    fill_colors = (LCD_RED, LCD_GREEN)
    str_colors = (LCD_GREEN, LCD_BLACK)
    try:
        lcd.init()
    except Exception as e:
        print("[lcd] init() 失败 -> %s" % e)
        try:
            lcd.init(freq=15000000)
        except Exception as e2:
            print("[lcd] init(freq=) 也失败 -> %s" % e2)
            return w, h, False, False, fill_colors, str_colors
    try:
        w = lcd.width() or 320
        h = lcd.height() or 240
    except Exception:
        pass
    for label, pair in (("rgb565-int", (LCD_RED, LCD_GREEN)),
                        ("rgb-tuple", (C_RED, C_GREEN))):
        try:
            lcd.fill_rectangle(0, 0, 2, 2, pair[0])
            fill_colors = pair
            has_fill = True
            print("[lcd] fill_rectangle OK (%s)" % label)
            break
        except Exception as e:
            print("[lcd] fill_rectangle %s 失败 -> %s" % (label, e))
    for label, pair in (("rgb565-int", (LCD_GREEN, LCD_BLACK)),
                        ("rgb-tuple", (C_GREEN, (0, 0, 0)))):
        try:
            lcd.draw_string(2, 2, " ", pair[0], pair[1])
            str_colors = pair
            has_str = True
            print("[lcd] draw_string OK (%s)" % label)
            break
        except Exception as e:
            print("[lcd] draw_string %s 失败 -> %s" % (label, e))
    print("[lcd] %dx%d  fill_rect=%s draw_string=%s" % (w, h, has_fill, has_str))
    return w, h, has_fill, has_str, fill_colors, str_colors


def probe_display():
    """依次试三条显示路径，返回 mode；三条都失败返回 None。

    A) RGB565 -> to_grayscale() -> display   （官方例程验证过的灰度路径，优先）
    B) GRAYSCALE 直采 -> display            （亚博固件实测报 'isplay'，留作次选）
    C) RGB565 + 低饱和度 -> display         （近似灰度兜底，lcd.display 必然可用）
    """
    try:
        sensor.set_pixformat(sensor.RGB565)
        sensor.skip_frames(time=300)
        t = sensor.snapshot()
        if hasattr(t, "to_grayscale"):
            g = t.to_grayscale()
            lcd.display(g)
            print("[display] A OK  -> mode=rgb565_to_gray (真灰度)")
            return "rgb565_to_gray"
        print("[display] A 跳过：image 无 to_grayscale")
    except Exception as e:
        print("[display] A 失败 -> %s" % e)
    try:
        sensor.set_pixformat(sensor.GRAYSCALE)
        sensor.skip_frames(time=300)
        t = sensor.snapshot()
        lcd.display(t)
        print("[display] B OK  -> mode=gray_direct (真灰度)")
        return "gray_direct"
    except Exception as e:
        print("[display] B 失败 -> %s" % e)
    try:
        sensor.set_pixformat(sensor.RGB565)
        try:
            sensor.set_saturation(-2)   # 饱和度拉到最低，画面接近灰度
        except Exception:
            pass
        sensor.skip_frames(time=300)
        t = sensor.snapshot()
        lcd.display(t)
        print("[display] C OK  -> mode=rgb565_lowsat (近似灰度兜底)")
        return "rgb565_lowsat"
    except Exception as e:
        print("[display] C 失败 -> %s" % e)
    return None


def apply_mirror():
    """设置镜头镜像。不同固件参数可能是 bool 或 0/1，两种都试；失败只降级不中断。"""
    for name, val in (("set_vflip", VFLIP), ("set_hmirror", HMIRROR)):
        fn = getattr(sensor, name, None)
        if fn is None:
            print("[sensor] %s 不存在，跳过" % name)
            continue
        ok = False
        for arg in (val, 1 if val else 0):
            try:
                fn(arg)
                ok = True
                break
            except Exception:
                pass
        if not ok:
            print("[sensor] %s 设置失败，忽略" % name)
    print("[sensor] VFLIP=%s  HMIRROR=%s  (箭头方向不对就改 ARROW_INVERT)"
          % (VFLIP, HMIRROR))


# ---------------- 主程序 ----------------
print("==== 屏幕对线助手 ====")
LCD_W, LCD_H, HAS_FILL, HAS_STR, FILL_COLORS, STR_COLORS = probe_lcd()

sensor.reset()
sensor.set_framesize(sensor.QVGA)
try:
    sensor.set_auto_gain(True)
    sensor.set_auto_whitebal(True)
    sensor.set_auto_exposure(True)
except Exception as e:
    print("[sensor] 自动曝光/增益设置跳过 -> %s" % e)
apply_mirror()                  # 镜头竖直镜像 / 左右镜像
MODE = probe_display()          # 内部设置 pixformat 并实刷一帧验证
if MODE is None:
    raise Exception("三条显示路径全部失败，请把上面 [display] 输出贴回来")
sensor.skip_frames(time=1500)


def prepare(raw):
    """返回 (algo, disp)：algo 是灰度图用于行曲线，disp 用于叠加与显示。"""
    if MODE == "gray_direct":
        return raw, raw
    if MODE == "rgb565_to_gray":
        g = raw.to_grayscale()      # 原地转灰度，官方例程路径
        return g, g
    try:
        g = raw.to_grayscale(copy=True)   # 副本做算法，原图仍可彩色显示
    except Exception:
        g = raw.to_grayscale()            # 不支持 copy 时原地转，disp 也变灰度
    return g, raw


sample = sensor.snapshot()
a0, d0 = prepare(sample)
W, H = d0.width(), d0.height()
CY = H // 2                     # 屏幕 / 图像共用中心行
INK = probe_ink(d0, rgb_first=(MODE == "rgb565_lowsat"))
BG_INK = 0 if isinstance(INK, int) else (0, 0, 0)
print("[cfg] display=%s ink=%s bg=%s" % (MODE, INK, BG_INK))
print("[cfg] image=%dx%d  center=%d  sample x=%d w=%d (ROI %d/%d, 内缩 %d)  tol=%d"
      % (W, H, CY, AX, AW, ROI_X, ROI_W, NECK_MARGIN, TOL_PX))
print("[cfg] 弱线模式: floor>=%.1f 自适应=%s  EMA=%s"
      % (MIN_STRENGTH, ADAPTIVE_FLOOR, PROFILE_EMA))
print("[cfg] 畸变: lens_corr=%s strength=%.2f  固件方法=%s  三带容差=%.1f+%.3f*|y-CY|"
      % (LENS_CORR, LENS_STRENGTH,
         "有" if hasattr(d0, "lens_corr") else "无",
         LOCAL_CONSIST, CURVATURE_COEF))
if abs(LCD_H - H) > 4:
    print("[warn] LCD 高度 %d 与图像高度 %d 不一致，横线按图像中心 %d 绘制" % (LCD_H, H, CY))
print("[hint] sig<3 no line / 3~6 weak line use side light / >10 stable")
print("[hint] floor>8 means too much texture or reflection, fix lighting first")
print("[hint] first %d frames print each frame, then every %d frames" % (PRINT_WARMUP, PRINT_EVERY))

hist = []
smooth_err = 0.0
ema_profile = None
frame = 0
display_fail = 0
clock_start = time.ticks_ms()

while True:
    raw = sensor.snapshot()
    algo, disp = prepare(raw)
    algo, disp = apply_lens_corr(algo, disp)

    # 1) 收窄采样区（避开瓶颈深色壁）-> 跨帧 EMA 降噪 -> 自适应阈值找峰
    p = row_profile(algo, AX, AW, Y0, Y1)
    if PROFILE_EMA > 0:
        if ema_profile is None or len(ema_profile) != len(p):
            ema_profile = list(p)
        else:
            a = PROFILE_EMA
            for i in range(len(p)):
                ema_profile[i] = a * p[i] + (1 - a) * ema_profile[i]
        p = ema_profile
    d = detrend(p, TREND_WIN)
    floor = adaptive_floor(d)
    pk, sd, sign = signed_peaks(d, 3, PEAK_GAP, floor)
    ys = [Y0 + subpixel(sd, i) for i, _ in pk]

    y_line = None
    gap_px = None
    two_lines = False
    conf = 0.0
    signal = pk[0][1] if pk else 0.0
    if pk:
        y_line = ys[0]
        conf = min(100.0, 100.0 * signal / max(floor, 1e-6))
        if len(ys) >= 2:
            g = abs(ys[1] - ys[0])
            ratio = pk[1][1] / max(pk[0][1], 1e-6)
            if (DOUBLE_MIN_GAP <= g <= DOUBLE_MAX_GAP
                    and ratio >= DOUBLE_RATIO):
                g2 = confirm_double(algo, ys, sign)
                if g2 is not None:
                    gap_px = g2
                    two_lines = True
                    y_line = (ys[0] + ys[1]) / 2.0
                    conf *= 0.9
                else:
                    # 双线被否决：让左右带投票决定哪个峰才是真刻线
                    y_line = pick_primary(algo, ys, sign)

    # 2) 平滑，防箭头抖动
    if y_line is None:
        err = 0.0
        valid = False
        # 丢线时清掉历史与平滑值：否则 NO LINE FOUND 仍显示过期的 ERR，
        # 且目标重新出现时旧值会拖慢收敛（实板 f=105 暴露过）
        smooth_err = 0.0
        hist = []
    else:
        err = y_line - CY
        valid = True
        hist.append(err)
        if len(hist) > HIST_LEN:
            hist.pop(0)
        m = median(hist)
        smooth_err = SMOOTH_ALPHA * m + (1 - SMOOTH_ALPHA) * smooth_err

    aligned = valid and (abs(smooth_err) <= TOL_PX)
    # 双线已合拢（分离量很小）时允许判对齐；未合拢则强制红色
    if (REQUIRE_SINGLE_LINE and two_lines
            and gap_px is not None and gap_px > MERGE_GAP_PX):
        aligned = False

    # 3) 图像层叠加（参考线兜底 + 白色箭头 / 状态文字 / YES）
    # 先画一条白色参考线：LCD 彩色叠加不可用时它就是唯一的横线，
    # 可用时会被后面 3px 的彩色矩形完整覆盖。
    draw_hline(disp, CY, 3 if aligned else 1, INK)
    if aligned and not HAS_STR:
        label(disp, W // 2 - 18, CY - 30, "YES")
    if not aligned and valid:
        need_up = smooth_err < -TOL_PX      # 刻线在上方 -> 相机偏下 -> 上移
        if ARROW_INVERT:
            need_up = not need_up
        draw_arrow(disp, W - 46, H // 2 - 12, need_up, INK)
        label(disp, W - 78, H // 2 + 30,
              "MOVE UP" if need_up else "MOVE DOWN")
    label(disp, 4, 4, "ERR %+d L%d GAP %s S%.1f"
          % (int(smooth_err),
             2 if two_lines else (1 if valid else 0),
             ("%.1f" % gap_px) if gap_px is not None else "--",
             signal))
    if two_lines and gap_px is not None:
        label(disp, 4, 22, "2 LINES gap=%.1f" % gap_px)
    if not valid:
        label(disp, 4, 40, "NO LINE FOUND - CHECK LIGHT")
    elif signal < WEAK_LINE_HINT:
        label(disp, 4, 40, "WEAK LINE / USE SIDE LIGHT")

    # 4) 刷底图（路径已在启动时探测通过；运行时偶发失败不立刻退出）
    try:
        lcd.display(disp)
        display_fail = 0
    except Exception as e:
        display_fail += 1
        print("[lcd] display failed (%d/3) -> %s" % (display_fail, e))
        if display_fail >= 3:
            print("[lcd] 3 consecutive failures, stopped. paste the error and [cfg] display=")
            break

    # 5) LCD 层最后叠加彩色横线，保证红/绿可见且不被底图覆盖
    line_color = FILL_COLORS[1] if aligned else FILL_COLORS[0]
    if HAS_FILL:
        try:
            lcd.fill_rectangle(0, CY - 1, min(W, LCD_W), 3, line_color)
        except Exception:
            HAS_FILL = False
    # 若 fill_rectangle 不可用，步骤 3 的白色参考线就是最终横线，靠线宽 + YES 区分状态

    if aligned and HAS_STR:
        try:
            lcd.draw_string(W // 2 - 18, CY - 30, "YES",
                            STR_COLORS[0], STR_COLORS[1])
        except Exception:
            HAS_STR = False

    frame += 1
    if frame <= PRINT_WARMUP or frame % PRINT_EVERY == 0:
        dt = time.ticks_diff(time.ticks_ms(), clock_start)
        print("f=%d err=%+.2f lines=%s gap=%s sig=%.1f floor=%.1f aligned=%s fps=%.1f"
              % (frame, smooth_err,
                 "2" if two_lines else ("1" if valid else "0"),
                 ("%.2f" % gap_px) if gap_px is not None else "--",
                 signal, floor, aligned, 1000.0 * frame / max(dt, 1)))
