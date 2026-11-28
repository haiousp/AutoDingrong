"""
06_stream_lcd.py - 完整定容视觉 + PC 图传/调参（单文件、零本地依赖）

在 05 的全部功能之上，把 JPEG 画面 / 行均值曲线 / 状态
实时发到电脑窗口（tools/vol_monitor.py），并接收窗口回写的参数。
默认复用板载 Type-C（CH340），零接线；PC 窗口已接管串口输出，无需再开 IDE。

容量瓶实战版：屏幕实时灰度画面 + 中央参考横线 + 液体识别。
  SEEK      刻线未对齐 -> 红线 + 上下箭头
  ADD       液面低于刻线（含空瓶 / 液面在视野外）-> 黄线 + 大字 ADD
  SLOW ADD  液面接近刻线
  DONE      液面与刻线齐平 -> 绿线 + YES
  OVER      液面超过刻线 -> 红线

v3 按 2026-11-08 实拍容量瓶定参（深棕色印刷刻线，不是淡灰蚀刻线）：
  * 光路沿用「浅色背景 + 正面均匀漫射光 + 遮光罩」，不要改成黑背景或
    侧向掠射光（那是弱蚀刻线的做法，会降低这只瓶的对比度）。
  * 液面取「离刻线最近的合格峰」(LIQ_NEAREST=True)，避开远处更强的印字/反光。
  * 空瓶 / 液面在视野外时也显示 ADD（EMPTY_AS_ADD=True）。

v3.1 按实板串口回调（实测 sig 只有 9~18、peaks 在 0/1 之间跳、频繁 NO LINE）：
  * 照片里「明显」主要是色差（棕 vs 灰白），转 GRAYSCALE 后是亮度差，
    再经 9 行 detrend 削弱，去趋势峰强度远低于预估的 20~60。
  * MIN_STRENGTH 8.0 -> 4.0、WEAK_LINE_HINT 12.0 -> 8.0、
    MIN_LIQ_STRENGTH 5.0 -> 4.0，让 9~18 的信号留足余量。
  * 新增 LOST_HOLD_FRAMES=3：短暂丢线保持上次刻线位置，消除 NO LINE 闪烁；
    串口加 hold= 标记，屏幕显示 LINE HELD (SIGNAL DIP)。
  * 进一步提高信噪比：棕色线吸收蓝光，用蓝色照明或镜头前蓝色滤片可
    显著加大灰度对比（零成本、不改代码）。

v2 的分阶段门控保持不变（真实上板「好几个峰互相冲突」的修复）：
  * 寻线阶段只用单极性峰，保留 8 个候选，优先取中心附近离中心最近的峰；
    连续对齐后锁定刻线并只在小窗口内跟踪，液面再强也抢不走。
  * 只有对线成功后才启用液体识别，且只取一个候选、不做形状竞争。
  * 允许液面越过刻线一定距离用于判 OVER。
  * 在原始行曲线 p 上找极值、用去趋势值 |d| 当强度，避免暗带裂成肩部伪峰。

不需要上传任何其他 .py，也没有 import 缓存问题（改完直接重新点运行）。

上板第一件事：先加水让液面进画面，再校准 DELTA_SIGN。往瓶里加一点水，
串口 delta 应该变小；若变大，把下面 DELTA_SIGN 改成 +1 再重新运行。
"""
import time
import sensor
import lcd

# ==================== 配置 ====================
# ---------------- 目标瓶实测形态（2026-11-08 实拍照片）----------------
# 刻度线：深棕色印刷环形实线，横贯瓶颈、基本水平、两端略粗，在浅灰白背景下
#         呈高对比暗带；不是淡灰色蚀刻磨砂线。
# 干扰源：瓶颈两侧明亮的竖直玻璃反光条、瓶身下部棕色印字、瓶口螺纹白环、
#         瓶颈/瓶身过渡的弧形高光。
# 光路结论：沿用已实板验证的「浅色背景 + 正面均匀漫射光 + 遮光罩」即可，
#           **不要**按 §0.13 改成黑背景 / 侧向掠射光 / 贴黑胶带 —— 那条建议
#           是针对弱蚀刻线的，对深色印刷线反而会压低对比、放大竖反光条。
# 参数取向（v3.1 已按实板实测回调）：
#   照片里「明显」主要是**色差**（棕 vs 灰白），转成 GRAYSCALE 后是亮度差，
#   再经 9 行 detrend 削弱，实测去趋势峰强度 sig 只有 9~18，并非预估的 20~60。
#   v3 把 MIN_STRENGTH 提到 8.0 正好卡在检测下限，导致 peaks 在 0/1 之间跳、
#   频繁闪 NO LINE。故回调到 4.0，并加「丢线保持 3 帧」迟滞消除闪烁。
#   实测画面 peaks 最多 1，几乎没有干扰峰，降阈值不会带回多峰打架。
#   无色水弯月面比印刷刻线更弱，液面阈值同步保持低位。
# ---------------- 镜头 / 成像 ----------------
VFLIP = True
HMIRROR = True
ROI_X = 96
ROI_W = 128
SKIP_NECK_WALLS = True
NECK_MARGIN = 24
Y0 = 8
Y1 = 232
TREND_WIN = 9
PEAK_GAP = 3
MIN_STRENGTH = 4.0            # 实板实测 sig 9~18；4 留足余量，8 会卡在检测下限导致闪 NO LINE
ADAPTIVE_FLOOR = True
PROFILE_EMA = 0.45
WEAK_LINE_HINT = 8.0          # 低于此值才提示 WEAK LINE
LOST_HOLD_FRAMES = 3          # 未锁定时短暂丢线保持上次刻线位置，消除 NO LINE 闪烁
LENS_CORR = False
LENS_STRENGTH = 1.8
LENS_ZOOM = 1.0

