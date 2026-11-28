"""
09_volumetric_color.py - 完整定容视觉 v4.0 彩色版（单文件、零本地依赖，IDE 点运行即可）

2026-11-08 彩色通道探测（08_color_probe.py 实板数据）定案后的完整版：

  * sensor 保持 RGB565，LCD 彩色直出，不再 to_grayscale()。
  * 官方文档（wiki.sipeed.com MaixPy image API）证实：RGB565 的 statistics
    是 LAB 三通道，l_mean()/a_mean()/b_mean() 是**方法要加括号**，
    也可用索引 s[0]/s[8]/s[16]。l_mean 与 mean 相同是文档规定的镜像行为。
  * 实板关键数据（08 探测输出）：
      - 灰度 mean/l_mean 的最强梯度只有 1.0~1.2 -> 无色液面在灰度里不可见，
        这就是 05 满屏 OVER / delta 焊死的病根（抓到的是下方固定反光）。
      - a_mean 在液面处梯度强度 2.7~5.5、range 15~20，且随加水移动
        -> 真液面只在 a 色度通道里可见（圆柱玻璃折射带色偏）。
      - 棕色刻线在 a 通道有信号但不稳定（有的帧 a=21 vs 背景 15，
        有的帧几乎消失）。
  * 因此本版分工：
      - 刻线：继续用灰度曲线找（05 实测 sig 20~25、lock=Y，已验证，不动）。
      - 液面：改用 a 通道曲线的**梯度/阶跃**检测（液面是阶跃不是峰，
        05 的找峰模型认不出它）。

状态机与 05 完全一致：
  SEEK / ADD / SLOW ADD / DONE(YES) / OVER / NO LINE

上板第一件事仍是校准 DELTA_SIGN：加一点水，串口 delta 应该变小；
若变大，把下面 DELTA_SIGN 改回 -1 再重新运行。

不需要上传任何其他 .py，改完直接重新点运行。
"""
import time
import gc
import sensor
import lcd

# ==================== 配置 ====================
# ---------------- 镜头 / 成像 ----------------
VFLIP = True
HMIRROR = True
AUTO_WB = False              # 关自动白平衡，a 通道读数才稳（08 实板验证）
AUTO_EXPOSURE = True         # 别关：之前固定曝光实测全黑
AUTO_GAIN = True

ROI_X = 96
ROI_W = 128
SKIP_NECK_WALLS = True
NECK_MARGIN = 24
Y0 = 8
Y1 = 232
TREND_WIN = 9
PEAK_GAP = 3
# 刻线曲线：RGB565 的 mean() 是 LAB 的 L(0~100)，05 的灰度图 mean 是 0~255。
# 实板实测 mean_rgb=67 / mean_gray=162 -> 比值 ~2.4，对比度信息本来就在。
# 只做线性归一化，绝不每帧 to_grayscale(copy=True)（大块分配会死机）。
L_TO_GRAY = 2.4
# 隔行取统计：曲线长度仍 224（非采样行复用上一行值），但 get_statistics
# 调用从 224 次/帧降到 112 次/帧，对象分配、CPU、电流峰值全部减半。
# detrend 窗 9 行、GRAD_SPAN 8 行都远大于 2，位置精度几乎不受影响。
ROW_STEP = 2
MIN_STRENGTH = 4.0           # 刻线用灰度曲线：05 实测 sig 20~25，4.0 留足余量
ADAPTIVE_FLOOR = True
PROFILE_EMA = 0.45
WEAK_LINE_HINT = 8.0
LOST_HOLD_FRAMES = 8          # 加水瞬间信号起伏，丢线保持更久，避免闪 NO LINE

# ---------------- 对线（沿用 05 已实板验证参数） ----------------
TOL_PX = 3
MERGE_GAP_PX = 4.0
REQUIRE_SINGLE_LINE = False   # 单文件彩色版不再做双影判定（05 实物双影 <4px 无意义）
ARROW_INVERT = False
SMOOTH_ALPHA = 0.4
HIST_LEN = 5

# ---------------- 液面识别（彩色 a 通道 · 梯度/阶跃检测） ----------------
# delta = DELTA_SIGN * (y_m - y_line)，约定 delta > 0 = 液面还低于刻线 -> ADD
# 实拍定案：用户确认「液面在刻度线下方一点点，加水后往上靠近刻线」，
# 即画面里 y_m > y_line 且加水时 y_m 减小 -> y_m-y_line 为正且单调变小。
# 故取 +1：远处 ADD -> SLOW ADD -> 贴线 DONE -> 越线 OVER。
# （早先按 VFLIP 推理取 -1 是错的，实板日志远处报 OVER、贴线才 DONE。）
DELTA_SIGN = 1

