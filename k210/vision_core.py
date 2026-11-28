"""
vision_core.py - K210 视觉核心（颜色无关，教学级精度）

思路：不做目标检测、不用 KPU。把瓶颈 ROI 压成「行均值曲线」，取 |去趋势后曲线|
     的极值（暗带、亮带一视同仁 -> 溶液换颜色不用改阈值），再用左/中/右三条
     列带在同一高度的峰位做三点二次拟合，靠二次项 a 区分「水平刻线」与
     「下凹弯月面」，最后抛物线插值取亚像素位置。

性能关键：按行调用固件 C 实现的 img.get_statistics(roi=...) 取均值，
         绝不在 MicroPython 里逐像素双循环（320x240 会掉到个位数帧率）。
         若该 API 不存在，_row_mean 会自动降级到 copy() 或逐像素（慢）。

TODO：ROI、阈值、曝光时间必须按 00_check_board.py 的输出和实拍图调整。
"""
import sensor

# 唯一配置源是 config.py；单独上传本文件时回退到内置默认值。
try:
    from config import VISION as CFG
except ImportError:
    CFG = {
        "roi": (96, 8, 128, 224),
        "trend_win": 21,
        "top_k": 4,
        "peak_gap": 8,
        "match_px": 14,
        "flat_max_a": 0.6,
        "u_shape_min_a": 1.2,
        "min_strength": 6.0,
        "meniscus": "lower",
        "exposure_mode": "auto",
        "auto_gain": True,
        "auto_whitebal": True,
        "exposure_us": 20000,
        "auto_exposure_warmup": True,
        "min_image_mean": 50.0,
        "target_mean_range": (50.0, 180.0),
        "min_contrast_stdev": 20.0,
        "max_uniformity_ratio": 3.0,
        "warmup_ms": 2000,
        "vflip": False,
        "hmirror": False,
    }

_backend = None   # "stats" / "copy" / "pixel"，首次调用自动探测


def _try(fn, label):
    try:
        fn()
        return True
    except Exception as e:
        print("[vision] %s unsupported: %s" % (label, e))
        return False


def init_sensor(cfg=CFG):
    """按 config 的 exposure_mode 设置成像，并做亮度 + 均匀性自检。

    实测（00_check_board v2.1 扫描表）：CanMV 上「固定曝光 + auto_gain=OFF」
    无论 5000~80000us 都只有 mean 0~22，完全不可用；只有「自动曝光 + 自动增益」
    能到 mean≈83。因此默认走 auto 模式，靠固定光源 / 遮光罩和 01 的
    brightness drift 测试保证帧间稳定，而不是靠锁死传感器寄存器。
    """
    sensor.reset()
    sensor.set_pixformat(sensor.GRAYSCALE)
    sensor.set_framesize(sensor.QVGA)

    mode = cfg.get("exposure_mode", "auto")
    auto_gain = cfg.get("auto_gain", True)
    _try(lambda: sensor.set_auto_gain(auto_gain), "set_auto_gain")
    _try(lambda: sensor.set_auto_whitebal(cfg.get("auto_whitebal", True)),
         "set_auto_whitebal")

    if mode == "auto":
        _try(lambda: sensor.set_auto_exposure(True), "set_auto_exposure(auto)")
    else:
        if cfg.get("auto_exposure_warmup", True):
            _try(lambda: sensor.set_auto_exposure(True), "AE warmup")
            sensor.skip_frames(time=800)
        exp = cfg.get("exposure_us", 20000)
        if not _try(lambda: sensor.set_auto_exposure(False, exposure_us=exp),
                    "set_auto_exposure(exposure_us)"):
            _try(lambda: sensor.set_auto_exposure(False, exposure=exp),
                 "set_auto_exposure(exposure)")

    _try(lambda: sensor.set_vflip(cfg["vflip"]), "set_vflip")
    _try(lambda: sensor.set_hmirror(cfg["hmirror"]), "set_hmirror")
    sensor.skip_frames(time=cfg.get("warmup_ms", 2000))

    try:
        img = sensor.snapshot()
        m = img.get_statistics().mean()
        lo, hi = cfg.get("target_mean_range", (50.0, 180.0))
        floor = cfg.get("min_image_mean", 50.0)
        try:
            sd = img.get_statistics().stdev()
        except Exception:
            sd = 0.0
        print("[vision] mode=%s gain=%s  mean=%.1f stdev=%.1f  pixel(160,120)=%s"
              % (mode, auto_gain, m, sd, img.get_pixel(160, 120)))
        if m <= floor:
            print("[vision] 画面偏暗：加稳定补光（台灯 + A4 白纸漫射）/ 检查镜头盖")
        elif m >= 245:
            print("[vision] 画面过曝：加遮光罩或降低光源亮度")
        else:
            print("[vision] 亮度 %s（目标 %.0f~%.0f）"
                  % ("达标" if lo <= m <= hi else "可用但偏低", lo, hi))
        if sd < cfg.get("min_contrast_stdev", 20.0):
            print("[vision] 对比度不足：检查是否对焦虚了 / 场景太均匀")
        pts = [(20, 20), (160, 20), (300, 20), (20, 220), (160, 220), (300, 220)]
        vals = [img.get_pixel(x, y) for x, y in pts]
        top = sum(vals[:3]) / 3.0
        bot = sum(vals[3:]) / 3.0
        ratio = max(top, bot) / max(min(top, bot), 1.0)
        limit = cfg.get("max_uniformity_ratio", 3.0)
        print("[vision] 均匀性 top=%.1f bottom=%.1f ratio=%.1f (上限 %.1f)"
              % (top, bot, ratio, limit))
        if ratio > limit:
            print("[vision] 光照严重不均：改面光源 + 漫射板，别用单点光")
    except Exception as e:
        print("[vision] brightness check skipped: %s" % e)
    return sensor


