"""
vol_core.py - 定容视觉算法层（板子根目录）

职责：只读地分析一张灰度图，输出刻线位置、液面位置、delta 与置信度。
不 import sensor / lcd，方便在 PC 上用假图打桩验证。

相比 03_align_lcd.py 的两点关键扩展：
  1) both_peaks() 同时找暗带峰与亮带峰 —— 溶液颜色不定，极性可能反转
  2) tri_band() 用左/中/右三条列带的形状区分「水平刻线」与「下凹弯月面」
"""
import vol_config as C

CENTER_Y = 120


def median(v):
    s = sorted(v)
    return s[len(s) // 2]


def adaptive_floor(d):
    """按行曲线噪声(MAD)自适应峰阈值，弱刻线也能检出又不被噪声淹。"""
    if not C.ADAPTIVE_FLOOR or not d:
        return C.MIN_STRENGTH
    s = sorted(d)
    med = s[len(s) // 2]
    dev = sorted([abs(v - med) for v in d])
    noise = 1.4826 * dev[len(dev) // 2]
    return max(C.MIN_STRENGTH, 2.5 * noise)


def curvature_tol(y):
    """桶形畸变把直线弯成弧，离中心越远三带一致性容差越宽。"""
    return C.LOCAL_CONSIST + C.CURVATURE_COEF * abs(y - CENTER_Y)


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
                and vals[i] >= C.MIN_STRENGTH * 0.5):
            out.append((ya + subpixel(vals, i), vals[i]))
    return out


def local_peak(img, x, w, center, sign, half=8):
    """取离 center 最近的局部极大，返回 (亚像素行, 强度) 或 None。"""
    ya = max(C.Y0, int(center) - half)
    yb = min(C.Y1, int(center) + half + 1)
    cands = window_peaks(img, x, w, ya, yb, sign)
    if not cands:
        return None
    return min(cands, key=lambda t: abs(t[0] - center))


def band_x():
    bw = max(4, C.AW // 5)
    return bw, (C.AX + C.AW // 5 - bw // 2,
                C.AX + 4 * C.AW // 5 - bw // 2)


def tri_band(img, y, sign):
    """三带形状测量。返回 dict 或 None。

    flat 小 -> 水平直线（刻线）
    curve > 0 -> 物理下凹（凹液面，读最低点）；< 0 -> 上凸（读上缘）
    """
    bw, bands = band_x()
    l = local_peak(img, bands[0], bw, y, sign, C.LOCAL_HALF)
    r = local_peak(img, bands[1], bw, y, sign, C.LOCAL_HALF)
    if l is None or r is None:
        return None
    yl, yr = l[0], r[0]
    flat = max(abs(yl - y), abs(yr - y))
    curve = C.SIGN_Y * (y - (yl + yr) / 2.0)
    return {"yL": yl, "yR": yr, "flat": flat, "curve": curve}


def side_pair(img, x, w, ys, sign):
    """覆盖两个候选峰的窗口里找全部局部极大，给两个 center 各分配一个不同的峰。"""
    lo = max(C.Y0, int(min(ys[0], ys[1])) - C.LOCAL_HALF)
    hi = min(C.Y1, int(max(ys[0], ys[1])) + C.LOCAL_HALF + 1)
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
            r = local_peak(img, bx, bw, c, sign, C.LOCAL_HALF)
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

    p = row_profile(img, C.AX, C.AW, C.Y0, C.Y1)
    if C.PROFILE_EMA > 0:
        if ema is None or len(ema) != len(p):
            ema = list(p)
        else:
            a = C.PROFILE_EMA
            for i in range(len(p)):
                ema[i] = a * p[i] + (1 - a) * ema[i]
        p = ema
    d = detrend(p, C.TREND_WIN)
    floor = adaptive_floor(d)
    pk, sd, sign = signed_peaks(d, C.LINE_K, C.PEAK_GAP, floor)
    ys = [C.Y0 + subpixel(sd, i) for i, _ in pk]

    y_line = None
    two_lines = False
    gap_px = None

    if LOCK["y"] is not None:
        near = [y for y in ys if abs(y - LOCK["y"]) <= C.LOCK_WIN]
        if near:
            y_line = min(near, key=lambda y: abs(y - LOCK["y"]))
            LOCK["y"] = y_line
            LOCK["lost"] = 0
            HOLD["y"] = y_line
            HOLD["n"] = 0
        else:
            LOCK["lost"] += 1
            if LOCK["lost"] > C.LOCK_LOST_MAX:
                reset_lock()
                y_line = ys[0] if ys else None
            else:
                y_line = LOCK["y"]
    elif ys:
        # 液面 / 反光常比蚀刻刻线强得多，绝不能盲取「最强峰」当刻线。
        # 对线的目标就是把刻线移到画面中心，故优先取中心附近、离中心最近的峰。
        near_cy = [y for y in ys if abs(y - cy) <= C.SEEK_NEAR_PX]
        y_line = (min(near_cy, key=lambda y: abs(y - cy))
                  if near_cy else ys[0])
        # 实物双影分离量常 <4px，硬做双影判定反而会互相打架，这里不再做。
        if abs(y_line - cy) <= C.TOL_PX:
            LOCK["hits"] += 1
            if LOCK["hits"] >= C.LOCK_FRAMES:
                LOCK["y"] = y_line
                LOCK["lost"] = 0
        else:
            LOCK["hits"] = 0
        HOLD["y"] = y_line
        HOLD["n"] = 0
    elif HOLD["y"] is not None and HOLD["n"] < C.LOST_HOLD_FRAMES:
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
    thr = max(C.MIN_LIQ_STRENGTH, floor * C.LIQ_FLOOR_RATIO)
    cands = both_peaks(p, d, thr, C.PEAK_GAP, C.K_PEAKS)
    sd_pos, sd_neg = d, [-v for v in d]
    best = None
    for idx, st, sg in cands:
        sd = sd_pos if sg > 0 else sd_neg
        y = C.Y0 + subpixel(sd, idx)
        off = C.DELTA_SIGN * (y - y_line)
        # |off| 太小 = 与刻线合拢（交给 merged 处理）；
        # 负值允许到 MIN_LIQ_NEG，用来判 OVER；更远的反向反光一律排除。
        if abs(off) < C.MIN_LIQ_GAP:
            continue
        if off < C.MIN_LIQ_NEG or off > C.MAX_LIQ_GAP:
            continue
        if st < thr:
            continue
        if C.LIQ_NEAREST:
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
            if curve >= C.MEN_CURVE_PX and abs(y_line - cy) <= 2 * C.TOL_PX:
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
        "items": line["peaks"],
    }, ema