# ---- 液面搜索窗口（相对刻线，画面 y 坐标）----
# 用户实拍：刻线紧下方一点点就是液面；再往下是瓶颈→圆台过渡、瓶底反光、
# 滴嘴/线缆等强干扰。原先在整条 8~232 曲线上取「最强」阶跃、窗口宽到
# ±160px，必然抓到下方那些（日志 delta 在 +50 与 -8 之间乱跳就是证据）。
# 改用窄窗口把下方干扰**物理排除**，定容全程液面只在刻线附近几十 px 内动。
LIQ_Y_ABOVE = 40              # 允许液面在刻线上方（判 OVER / 符号校准余量）
LIQ_Y_BELOW = 40              # 允许液面在刻线下方；更下方的圆台/反光一律不看
LIQ_NEAREST = True            # 窗口内取「离刻线最近」的合格阶跃；
                              # 真液面就在刻线旁，取最强容易被反光抢走
ROI_ENABLED = True            # 掉线排查时改 False = 退回全局搜索做二分
MIN_LIQ_GAP = 2               # |y_m - y_line| < 2 才视为与刻线合拢。
                              # 原 4px 会在液面距刻线 3~4px 时既被排除、
                              # 又满足不了三带合拢判据，形成贴线盲区

# ---- 掉线定位开关（默认全关，不改变已验证的运行路径）----
STAGE_TRACE = False           # True: 每帧打印 A/B/C/D/E，死机时最后一个字母即定位
FRAME_DELAY_MS = 0            # >0: 帧间延时(ms)，怀疑 USB 供电/IDE 心跳时试 50

# a 通道阶跃检测：GRAD_SPAN 行内的通道值差 |p[i+SPAN]-p[i]| 就是阶跃强度。
# 08 实测液面阶跃 span-8 差约 8~12，背景缓变/噪声 < 3.5，阈值 4.0 分得开。
GRAD_SPAN = 8
MIN_LIQ_GRAD = 4.0
LIQ_SMOOTH_ALPHA = 0.35       # delta 一阶低通，抑制液面晃动
STABLE_FRAMES = 3
MERGE_HOLD_FRAMES = 5         # 液面偶发丢帧时短暂保持合拢态（约 0.7s），
                              # 原 20 帧在 aligned 常驻 True 后会造成假 DONE
EMPTY_AS_ADD = True           # 空瓶 / 液面在视野外时也显示 ADD

MEN_CURVE_PX = 1.2            # 合拢判定：单带弯曲量（灰度三带，沿用 05）

# 状态阈值（单位 px，按 delta）
ADD_SLOW_PX = 12              # delta > 12 -> ADD；3 < delta <= 12 -> SLOW ADD
OVER_PX = -3                  # delta < -3 -> OVER

# ---------------- 寻线门控（沿用 05） ----------------
LINE_K = 8
LOCK_FRAMES = 3
LOCK_WIN = 6
LOCK_LOST_MAX = 15            # 加水时液面反光会让刻线峰短暂消失，别轻易解锁
# 定容工况：对好线后相机固定，刻线是印刷在瓶上的固定线。
# 旧逻辑每帧把 LOCK["y"] 更新成当帧选中的峰，加水后瓶颈多出液面这条线，
# 锁定值被一点点带跑（实板 yl 在 101~130 来回跳、aligned 基本 False）。
# 冻结后 err 恒定 -> aligned 常驻 True -> 液面门控持续开、delta 连续输出。
LOCK_FREEZE = True
SEEK_NEAR_PX = 60

# ---------------- 串口 / 显示 ----------------
PRINT_EVERY = 15
PRINT_WARMUP = 3
SHOW_LIQ_MARK = True

# ---------------- 稳定性诊断（跑几秒掉线时先用这组） ----------------
# 每帧 224 行 × 2 通道 statistics 会产生大量临时对象；RGB565 图上的
# draw_arrow / draw_string(scale=2) 也是可疑的固件路径。先全部降载，
# 只保留 LCD 层横线 + 串口输出，稳住后再逐项改回 True。
DRAW_ON_IMAGE = False        # 关掉图像层叠加（箭头/大字/标签），避免 RGB565 draw_* hard fault
LCD_TEXT = False             # 每帧 lcd.draw_string 尚未实板长跑验证，先关；稳住后逐个打开
GC_EVERY = 1                 # 每帧 gc.collect()，缓解 K210 堆碎片导致的复位
SHOW_MEM = True              # f= 行打印 free heap，肉眼判断内存是否持续下降