def _row_mean(img, x, y, w):
    """取第 y 行 [x, x+w) 的灰度均值，自动选择固件支持的后端。"""
    global _backend
    if _backend in (None, "stats"):
        try:
            st = img.get_statistics(roi=(x, y, w, 1))
            _backend = "stats"
            return st.mean()
        except Exception:
            if _backend is None:
                _backend = "copy"
    if _backend in (None, "copy"):
        try:
            st = img.copy(roi=(x, y, w, 1)).get_statistics()
            _backend = "copy"
            return st.mean()
        except Exception:
            _backend = "pixel"
            print("[vision] get_statistics 不可用，降级逐像素（帧率会很低）")
    total = 0
    for i in range(x, x + w):
        total += img.get_pixel(i, y)
    return float(total) / w


def row_profile(img, x, w, y0, y1):
    """一维行亮度曲线，索引 i 对应绝对行 y0+i。"""
    return [_row_mean(img, x, y, w) for y in range(y0, y1)]


def detrend(p, win=21):
    """减去局部滑动均值，消除照明渐变；保留细线/液面这类局部特征。"""
    n = len(p)
    half = win // 2
    out = [0.0] * n
    for i in range(n):
        a = i - half if i - half > 0 else 0
        b = i + half + 1 if i + half + 1 < n else n
        out[i] = p[i] - sum(p[a:b]) / (b - a)
    return out


def top_peaks(d, k=4, gap=8, min_strength=None):
    """|d| 的局部极大值，非极大抑制后取前 k 个，返回 [(idx, strength), ...]。"""
    floor = CFG["min_strength"] if min_strength is None else min_strength
    cand = []
    for i in range(1, len(d) - 1):
        v = abs(d[i])
        if v >= abs(d[i - 1]) and v >= abs(d[i + 1]):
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
    return out


def subpixel(d, i):
    """对 |d| 在峰附近做抛物线拟合，返回亚像素索引偏移。"""
    if i <= 0 or i >= len(d) - 1:
        return float(i)
    a0, a1, a2 = abs(d[i - 1]), abs(d[i]), abs(d[i + 1])
    den = a0 - 2 * a1 + a2
    if abs(den) < 1e-9:
        return float(i)
    off = 0.5 * (a0 - a2) / den
    if off < -1.0 or off > 1.0:
        off = 0.0
    return i + off