# ---------------- 对线（沿用已实板验证的 03_align_lcd.py） ----------------
TOL_PX = 3
DOUBLE_MIN_GAP = 3
DOUBLE_MAX_GAP = 30
DOUBLE_RATIO = 0.30
MERGE_GAP_PX = 4.0
REQUIRE_SINGLE_LINE = True
LOCAL_HALF = 8
LOCAL_CONSIST = 2.5
CURVATURE_COEF = 0.02
ARROW_INVERT = False
SMOOTH_ALPHA = 0.4
HIST_LEN = 5

# ---------------- 液体识别（本轮新增） ----------------
# delta = DELTA_SIGN * (y_m - y_line)，约定 delta > 0 = 液面还低于刻线 -> 需要 ADD
# VFLIP 会把画面上下翻转，所以符号可能跟着反。上板后做一次校准：
#   往瓶里加一点水，串口 delta 应该变小；若变大，把 DELTA_SIGN 改成 +1。
DELTA_SIGN = -1
SIGN_Y = -1 if VFLIP else 1     # 把「物理下凹」统一映射为 curve > 0

# ---- 寻线门控（v2 修复真实画面「多峰打架」）----
# 寻线阶段只用单极性峰（与 03_align_lcd.py 一致），绝不让液面/反光参与竞争；
# 刻线连续对齐后锁定，之后只在锁定值附近跟踪，不会被更强的液面抢走。
LINE_K = 8                      # 寻线保留的峰数：弱刻线常比液面/反光弱，必须留够候选
LOCK_FRAMES = 3                 # 连续 N 帧对齐后锁定刻线
LOCK_WIN = 6                    # 锁定后的跟踪窗口 ±px
LOCK_LOST_MAX = 5               # 连续 N 帧找不到锁定线才解锁、回到全局搜索
SEEK_NEAR_PX = 60               # 寻线只在中心 ±N px 内挑，避免锁到更强但更远的液面/反光

# ---- 液体识别：只在刻线锁定后、限定方向内取「一个」最强峰 ----
K_PEAKS = 8                     # 液面搜索的候选上限（只取最强的一个）
FLAT_MAX_PX = 2.2               # 三带位置差 <= 此值判为水平直线（刻线）
MEN_CURVE_PX = 1.2              # |curve| >= 此值判为弯月面（仅用于合拢）
MIN_LIQ_GAP = 6                 # 液面与刻线最小像素间距（|off|<此值视为合拢）
MAX_LIQ_GAP = 160               # 最大搜索间距
MIN_LIQ_NEG = -25               # 允许液面越过刻线到这个距离，用于判 OVER
MIN_LIQ_STRENGTH = 4.0          # 无色水弯月面比印刷刻线更弱，同步保持低门槛
LIQ_FLOOR_RATIO = 1.3           # 液面阈值 = max(MIN_LIQ_STRENGTH, 噪声×此倍数)
EMPTY_AS_ADD = True             # 空瓶 / 液面在视野外时，找不到弯月面也显示 ADD
LIQ_NEAREST = True              # 液面取「离刻线最近的合格峰」而非最强峰；
                                # 实拍瓶的印字/反光都在远处，最近优先可避开它们。
                                # 若现场发现瓶颈内有强反光贴着刻线，改 False 退回最强峰。
LIQ_STRONG_RATIO = 1.6          # 液面明显强于刻线时，可放宽形状判据
LIQ_SMOOTH_ALPHA = 0.35         # delta 一阶低通，抑制液面晃动
STABLE_FRAMES = 3               # DONE 需要连续 N 帧稳定
MERGE_HOLD_FRAMES = 20          # 液面与刻线合拢后，单峰状态最多保持 N 帧

# 状态阈值（单位 px，按 delta）
ADD_SLOW_PX = 12                # delta > 12 -> ADD；3 < delta <= 12 -> SLOW ADD
OVER_PX = -3                    # delta < -3 -> OVER（超调）

# ---------------- 串口 / 显示 ----------------
PRINT_EVERY = 15
PRINT_WARMUP = 3
SHOW_LIQ_MARK = True            # 在液面位置画一条黄色横线

# ---------------- 颜色（RGB565 整数，实测 draw_string 只吃整数） ----------------
def rgb565(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)