# ---------------- 颜色（RGB565 整数，实板验证画图吃 int） ----------------
def rgb565(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


LCD_RED = rgb565(255, 0, 0)
LCD_GREEN = rgb565(0, 255, 0)
LCD_YELLOW = rgb565(255, 220, 0)
LCD_CYAN = rgb565(0, 220, 220)
LCD_WHITE = 0xFFFF
LCD_BLACK = 0x0000

# 实际采样区：左右内缩，避开瓶颈两侧深色玻璃壁
AX = ROI_X + (NECK_MARGIN if SKIP_NECK_WALLS else 0)
AW = ROI_W - (2 * NECK_MARGIN if SKIP_NECK_WALLS else 0)

# ==================== 基础算法 ====================
CENTER_Y = 120


def _mem_free():
    try:
        return gc.mem_free()
    except Exception:
        return -1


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


STAT_WARN = {"done": False}
EMA_WARN = {"done": False}


def _ema_diag(tag, i, cur, prev):
    """EMA 里出现非数值时，只报一次，带索引与真实类型。"""
    if EMA_WARN["done"]:
        return
    EMA_WARN["done"] = True
    print("[ema] %s i=%d cur=%s %s | prev=%s %s"
          % (tag, i, repr(cur), type(cur), repr(prev), type(prev)))


def _merge_ema(old, new, a, tag):
    """就地更新 EMA；任何非数值都强制成 float，绝不让它进乘法。"""
    for i in range(len(new)):
        x, y = new[i], old[i]
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            _ema_diag(tag, i, x, y)
            x = _num(x, tag + "_cur")
            y = _num(y, tag + "_prev")
        old[i] = a * x + (1 - a) * y
    return old


def _num(v, name):
    """把统计值强制变成 float；字符串/None/异常一律 0.0 并只警告一次。
    防止非数值混入后续乘法（实板报过 float * '' 的 TypeError）。"""
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(v)
    except Exception:
        if not STAT_WARN["done"]:
            STAT_WARN["done"] = True
            print("[warn] stat %s non-numeric: %s %s -> 0.0"
                  % (name, type(v), repr(v)))
        return 0.0


def _read_stat(s, name, idx):
    """官方文档：RGB565 statistics 的 LAB 字段是方法（加括号），
    旧固件可能是属性或索引。三种形态都兼容，且保证返回 float。"""
    v = None
    try:
        v = getattr(s, name)
        if callable(v):
            v = v()
        return _num(v, name)
    except Exception:
        pass
    try:
        return _num(s[idx], name + "[idx]")
    except Exception:
        return 0.0


def _safe_idx(s, i):
    try:
        return repr(s[i])
    except Exception:
        return "<no index>"


def row_profiles(img, x, w, y0, y1):
    """一张 RGB565 图同时出两条曲线，不做任何图像转换。

    实板 [diag] mean_rgb=67(LAB L, 0~100) / mean_gray=162(0~255)，
    只是量纲差 L_TO_GRAY 倍。早期每帧 to_grayscale(copy=True) 会分配
    约 300KB，f=2 起失败并把 K210 堆打碎导致 hard fault；现在只用
    mean()*L_TO_GRAY 归一化，零额外大块内存。
    """
    pg, pa = [], []
    g = 0.0
    a = 0.0
    for y in range(y0, y1):
        if (y - y0) % ROW_STEP == 0:
            try:
                s = img.get_statistics(roi=(x, y, w, 1))
                g = _read_stat(s, "mean", 0) * L_TO_GRAY
                a = _read_stat(s, "a_mean", 8)
            except Exception:
                g = 0.0
                a = 0.0
        # 非采样行复用上一行的值，曲线长度不变，Y0+索引 的换算全部保持
        pg.append(g)
        pa.append(a)
    return pg, pa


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


def signed_peaks(d, k=3, gap=3, floor=6.0):
    """单极性寻线（沿用 05/03 已实板验证的做法）：
    按主峰极性翻正后只找同号局部极大，避免多候选互相抢位置。"""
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
        ok = True
        for j, _ in out:
            if abs(i - j) < gap:
                ok = False
                break
        if ok:
            out.append((i, v))
            if len(out) >= k:
                break
    return out, sd, sign


def window_peaks(img, x, w, ya, yb, sign):
    """窗口内同极性局部极大（用 L 归一化后的亮度曲线）。"""
    if img is None or yb - ya < 5:
        return []
    q = row_profiles(img, x, w, ya, yb)[0]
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
    best = cands[0]
    for t in cands[1:]:
        if abs(t[0] - center) < abs(best[0] - center):
            best = t
    return best


def band_x():
    bw = max(4, AW // 5)
    return bw, (AX + AW // 5 - bw // 2,
                AX + 4 * AW // 5 - bw // 2)


def tri_band(img, y, sign):
    """三带形状测量（亮度曲线，合拢判定用）。返回 dict 或 None。
    curve > 0 -> 物理下凹（凹液面）。"""
    if img is None:
        return None
    bw, bands = band_x()
    l = local_peak(img, bands[0], bw, y, sign, 8)
    r = local_peak(img, bands[1], bw, y, sign, 8)
    if l is None or r is None:
        return None
    yl, yr = l[0], r[0]
    curve = -1.0 * (y - (yl + yr) / 2.0)   # VFLIP=True 时下方即物理下方
    return {"yL": yl, "yR": yr, "curve": curve}

# ==================== 刻线（灰度，沿用 05） ====================
LOCK = {"y": None, "hits": 0, "lost": 0}
HOLD = {"y": None, "n": 0}


def reset_lock():
    LOCK["y"] = None
    LOCK["hits"] = 0
    LOCK["lost"] = 0
    HOLD["y"] = None
    HOLD["n"] = 0


def find_line(img, cy, ema_g=None, ema_a=None):
    """第一阶段：只寻刻线（L 归一化亮度曲线），液体完全不参与。
    返回 (line_dict, ema_g, ema_a)；line_dict 里带上 a 通道曲线给液面用。"""
    global CENTER_Y
    CENTER_Y = cy

    pg, pa = row_profiles(img, AX, AW, Y0, Y1)
    if PROFILE_EMA > 0:
        if ema_g is None or len(ema_g) != len(pg):
            ema_g = list(pg)
        else:
            _merge_ema(ema_g, pg, PROFILE_EMA, "g")
        if ema_a is None or len(ema_a) != len(pa):
            ema_a = list(pa)
        else:
            _merge_ema(ema_a, pa, PROFILE_EMA, "a")
        pg, pa = ema_g, ema_a
    d = detrend(pg, TREND_WIN)
    floor = adaptive_floor(d)
    pk, sd, sign = signed_peaks(d, LINE_K, PEAK_GAP, floor)
    ys = [Y0 + subpixel(sd, i) for i, _ in pk]

    y_line = None
    if LOCK["y"] is not None:
        near = [y for y in ys if abs(y - LOCK["y"]) <= LOCK_WIN]
        if near:
            # ★ 冻结：只用「LOCK 附近还有峰」来续命，绝不让当帧峰把锁定值带跑。
            if LOCK_FREEZE:
                y_line = LOCK["y"]
            else:
                y_line = min(near, key=lambda y: abs(y - LOCK["y"]))
                LOCK["y"] = y_line
            LOCK["lost"] = 0
            HOLD["y"] = y_line
            HOLD["n"] = 0
        else:
            LOCK["lost"] += 1
            if LOCK["lost"] > LOCK_LOST_MAX:
                reset_lock()
                nc = [y for y in ys if abs(y - cy) <= SEEK_NEAR_PX]
                y_line = (min(nc, key=lambda y: abs(y - cy))
                          if nc else None)
            else:
                y_line = LOCK["y"]
    elif ys:
        near_cy = [y for y in ys if abs(y - cy) <= SEEK_NEAR_PX]
        if near_cy:
            # 只认中心附近的峰：刻线要靠移动相机对到画面中心。
            y_line = min(near_cy, key=lambda y: abs(y - cy))
            HOLD["y"] = y_line
            HOLD["n"] = 0
        elif HOLD["y"] is not None and HOLD["n"] < LOST_HOLD_FRAMES:
            # 没有近峰时保持上次位置，绝不用远处强峰顶替
            # （旧行为 ys[0] 会让 err 乱跳到 ±85、lock 永远锁不上）。
            HOLD["n"] += 1
            y_line = HOLD["y"]
        else:
            y_line = None
        if y_line is not None and abs(y_line - cy) <= TOL_PX:
            LOCK["hits"] += 1
            if LOCK["hits"] >= LOCK_FRAMES:
                LOCK["y"] = y_line
                LOCK["lost"] = 0
        else:
            LOCK["hits"] = 0
    elif HOLD["y"] is not None and HOLD["n"] < LOST_HOLD_FRAMES:
        HOLD["n"] += 1
        y_line = HOLD["y"]

    signal = pk[0][1] if pk else 0.0
    return {
        "rng": (max(pg) - min(pg)) if pg else 0.0,
        "y_line": y_line,
        "err": (y_line - cy) if y_line is not None else 0.0,
        "signal": signal,
        "floor": floor,
        "sign": sign,
        # 副本：line["pa"] 曾与跨帧 ema_a 共享同一 list，
        # 任何下游写入都会污染下一帧的 EMA（实板第 4 帧炸在这里）。
        "p": list(pg),
        "pa": list(pa),
        "peaks": ys,
        "locked": LOCK["y"] is not None,
        "held": HOLD["n"] > 0,
    }, ema_g, ema_a

# ==================== 液面（a 通道梯度/阶跃，本版核心改动） ====================
def find_liquid(img, line):
    """第二阶段：刻线附近窄窗口内，在 a 通道曲线上做**阶跃**检测。

    08 实板证明液面只在 a 色度通道可见（灰度梯度 1.0，a 通道 2.7~5.5），
    且是阶跃不是局部峰。本版核心是 **ROI 隔离**：真液面就在刻线上下
    几十 px 内，而下方瓶颈→圆台过渡、瓶底反光是强得多的干扰。用相对
    刻线的 [LIQ_Y_ABOVE, LIQ_Y_BELOW] 窗口把它们物理排除，再取离刻线
    最近的合格阶跃；旧版全曲线取「最强」必然抓到下方反光。

    返回 best dict 或 None。**不创建候选列表**：边扫描边保留最优，
    每帧最多 1 个 dict，保持 f=225 稳定版的对象分配量。
    """
    y_line = line["y_line"]
    pa = line["pa"]
    n = len(pa)
    if y_line is None or n < GRAD_SPAN + 2:
        return None
    if ROI_ENABLED:
        ya = max(Y0, int(y_line) - LIQ_Y_ABOVE)
        yb = min(Y1, int(y_line) + LIQ_Y_BELOW)
    else:
        ya, yb = Y0, Y1     # 二分排查：退回全局搜索
    # 梯度曲线：强度用 GRAD_SPAN 行窗口差（陡峭阶跃一整段都是强梯度）
    g = [pa[i + GRAD_SPAN] - pa[i] for i in range(n - GRAD_SPAN)]
    cand = []
    for i in range(1, len(g) - 1):
        v = g[i]
        if abs(v) >= abs(g[i - 1]) and abs(v) >= abs(g[i + 1]) \
                and abs(v) >= MIN_LIQ_GRAD:
            cand.append((i, v))
    cand.sort(key=lambda t: -abs(t[1]))
    best = None
    for i, v in cand:
        # 位置细化：窗口内单行最大落差处才是真实边界
        j, gd_best = i, 0.0
        for k in range(i, min(i + GRAD_SPAN, n - 1)):
            d1 = pa[k + 1] - pa[k]
            if abs(d1) > abs(gd_best):
                gd_best = d1
                j = k
        lo = max(1, j - 2)
        hi = min(n - 1, j + 3)
        gd = [pa[k + 1] - pa[k] for k in range(lo, hi)]
        ji = j - lo
        sgn = 1.0 if gd_best > 0 else -1.0
        gds = [sgn * x for x in gd]
        off = subpixel(gds, ji) - ji
        y = Y0 + j + off
        # ★ 干扰抑制：窗口外（刻线下方远处的圆台/瓶底反光）一律丢弃
        if y < ya or y > yb:
            continue
        if abs(y - y_line) < MIN_LIQ_GAP:
            continue
        st = abs(v)
        if LIQ_NEAREST:
            better = (best is None or
                      abs(y - y_line) < abs(best["y"] - y_line))
        else:
            better = (best is None or st > best["strength"])
        if better:
            best = {"y": y, "strength": st,
                    "delta": DELTA_SIGN * (y - y_line)}
    return best


def analyze(img, cy, ema_g=None, ema_a=None, aligned=False):
    """主入口。aligned 传上一帧的对线结果，实现「先对线、后液面」门控。
    返回 (result_dict, new_ema_g, new_ema_a)。delta > 0 = 液面低于刻线 -> ADD。"""
    line, ema_g, ema_a = find_line(img, cy, ema_g, ema_a)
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
            # 合拢：液面与刻线重合，灰度三带弯曲判定（沿用 05）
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
        "rng": line["rng"],
        "conf": min(100.0, 100.0 * signal / max(line["floor"], 1e-6)),
        "curve": curve,
        "merged": merged,
        "locked": line["locked"],
        "held": line["held"],
        "items": line["peaks"],
    }, ema_g, ema_a

# ==================== 显示 ====================
W = 320
H = 240
CY = 120
LCD_W = 320
LCD_H = 240
INK = LCD_WHITE
BG_INK = LCD_BLACK
HAS_FILL = False
HAS_STR = False
FILL_INT = True


def probe_lcd():
    global LCD_W, LCD_H, HAS_FILL, HAS_STR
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
    for tag, col in (("rgb565-int", LCD_RED), ("rgb-tuple", (255, 0, 0))):
        try:
            lcd.fill_rectangle(0, 0, 2, 2, col)
            HAS_FILL = True
            print("[lcd] fill_rectangle OK (%s)" % tag)
            break
        except Exception as e:
            print("[lcd] fill_rectangle %s failed -> %s" % (tag, e))
    for tag, pair in (("rgb565-int", (LCD_GREEN, LCD_BLACK)),
                      ("rgb-tuple", ((0, 255, 0), (0, 0, 0)))):
        try:
            lcd.draw_string(2, 2, " ", pair[0], pair[1])
            HAS_STR = True
            print("[lcd] draw_string OK (%s)" % tag)
            break
        except Exception as e:
            print("[lcd] draw_string %s failed -> %s" % (tag, e))
    print("[lcd] %dx%d fill_rect=%s draw_string=%s" % (w, h, HAS_FILL, HAS_STR))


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


def probe_ink(img):
    """图像层画线颜色探测：RGB565 图优先 rgb565-int。"""
    for ink in (LCD_WHITE, (255, 255, 255), 255):
        try:
            img.draw_line(0, 0, 1, 0, color=ink)
            return ink
        except Exception:
            continue
    return 255


def init():
    global W, H, CY, INK, BG_INK
    print("==== volumetric COLOR v4.0 ====")
    probe_lcd()
    sensor.reset()
    sensor.set_framesize(sensor.QVGA)
    try:
        sensor.set_pixformat(sensor.RGB565)
    except Exception as e:
        print("[sensor] RGB565 failed -> %s" % e)
    try:
        sensor.set_auto_gain(AUTO_GAIN)
        sensor.set_auto_exposure(AUTO_EXPOSURE)
        sensor.set_auto_whitebal(AUTO_WB)
    except Exception as e:
        print("[sensor] auto settings skipped -> %s" % e)
    apply_mirror()
    sensor.skip_frames(time=300)
    t = sensor.snapshot()
    try:
        lcd.display(t)
        print("[display] OK -> rgb565_direct (COLOR)")
    except Exception as e:
        print("[display] direct failed -> %s" % e)
    sensor.skip_frames(time=1500)
    d0 = sensor.snapshot()
    W, H = d0.width(), d0.height()
    CY = H // 2
    INK = probe_ink(d0)
    BG_INK = LCD_BLACK if isinstance(INK, int) else (0, 0, 0)
    # 启动诊断：只打印 statistics 形态，不做任何图像转换。
    try:
        s0 = sensor.snapshot().get_statistics(roi=(AX, CY, AW, 1))
        m = getattr(s0, "mean", None)
        am = getattr(s0, "a_mean", None)
        if callable(m):
            m = m()
        if callable(am):
            am = am()
        print("[diag] mean_rgb=%s -> L*%.1f=%.1f | a_mean=%s %s | "
              "s[0]=%s | s[8]=%s | no gray copy"
              % (repr(m), L_TO_GRAY, _num(m, "mean") * L_TO_GRAY,
                 repr(am), type(am), _safe_idx(s0, 0), _safe_idx(s0, 8)))
    except Exception as e:
        print("[diag] stat probe failed -> %s" % e)
    print("[cfg] display=rgb565_direct ink=%s" % (INK,))
    print("[cfg] image=%dx%d center=%d sample x=%d w=%d tol=%d"
          % (W, H, CY, AX, AW, TOL_PX))
    print("[cfg] liquid: a-channel step, GRAD_SPAN=%d MIN_LIQ_GRAD=%.1f "
          "DELTA_SIGN=%d ADD_SLOW_PX=%d"
          % (GRAD_SPAN, MIN_LIQ_GRAD, DELTA_SIGN, ADD_SLOW_PX))
    print("[cfg] liquid ROI: y_line-%d..y_line+%d nearest=%s "
          "(下方圆台/瓶底反光被排除)"
          % (LIQ_Y_ABOVE, LIQ_Y_BELOW, LIQ_NEAREST))
    print("[cfg] LOCK_FREEZE=%s LOST_MAX=%d HOLD=%d MERGE_HOLD=%d "
          "(对好线后刻线位置固定，加水不再抢峰)"
          % (LOCK_FREEZE, LOCK_LOST_MAX, LOST_HOLD_FRAMES, MERGE_HOLD_FRAMES))
    print("[cfg] STABILITY DIAG: DRAW_ON_IMAGE=%s LCD_TEXT=%s GC_EVERY=%d "
          "SHOW_MEM=%s L_TO_GRAY=%.1f ROW_STEP=%d ROI=%s STAGE=%s DELAY=%d "
          "free=%d"
          % (DRAW_ON_IMAGE, LCD_TEXT, GC_EVERY, SHOW_MEM, L_TO_GRAY,
             ROW_STEP, ROI_ENABLED, STAGE_TRACE, FRAME_DELAY_MS, _mem_free()))
    if not DRAW_ON_IMAGE:
        print("[hint] image overlay OFF -> only LCD color lines + serial; "
              "set DRAW_ON_IMAGE=True to restore arrows/big text")
    print("[hint] line uses L*%.1f curve; liquid uses a-chroma step" % L_TO_GRAY)
    print("[hint] add water: delta must decrease toward 0; "
          "if it increases, set DELTA_SIGN=-1")
    print("[hint] AWB off for stable chroma; auto exp/gain stay on")
    if abs(LCD_H - H) > 4:
        print("[warn] LCD height %d != image height %d" % (LCD_H, H))
    return CY


def draw_hline(img, y, thickness, ink=None):
    fg = INK if ink is None else ink
    try:
        img.draw_line(0, y, img.width() - 1, y, color=fg, thickness=thickness)
    except Exception:
        pass


def label(img, x, y, text, ink=None):
    fg = INK if ink is None else ink
    try:
        img.draw_rectangle(x - 2, y - 2, len(text) * 8 + 6, 14,
                           color=BG_INK, thickness=1, fill=True)
        img.draw_string(x, y, text, color=fg, scale=1)
    except Exception:
        pass


def label_big(img, x, y, text):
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
    """只用三条线段画箭头，不再尝试 img.draw_arrow()。

    部分 CanMV 固件在 RGB565 图上调用 img.draw_arrow 会 hard fault，
    Python 的 try/except 兜不住，表现就是 IDE 直接掉线、无 Traceback。
    """
    try:
        s = 1 if up else -1
        img.draw_line(cx, cy + s * 24, cx, cy, color=INK, thickness=3)
        img.draw_line(cx - 10, cy + s * 10, cx, cy, color=INK, thickness=3)
        img.draw_line(cx + 10, cy + s * 10, cx, cy, color=INK, thickness=3)
    except Exception:
        pass


def overlay(color, y, thickness):
    if not HAS_FILL:
        return False
    try:
        lcd.fill_rectangle(0, int(y) - 1, min(W, LCD_W), thickness, color)
        return True
    except Exception:
        return False


def big_text(text):
    if not HAS_STR:
        return False
    try:
        lcd.draw_string(W // 2 - 30, CY - 34, text,
                        LCD_GREEN if FILL_INT else (0, 255, 0),
                        LCD_BLACK if FILL_INT else (0, 0, 0))
        return True
    except Exception:
        return False

# ==================== 主程序 ====================
try:
    CY = init()
except Exception as e:
    import sys
    print("[fatal-init] %s" % e)
    try:
        sys.print_exception(e)
    except Exception:
        print(repr(e))
    print("[fatal-init] paste the Traceback lines from serial")
    raise

hist = []
smooth_err = 0.0
smooth_delta = None
ema_g = None
ema_a = None
stable = 0
merge_hold = 0
prev_aligned = False
frame = 0
display_fail = 0
clock_start = time.ticks_ms()


def choose_line_color(state):
    if state == "DONE":
        return LCD_GREEN if FILL_INT else (0, 255, 0)
    if state in ("ADD", "SLOW ADD"):
        return LCD_YELLOW if FILL_INT else (255, 220, 0)
    return LCD_RED if FILL_INT else (255, 0, 0)


while True:
    try:
        raw = sensor.snapshot()
        if STAGE_TRACE:
            print("A")          # A = snapshot 完成

        # 门控：上一帧对线结果传入，未对线时完全不做液面检测
        r, ema_g, ema_a = analyze(raw, CY, ema_g, ema_a, prev_aligned)
        if STAGE_TRACE:
            print("B")          # B = analyze（224 次 statistics + 可能的 find_liquid）完成

        # 1) err 平滑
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
        prev_aligned = aligned

        # 2) delta 平滑 + 状态机（与 05 相同）
        if r["delta"] is None:
            # 液面贴线（|差| < MIN_LIQ_GAP）时两个峰并成一个，find_liquid
            # 返回 None。用 ±ADD_SLOW_PX 覆盖平滑滞后造成的边界外情况；
            # MERGE_HOLD_FRAMES=5 限制保持时长，避免假 DONE。
            if smooth_delta is not None and \
                    -ADD_SLOW_PX <= smooth_delta <= ADD_SLOW_PX:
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

        dtxt = ("%+.1f" % smooth_delta) if smooth_delta is not None else "--"
        adtxt = ("%.1f" % abs(smooth_delta)) if smooth_delta is not None else "--"

        # 3) 图像层叠加（DRAW_ON_IMAGE=False 时整体跳过，做稳定性诊断）
        if DRAW_ON_IMAGE:
            draw_hline(raw, CY, 3 if green_ok else 1)
            if aligned and r["y_m"] is not None and SHOW_LIQ_MARK:
                draw_hline(raw, int(r["y_m"]), 1)
            if state == "SEEK" and valid:
                need_up = smooth_err < -TOL_PX
                if ARROW_INVERT:
                    need_up = not need_up
                draw_arrow(raw, W - 46, H // 2 - 12, need_up)
                label(raw, W - 78, H // 2 + 30,
                      "MOVE UP" if need_up else "MOVE DOWN")
            if state == "DONE":
                label_big(raw, W // 2 - 30, CY - 34, "YES")
            else:
                label_big(raw, 8, CY - 34, state)
            label(raw, 4, 4, "ERR %+d D %s S%.1f F%.1f"
                  % (int(smooth_err), dtxt, r["signal"], r["floor"]))
            label(raw, 4, 22, "%s  LOCK %s  LIQ %.1f"
                  % (state, "Y" if r["locked"] else "N", r["liq_signal"]))
            if state == "NO LINE":
                label(raw, 4, 40, "NO LINE FOUND - CHECK LIGHT")
            elif r["held"]:
                label(raw, 4, 40, "LINE HELD (SIGNAL DIP)")
            elif r["signal"] < WEAK_LINE_HINT:
                label(raw, 4, 40, "WEAK LINE")
            elif state == "NO LIQUID":
                label(raw, 4, 40, "NO MENISCUS - a-CHROMA STEP NOT FOUND")

        # 4) 刷底图（彩色直出）
        try:
            lcd.display(raw)
            display_fail = 0
            if STAGE_TRACE:
                print("C")      # C = lcd.display 完成
        except Exception as e:
            display_fail += 1
            print("[lcd] display failed (%d/3) -> %s" % (display_fail, e))
            if display_fail >= 3:
                print("[lcd] 3 consecutive failures, stopped")
                break

        # 5) LCD 层彩色叠加
        overlay(choose_line_color(state), CY, 3)
        if aligned and r["y_m"] is not None and SHOW_LIQ_MARK:
            overlay(LCD_YELLOW if FILL_INT else (255, 220, 0),
                    int(r["y_m"]), 2)
        if LCD_TEXT:
            big_text("YES" if green_ok else state)
        if STAGE_TRACE:
            print("D")          # D = LCD 层叠加完成

        frame += 1
        if GC_EVERY and frame % GC_EVERY == 0:
            gc.collect()
        if STAGE_TRACE:
            print("E")          # E = gc.collect 完成，本帧结束
        if FRAME_DELAY_MS > 0:
            time.sleep_ms(FRAME_DELAY_MS)
        if frame <= PRINT_WARMUP or frame % PRINT_EVERY == 0:
            dt = time.ticks_diff(time.ticks_ms(), clock_start)
            mem = _mem_free() if SHOW_MEM else -1
            print("f=%d err=%+.2f delta=%s ad=%s state=%s sig=%.1f liq=%.1f "
                  "floor=%.1f rng=%.1f lock=%s peaks=%d aligned=%s fps=%.1f "
                  "mem=%d yl=%.0f"
                  % (frame, smooth_err, dtxt, adtxt, state, r["signal"],
                     r["liq_signal"], r["floor"], r["rng"],
                     "Y" if r["locked"] else "N",
                     len(r["items"]), aligned,
                     1000.0 * frame / max(dt, 1), mem,
                     r["y_line"] if r["y_line"] is not None else 0.0))
    except Exception as e:
        import sys
        print("[fatal] %s" % e)
        try:
            sys.print_exception(e)
        except Exception:
            print(repr(e))
        print("[fatal] paste the Traceback lines from serial")
        break