def _band_specs(cfg):
    x0, y0, w, h = cfg["roi"]
    bw = max(4, w // 5)
    centers = (x0 + w // 5, x0 + w // 2, x0 + 4 * w // 5)
    return [(c - bw // 2, bw) for c in centers]


def _bands(img, cfg):
    x0, y0, w, h = cfg["roi"]
    out = []
    for bx, bw in _band_specs(cfg):
        p = row_profile(img, bx, bw, y0, y0 + h)
        d = detrend(p, cfg["trend_win"])
        out.append((d, top_peaks(d, cfg["top_k"], cfg["peak_gap"],
                                 cfg["min_strength"])))
    return out


def _nearest(peaks, idx, maxdist):
    best = None
    for i, v in peaks:
        if abs(i - idx) <= maxdist and (best is None or abs(i - idx) < abs(best[0] - idx)):
            best = (i, v)
    return best


def _candidates(bands, cfg):
    """把三带峰位就近配成候选组，用二次项 a 分类。"""
    y0 = cfg["roi"][1]
    (dl, pl), (dm, pm), (dr, pr) = bands
    out = []
    for im, sm in pm:
        left = _nearest(pl, im, cfg["match_px"])
        right = _nearest(pr, im, cfg["match_px"])
        if left is None or right is None:
            continue
        yl = y0 + subpixel(dl, left[0])
        ym = y0 + subpixel(dm, im)
        yr = y0 + subpixel(dr, right[0])
        # 归一化 x = (-1, 0, 1)：y = a*x^2 + b*x + c
        c = ym
        b = (yr - yl) / 2.0
        a = (yl + yr - 2.0 * ym) / 2.0
        vertex_x = -b / (2.0 * a) if abs(a) > 1e-6 else None
        vertex_y = c - b * b / (4.0 * a) if abs(a) > 1e-6 else c
        strength = (sm + left[1] + right[1]) / 3.0
        if abs(a) <= cfg["flat_max_a"]:
            kind, y = "line", c
        elif a <= -cfg["u_shape_min_a"] and vertex_x is not None and abs(vertex_x) <= 1.5:
            kind, y = "meniscus_lower", vertex_y      # 图像 y 向下：中间更低=凹液面
        elif a >= cfg["u_shape_min_a"] and vertex_x is not None and abs(vertex_x) <= 1.5:
            kind, y = "meniscus_upper", vertex_y
        else:
            continue
        out.append({"kind": kind, "y": y, "a": a, "strength": strength,
                    "band_y": (yl, ym, yr)})
    return out


def measure(img, cfg=CFG, y_line_ref=None):
    """返回 y_line / y_m / delta_px / conf / line / meniscus / backend。

    y_line_ref: 相机锁定后，刻线已知在图像中的参考行（找不到时用），可为 None。
    delta_px > 0 表示液面在刻线下方，还需加液。
    """
    cands = _candidates(_bands(img, cfg), cfg)
    lines = [c for c in cands if c["kind"] == "line"]
    mens = [c for c in cands if c["kind"].startswith("meniscus")]
    want = "meniscus_upper" if cfg["meniscus"] == "upper" else "meniscus_lower"
    preferred = [c for c in mens if c["kind"] == want]
    if preferred:
        mens = preferred
    line = max(lines, key=lambda c: c["strength"]) if lines else None
    men = max(mens, key=lambda c: c["strength"]) if mens else None

    y_line = line["y"] if line else y_line_ref
    y_m = men["y"] if men else None
    delta = (y_m - y_line) if (y_m is not None and y_line is not None) else None
    st = ((line["strength"] if line else 0.0) + (men["strength"] if men else 0.0)) / 2.0
    conf = min(100.0, 100.0 * st / cfg["min_strength"])
    if line is None or men is None:
        conf *= 0.5
    return {"y_line": y_line, "y_m": y_m, "delta_px": delta, "conf": conf,
            "line": line, "meniscus": men, "backend": _backend}


def horizontal_line_score(img, cfg=CFG):
    """扫刻线用：给「横贯瓶颈的水平细线」打分，越大越像刻度线。

    Z 轴粗扫时每隔 2~3 mm 调一次，取分数最高的 Z 位置再精调到光轴中心。
    """
    cands = _candidates(_bands(img, cfg), cfg)
    lines = [c for c in cands if c["kind"] == "line"]
    if not lines:
        return 0.0
    best = max(lines, key=lambda c: c["strength"])
    y0, h = cfg["roi"][1], cfg["roi"][3]
    center_bonus = 1.0 / (1.0 + abs(best["y"] - (y0 + h / 2.0)) / h)
    return best["strength"] / (1.0 + abs(best["a"])) * center_bonus


def mm_per_px_from_z(dz_mm, dp_px):
    """Z 轴自标定：走已知步距 dz_mm，看刻线像素位移 dp_px。"""
    if abs(dp_px) < 0.5:
        return None
    return abs(dz_mm) / abs(dp_px)


def debug_profiles(img, cfg=CFG):
    """调参用：把三条带的去趋势曲线打印出来，复制到 PC 画图看峰形。"""
    for n, (d, peaks) in enumerate(_bands(img, cfg)):
        print("band%d peaks=%s" % (n, peaks[:6]))
        print("band%d profile=%s" % (n, [round(v, 1) for v in d[::8]]))