LCD_RED = rgb565(255, 0, 0)
LCD_GREEN = rgb565(0, 255, 0)
LCD_YELLOW = rgb565(255, 220, 0)
LCD_CYAN = rgb565(0, 220, 220)
LCD_WHITE = 0xFFFF
LCD_BLACK = 0x0000
C_RED = (255, 0, 0)            # 备用：部分固件 fill_rectangle 吃 tuple
C_GREEN = (0, 255, 0)

# 实际采样区：左右内缩，避开瓶颈两侧深色玻璃壁
AX = ROI_X + (NECK_MARGIN if SKIP_NECK_WALLS else 0)
AW = ROI_W - (2 * NECK_MARGIN if SKIP_NECK_WALLS else 0)
# ---------------- PC 图传（默认复用板载 Type-C，零接线）----------------
# 两种模式：
#   "onboard"（默认）：直接复用板载 CH340 那一路，也就是你已经在用的 Type-C 线，
#                      **不用买模块、不用接任何线**。代价是 CanMV IDE 和电脑上
#                      PC 窗口自带串口输出面板、已接管 IDE 终端，只需开这一个
#                      程序（Windows COM 口独占）；建议把脚本存成 main.py 自启。
#   "uart1"  ：另接 USB-TTL 到 UART1，IDE 与窗口可同时用，但要 3 根线 + 5~8 元。
#              TX->PIN_RX、RX->PIN_TX、GND 共地；IO 号用 07_uart_check.py 实测。
STREAM_PORT = "onboard"
STREAM_ENABLE = True
PIN_TX = 7                  # 仅 "uart1" 模式使用
PIN_RX = 6
UART_BAUD = 460800          # 板载 CH340 稳妥值；115200 也可，921600 需实测
JPEG_QUALITY = 30           # 越小越快；QVGA 约 5~10 KB/帧
STREAM_EVERY = 4            # 每 N 帧发一张图，LCD 仍每帧刷新
SEND_PROFILE = True         # 同时发行均值曲线，PC 端画折线看峰
UART_SELFTEST = False
# ==================== 算法 ====================
CENTER_Y = 120


def median(v):
    s = sorted(v)
    return s[len(s) // 2]


def adaptive_floor(d):
    """按行曲线噪声(MAD)自适应峰阈值，弱刻线也能检出又不被噪声淹。"""
    if not ADAPTIVE_FLOOR or not d:
        return MIN_STRENGTH
    s = sorted(d)
    med = s[len(s) // 2]
    dev = sorted([abs(v - med) for v in d])
    noise = 1.4826 * dev[len(dev) // 2]
    return max(MIN_STRENGTH, 2.5 * noise)


def curvature_tol(y):
    """桶形畸变把直线弯成弧，离中心越远三带一致性容差越宽。"""
    return LOCAL_CONSIST + CURVATURE_COEF * abs(y - CENTER_Y)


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


def both_peaks(p, d, floor, gap, k):
    """返回 [(idx, strength, sign)]：暗带与亮带一起找。

    关键：只在**原始行曲线 p** 上找局部极值，强度取去趋势值 |d[i]|。
    若在 d 上找峰，一条暗带会被 9 行滑动均值裂成「中心负谷 + 两侧正肩峰」，
    肩部正峰反而比中心谷更显眼，峰位会偏 4 px 且多出伪峰（实测抓到过）。
    sign 由 d[i] 的符号决定：暗带 d<0 -> -1，亮带 d>0 -> +1，
    后续 window_peaks / subpixel 会把对应极性翻正。
    """
    cand = []
    for i in range(1, len(p) - 1):
        v = p[i]
        is_min = v <= p[i - 1] and v <= p[i + 1]
        is_max = v >= p[i - 1] and v >= p[i + 1]
        if not (is_min or is_max):
            continue
        st = abs(d[i])
        if st < floor:
            continue
        cand.append((i, st, 1.0 if d[i] > 0 else -1.0))
    cand.sort(key=lambda t: -t[1])
    out = []
    for i, st, sign in cand:
        if all(abs(i - j) >= gap for j, _, _ in out):
            out.append((i, st, sign))
            if len(out) >= k:
                break
    return out


def window_peaks(img, x, w, ya, yb, sign):
    """窗口内同极性局部极大 [(亚像素行, 强度), ...]。"""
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
    """取离 center 最近的局部极大，返回 (亚像素行, 强度) 或 None。"""
    ya = max(Y0, int(center) - half)
    yb = min(Y1, int(center) + half + 1)
    cands = window_peaks(img, x, w, ya, yb, sign)
    if not cands:
        return None
    return min(cands, key=lambda t: abs(t[0] - center))


def band_x():
    bw = max(4, AW // 5)
    return bw, (AX + AW // 5 - bw // 2,
                AX + 4 * AW // 5 - bw // 2)


def tri_band(img, y, sign):
    """三带形状测量。返回 dict 或 None。

    flat 小 -> 水平直线（刻线）
    curve > 0 -> 物理下凹（凹液面，读最低点）；< 0 -> 上凸（读上缘）
    """
    bw, bands = band_x()
    l = local_peak(img, bands[0], bw, y, sign, LOCAL_HALF)
    r = local_peak(img, bands[1], bw, y, sign, LOCAL_HALF)
    if l is None or r is None:
        return None
    yl, yr = l[0], r[0]
    flat = max(abs(yl - y), abs(yr - y))
    curve = SIGN_Y * (y - (yl + yr) / 2.0)
    return {"yL": yl, "yR": yr, "flat": flat, "curve": curve}


def side_pair(img, x, w, ys, sign):
    """覆盖两个候选峰的窗口里找全部局部极大，给两个 center 各分配一个不同的峰。"""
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
    """左右窄带交叉验证双影，返回三带平均间距或 None。"""
    bw, bands = band_x()
    g0 = abs(ys[1] - ys[0])
    limit = curvature_tol((ys[0] + ys[1]) / 2.0)
    gaps = []
    for bx in bands:
        g = side_pair(img, bx, bw, ys, sign)
        if g is not None and abs(g - g0) <= limit:
            gaps.append(g)
    if not gaps:
        return None
    return (g0 + sum(gaps)) / (1 + len(gaps))


def pick_primary(img, ys, sign):
    """双影被否决时，用左右带投票选出真正的刻线峰。"""
    bw, bands = band_x()
    scores = []
    for c in ys[:2]:
        s = 0
        for bx in bands:
            r = local_peak(img, bx, bw, c, sign, LOCAL_HALF)
            if r is not None and abs(r[0] - c) <= curvature_tol(c):
                s += 1
        scores.append(s)
    return ys[0] if scores[0] >= scores[1] else ys[1]


def signed_peaks(d, k=3, gap=3, floor=6.0):
    """单极性寻线（回到 03_align_lcd.py 的稳健做法）。

    先按 |d| 最大的主峰极性把曲线翻正，只找同号局部极大。
    这样刻线、液面、反光不会像双极性全局竞争那样互相抢位置 ——
    实测真实画面里「好几个峰冲突」就是全局多候选造成的。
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


LOCK = {"y": None, "hits": 0, "lost": 0}
HOLD = {"y": None, "n": 0}


def reset_lock():
    LOCK["y"] = None
    LOCK["hits"] = 0
    LOCK["lost"] = 0
    HOLD["y"] = None
    HOLD["n"] = 0


def find_line(img, cy, ema=None):
    """第一阶段：只寻刻线，返回 (line_dict, ema)。液体完全不参与。

    锁定前：单极性峰，优先取中心附近离中心最近的峰；短暂丢线时保持
            上次位置最多 LOST_HOLD_FRAMES 帧（v3.1，消除 NO LINE 闪烁）。
    锁定后：只在 LOCK_WIN 内跟踪，液面再强也抢不走刻线；
            连续 LOCK_LOST_MAX 帧跟丢才解锁回全局搜索。
    """
    global CENTER_Y
    CENTER_Y = cy

    p = row_profile(img, AX, AW, Y0, Y1)
    if PROFILE_EMA > 0:
        if ema is None or len(ema) != len(p):
            ema = list(p)
        else:
            a = PROFILE_EMA
            for i in range(len(p)):
                ema[i] = a * p[i] + (1 - a) * ema[i]
        p = ema
    d = detrend(p, TREND_WIN)
    floor = adaptive_floor(d)
    pk, sd, sign = signed_peaks(d, LINE_K, PEAK_GAP, floor)
    ys = [Y0 + subpixel(sd, i) for i, _ in pk]

    y_line = None
    two_lines = False
    gap_px = None

    if LOCK["y"] is not None:
        near = [y for y in ys if abs(y - LOCK["y"]) <= LOCK_WIN]
        if near:
            y_line = min(near, key=lambda y: abs(y - LOCK["y"]))
            LOCK["y"] = y_line
            LOCK["lost"] = 0
            HOLD["y"] = y_line
            HOLD["n"] = 0
        else:
            LOCK["lost"] += 1
            if LOCK["lost"] > LOCK_LOST_MAX:
                reset_lock()
                y_line = ys[0] if ys else None
            else:
                y_line = LOCK["y"]
    elif ys:
        # 液面 / 反光常比蚀刻刻线强得多，绝不能盲取「最强峰」当刻线。
        # 对线的目标就是把刻线移到画面中心，故优先取中心附近、离中心最近的峰。
        near_cy = [y for y in ys if abs(y - cy) <= SEEK_NEAR_PX]
        y_line = (min(near_cy, key=lambda y: abs(y - cy))
                  if near_cy else ys[0])
        # 实物双影分离量常 <4px，硬做双影判定反而会互相打架，这里不再做。
        if abs(y_line - cy) <= TOL_PX:
            LOCK["hits"] += 1
            if LOCK["hits"] >= LOCK_FRAMES:
                LOCK["y"] = y_line
                LOCK["lost"] = 0
        else:
            LOCK["hits"] = 0
        HOLD["y"] = y_line
        HOLD["n"] = 0
    elif HOLD["y"] is not None and HOLD["n"] < LOST_HOLD_FRAMES:
        # 信号在阈值附近抖动时短暂保持，避免屏幕在 ADD / NO LINE 之间闪。
        # 超过保持帧数就真的判丢线（主程序会 reset_lock）。
        HOLD["n"] += 1
        y_line = HOLD["y"]

    signal = pk[0][1] if pk else 0.0
    return {
        "y_line": y_line,
        "err": (y_line - cy) if y_line is not None else 0.0,
        "signal": signal,
        "floor": floor,
        "sign": sign,
        "p": p,
        "d": d,
        "peaks": ys,
        "two_lines": two_lines,
        "gap": gap_px,
        "locked": LOCK["y"] is not None,
        "held": HOLD["n"] > 0,
    }, ema


def find_liquid(img, line):
    """第二阶段：刻线锁定后，只在「预期方向 + 限定距离」内选一个液面峰。

    delta = DELTA_SIGN*(y-y_line) 必须落在 [MIN_LIQ_GAP, MAX_LIQ_GAP]，
    反方向的反光/瓶壁/标签一律忽略；候选里只挑一个，不做形状竞争
    （v2 修复「好几个冲突」的核心）。

    v3：默认取「离刻线最近的合格峰」（LIQ_NEAREST=True）。实拍瓶的刻度线是
    高对比印刷线，干扰主要是瓶身下部印字和两侧竖反光条 —— 都比液面远，
    取最近能避开它们；取最强反而会把远处更强的印字当成弯月面，delta 偏大。
    """
    y_line = line["y_line"]
    if y_line is None:
        return None
    p, d, floor = line["p"], line["d"], line["floor"]
    thr = max(MIN_LIQ_STRENGTH, floor * LIQ_FLOOR_RATIO)
    cands = both_peaks(p, d, thr, PEAK_GAP, K_PEAKS)
    sd_pos, sd_neg = d, [-v for v in d]
    best = None
    for idx, st, sg in cands:
        sd = sd_pos if sg > 0 else sd_neg
        y = Y0 + subpixel(sd, idx)
        off = DELTA_SIGN * (y - y_line)
        # |off| 太小 = 与刻线合拢（交给 merged 处理）；
        # 负值允许到 MIN_LIQ_NEG，用来判 OVER；更远的反向反光一律排除。
        if abs(off) < MIN_LIQ_GAP:
            continue
        if off < MIN_LIQ_NEG or off > MAX_LIQ_GAP:
            continue
        if st < thr:
            continue
        if LIQ_NEAREST:
            better = best is None or abs(off) < abs(best["delta"])
        else:
            better = best is None or st > best["strength"]
        if better:
            best = {"y": y, "strength": st, "delta": off, "sign": sg}
    return best


def analyze(img, cy, ema=None, aligned=False):
    """主入口。aligned 传上一帧的对线结果，实现「先对线、后液面」门控。

    返回 (result_dict, new_ema)。delta > 0 表示液面低于刻线 -> ADD。
    """
    line, ema = find_line(img, cy, ema)
    y_line = line["y_line"]

    lq = None
    merged = False
    delta = None
    y_m = None
    curve = 0.0
    if aligned and y_line is not None:
        lq = find_liquid(img, line)
        if lq is not None:
            y_m = lq["y"]
            delta = lq["delta"]
        else:
            # 合拢：弯月面与刻线重合，单条带明显弯曲且就在中心
            tb = tri_band(img, y_line, line["sign"])
            if tb is not None:
                curve = tb["curve"]
            if curve >= MEN_CURVE_PX and abs(y_line - cy) <= 2 * TOL_PX:
                merged = True
                y_m = y_line
                delta = 0.0

    signal = line["signal"]
    return {
        "y_line": y_line,
        "y_m": y_m,
        "delta": delta,
        "err": line["err"],
        "signal": signal,
        "liq_signal": lq["strength"] if lq else (signal if merged else 0.0),
        "floor": line["floor"],
        "conf": min(100.0, 100.0 * signal / max(line["floor"], 1e-6)),
        "curve": curve,
        "two_lines": line["two_lines"],
        "gap": line["gap"],
        "merged": merged,
        "locked": line["locked"],
        "held": line["held"],
        "p": line["p"],
        "d": line["d"],
        "items": line["peaks"],
    }, ema
# ==================== 显示 ====================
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
FILL_COLORS = (LCD_RED, LCD_GREEN)
STR_COLORS = (LCD_GREEN, LCD_BLACK)
LENS_STATE = {"on": LENS_CORR, "reported": False}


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
    for tag, pair in (("rgb565-int", (LCD_RED, LCD_GREEN)),
                      ("rgb-tuple", (C_RED, C_GREEN))):
        try:
            lcd.fill_rectangle(0, 0, 2, 2, pair[0])
            FILL_COLORS = pair
            HAS_FILL = True
            print("[lcd] fill_rectangle OK (%s)" % tag)
            break
        except Exception as e:
            print("[lcd] fill_rectangle %s failed -> %s" % (tag, e))
    for tag, pair in (("rgb565-int", (LCD_GREEN, LCD_BLACK)),
                      ("rgb-tuple", (C_GREEN, (0, 0, 0)))):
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
          % (W, H, CY, AX, AW, TOL_PX))
    print("[cfg] liquid: DELTA_SIGN=%d ADD_SLOW_PX=%d MEN_CURVE_PX=%.1f"
          % (DELTA_SIGN, ADD_SLOW_PX, MEN_CURVE_PX))
    print("[cfg] strong printed mark: floor>=%.1f weak<%.1f liq>=%.1f"
          % (MIN_STRENGTH, WEAK_LINE_HINT, MIN_LIQ_STRENGTH))
    print("[hint] delta>0 = liquid below mark -> ADD; add water, delta must decrease")
    print("[hint] if delta increases while adding, set DELTA_SIGN=+1 in the config section")
    print("[hint] empty flask shows ADD/EMPTY; set EMPTY_AS_ADD=False for NO LIQUID")
    print("[hint] brown mark has low luma contrast; blue light or blue filter boosts sig")
    print("[hint] signal dips are held for %d frames (hold=Y in serial)" % LOST_HOLD_FRAMES)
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
        a2 = algo.lens_corr(strength=LENS_STRENGTH, zoom=LENS_ZOOM) or algo
        d2 = a2 if disp is algo else (
            disp.lens_corr(strength=LENS_STRENGTH, zoom=LENS_ZOOM) or disp)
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
# ==================== PC 图传 ====================
import ustruct
from machine import UART
from fpioa_manager import fm

MAGIC = b"\xAA\x55"
T_LOG, T_IMG, T_PROF, T_CFG = 1, 2, 3, 4

# 允许 PC 修改的参数白名单（防止误改关键状态 / 结构变量）
PARAM_KEYS = (
    "MIN_STRENGTH", "WEAK_LINE_HINT", "MIN_LIQ_STRENGTH", "TOL_PX",
    "TREND_WIN", "PEAK_GAP", "PROFILE_EMA", "ADAPTIVE_FLOOR",
    "LINE_K", "SEEK_NEAR_PX", "LOCK_FRAMES", "LOCK_WIN", "LOCK_LOST_MAX",
    "LOST_HOLD_FRAMES", "DELTA_SIGN", "ADD_SLOW_PX", "OVER_PX",
    "MIN_LIQ_GAP", "MAX_LIQ_GAP", "MIN_LIQ_NEG", "LIQ_NEAREST",
    "EMPTY_AS_ADD", "STABLE_FRAMES", "SMOOTH_ALPHA", "ARROW_INVERT",
    "SHOW_LIQ_MARK", "JPEG_QUALITY", "STREAM_EVERY",
)


def crc8(buf):
    """CRC-8 / poly 0x07 / init 0，PC 端用同一实现。"""
    crc = 0
    for b in buf:
        crc ^= b
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x07) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


def open_uart():
    """按模式打开串口。onboard 直接取 REPL 用的对象，不用猜物理 IO 号。"""
    if STREAM_PORT == "onboard":
        # Sipeed 官方 API：repl_uart() 返回 REPL（板载 CH340）所用串口对象。
        # 不同固件它可能是静态方法或实例方法，故再准备两条回退路径。
        candidates = (
            lambda: UART.repl_uart(),
            lambda: UART(UART.UARTHS, UART_BAUD, 8, None, 1,
                         timeout=10, read_buf_len=4096),
            lambda: UART(UART.UART1, UART_BAUD, 8, None, 1,
                         timeout=10, read_buf_len=4096),
        )
    else:
        candidates = (
            lambda: UART(UART.UART1, UART_BAUD, 8, 0, 0,
                         timeout=10, read_buf_len=4096),
            lambda: UART(UART.UART1, UART_BAUD, 8, None, 1,
                         timeout=10, read_buf_len=4096),
            lambda: UART(UART.UART1, UART_BAUD,
                         timeout=10, read_buf_len=4096),
            lambda: UART(UART.UART1, UART_BAUD),
        )
    for f in candidates:
        try:
            u = f()
            if u is None:
                continue
            try:
                u.init(baudrate=UART_BAUD, bits=8, parity=None, stop=1,
                       timeout=10, read_buf_len=4096)
            except Exception:
                pass
            return u
        except Exception:
            pass
    return None


def jpeg_bytes(raw, quality):
    """优先用 compressed()（返回副本不改原图）；不同固件 API 名不一样。"""
    j = None
    try:
        j = raw.compressed(quality=quality)
    except Exception:
        try:
            j = raw.copy().compress(quality=quality)
        except Exception:
            try:
                j = raw.compress(quality=quality)   # 原地，本帧 LCD 已刷完
            except Exception:
                return None
    try:
        return j.to_bytes() if j else None
    except Exception:
        return None


class Stream:
    def __init__(self):
        self.uart = None
        self.ok = False
        self.rxbuf = b""
        self.defaults = dict((k, globals()[k]) for k in PARAM_KEYS)
        if not STREAM_ENABLE:
            print("[stream] disabled")
            return
        try:
            if STREAM_PORT != "onboard":
                fm.register(PIN_TX, fm.fpioa.UART1_TX, force=True)
                fm.register(PIN_RX, fm.fpioa.UART1_RX, force=True)
            self.uart = open_uart()
            if self.uart is None:
                print("[stream] open_uart failed -> LCD still works")
                return
            self.ok = True
            print("[stream] port=%s baud=%d OK%s"
                  % (STREAM_PORT, UART_BAUD,
                     " (IDE must disconnect)"
                     if STREAM_PORT == "onboard" else ""))
            self.send(T_CFG, self.dump())
        except Exception as e:
            print("[stream] init failed -> %s (LCD still works)" % e)

    def dump(self):
        return ";".join("%s=%s" % (k, globals()[k]) for k in PARAM_KEYS)

    def write_all(self, data):
        mv = memoryview(data)
        off = 0
        while off < len(mv):
            n = self.uart.write(mv[off:off + 256])
            if not n:
                return False
            off += n
        return True

    def send(self, typ, payload):
        if not self.ok:
            return
        if isinstance(payload, str):
            payload = payload.encode()
        head = MAGIC + bytes([typ]) + ustruct.pack("<H", len(payload))
        frame = head + payload + bytes([crc8(head[2:] + payload)])
        try:
            if not self.write_all(frame):
                print("[stream] short write, disabled")
                self.ok = False
        except Exception as e:
            print("[stream] write failed -> %s" % e)
            self.ok = False

    def poll(self):
        """非阻塞读取 PC 下发的纯文本命令（参数回写 / GET / DEF）。"""
        if not self.ok:
            return
        try:
            data = self.uart.read()
        except Exception:
            return
        if not data:
            return
        self.rxbuf += data
        while b"\n" in self.rxbuf:
            line, self.rxbuf = self.rxbuf.split(b"\n", 1)
            try:
                self.command(line.decode().strip())
            except Exception:
                pass

    def command(self, s):
        g = globals()
        if s in ("GET", "PING"):
            self.send(T_CFG, self.dump())
            return
        if s == "DEF":
            for k, v in self.defaults.items():
                g[k] = v
            self.send(T_CFG, self.dump())
            return
        if not s.startswith("SET "):
            return
        for part in s[4:].split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k = k.strip()
            if k not in PARAM_KEYS:
                continue
            old = g.get(k)
            try:
                if isinstance(old, bool):
                    nv = v.strip().lower() in ("1", "true", "yes", "on")
                elif isinstance(old, int):
                    nv = int(float(v))
                else:
                    nv = float(v)
                g[k] = nv
            except Exception:
                pass
        self.send(T_CFG, self.dump())

    def tick(self, frame, raw, r, status_line):
        if not self.ok:
            return
        self.send(T_LOG, status_line)
        if frame % STREAM_EVERY:
            return
        if SEND_PROFILE and r.get("p"):
            p = r["p"]
            lo, hi = min(p), max(p)
            span = max(hi - lo, 1.0)
            q = bytes([max(0, min(255, int((v - lo) * 255.0 / span)))
                       for v in p])
            self.send(T_PROF, ustruct.pack("<HHff", Y0, len(p), lo, span) + q)
        b = jpeg_bytes(raw, JPEG_QUALITY)
        if b:
            self.send(T_IMG, b)

# ==================== 主程序 ====================
CY = init()
stream = Stream()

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
    if isinstance(FILL_COLORS[0], int):
        red, green, yellow = LCD_RED, LCD_GREEN, LCD_YELLOW
    else:
        red, green, yellow = C_RED, C_GREEN, (255, 220, 0)
    if state == "DONE":
        return green
    if state in ("ADD", "SLOW ADD"):
        return yellow
    return red


while True:
    stream.poll()
    raw = sensor.snapshot()
    algo, disp = prepare(raw)
    algo, disp = apply_lens_corr(algo, disp)

    # 门控：把上一帧的对线结果传进去，未对线时完全不做液体识别，
    # 避免刻线/液面/反光在同一帧里抢峰（v2 修复）。
    r, ema_profile = analyze(algo, CY, ema_profile, prev_aligned)

    # 1) err 平滑（沿用 03 的丢线清零逻辑，避免 NO LINE 显示过期数值）
    if r["y_line"] is None:
        smooth_err = 0.0
        smooth_delta = None
        hist = []
        stable = 0
        valid = False
        prev_aligned = False
        reset_lock()
    else:
        valid = True
        hist.append(r["err"])
        if len(hist) > HIST_LEN:
            hist.pop(0)
        m = median(hist)
        smooth_err = SMOOTH_ALPHA * m + (1 - SMOOTH_ALPHA) * smooth_err

    aligned = valid and abs(smooth_err) <= TOL_PX
    if (REQUIRE_SINGLE_LINE and r["two_lines"]
            and r["gap"] is not None and r["gap"] > MERGE_GAP_PX):
        aligned = False
    prev_aligned = aligned

    # 2) delta 平滑 + 状态机
    if r["delta"] is None:
        # 液面刚与刻线合拢时两个峰会并成一个，core 已尽量用「弯曲单峰」
        # 识别；这里再兜一层：若上一帧 delta 已逼近 0，短暂保持合拢态，
        # 避免液面贴线时状态在 DONE / NO LIQUID 之间来回跳。
        if smooth_delta is not None and -TOL_PX <= smooth_delta <= ADD_SLOW_PX:
            smooth_delta = 0.0
            merge_hold += 1
            if merge_hold > MERGE_HOLD_FRAMES:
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
            a = LIQ_SMOOTH_ALPHA
            smooth_delta = a * r["delta"] + (1 - a) * smooth_delta

    if not valid:
        state = "NO LINE"
    elif not aligned:
        state = "SEEK"
    elif smooth_delta is None:
        # 空瓶 / 液面还在视野外时找不到弯月面，按用户要求也提示 ADD；
        # 想看诊断状态把 EMPTY_AS_ADD 改成 False。合拢态已被上面兜底为 0.0，
        # 会走 DONE 分支，不会误进这里。
        state = "ADD" if EMPTY_AS_ADD else "NO LIQUID"
    elif smooth_delta > ADD_SLOW_PX:
        state = "ADD"
    elif smooth_delta > TOL_PX:
        state = "SLOW ADD"
    elif smooth_delta >= OVER_PX:
        state = "DONE"
    else:
        state = "OVER"

    if state == "DONE":
        stable += 1
    else:
        stable = 0
    green_ok = (state == "DONE" and stable >= STABLE_FRAMES)

    # 3) 图像层叠加：参考线兜底 / 液面标记 / 箭头 / 大字 / 状态栏
    draw_hline(disp, CY, 3 if green_ok else 1)
    if aligned and r["y_m"] is not None and SHOW_LIQ_MARK:
        draw_hline(disp, int(r["y_m"]), 1)
    if state == "SEEK" and valid:
        need_up = smooth_err < -TOL_PX
        if ARROW_INVERT:
            need_up = not need_up
        draw_arrow(disp, W - 46, H // 2 - 12, need_up)
        label(disp, W - 78, H // 2 + 30,
                "MOVE UP" if need_up else "MOVE DOWN")
    if state == "DONE":
        label_big(disp, W // 2 - 30, CY - 34, "YES")
    else:
        label_big(disp, 8, CY - 34, state)

    dtxt = ("%+.1f" % smooth_delta) if smooth_delta is not None else "--"
    label(disp, 4, 4, "ERR %+d D %s S%.1f F%.1f"
            % (int(smooth_err), dtxt, r["signal"], r["floor"]))
    label(disp, 4, 22, "%s  LOCK %s  LIQ %.1f"
            % (state, "Y" if r["locked"] else "N", r["liq_signal"]))
    if state == "NO LINE":
        label(disp, 4, 40, "NO LINE FOUND - CHECK LIGHT")
    elif r["held"]:
        label(disp, 4, 40, "LINE HELD (SIGNAL DIP)")
    elif r["signal"] < WEAK_LINE_HINT:
        label(disp, 4, 40, "WEAK LINE / TRY BLUE LIGHT")
    elif state == "NO LIQUID":
        label(disp, 4, 40, "NO MENISCUS - CHECK BACKLIGHT")
    elif EMPTY_AS_ADD and aligned and r["liq_signal"] <= 0:
        label(disp, 4, 40, "EMPTY / NO MENISCUS YET")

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
    overlay(choose_line_color(state), CY, 3)
    if aligned and r["y_m"] is not None and SHOW_LIQ_MARK:
        overlay(LCD_YELLOW if isinstance(FILL_COLORS[0], int)
                  else (255, 220, 0), int(r["y_m"]), 2)
    if green_ok:
        big_text("YES")

    status_line = ("f=%d err=%+.2f delta=%s state=%s sig=%.1f liq=%.1f "
                   "floor=%.1f lock=%s hold=%s peaks=%d aligned=%s"
                   % (frame + 1, smooth_err, dtxt, state, r["signal"],
                      r["liq_signal"], r["floor"],
                      "Y" if r["locked"] else "N", "Y" if r["held"] else "N",
                      len(r["items"]), aligned))
    stream.tick(frame + 1, raw, r, status_line)
    frame += 1
    if frame <= PRINT_WARMUP or frame % PRINT_EVERY == 0:
        dt = time.ticks_diff(time.ticks_ms(), clock_start)
        print("f=%d err=%+.2f delta=%s state=%s sig=%.1f liq=%.1f floor=%.1f "
              "lock=%s hold=%s peaks=%d aligned=%s fps=%.1f"
              % (frame, smooth_err, dtxt, state, r["signal"],
                 r["liq_signal"], r["floor"],
                 "Y" if r["locked"] else "N", "Y" if r["held"] else "N",
                 len(r["items"]), aligned,
                 1000.0 * frame / max(dt, 1)))
