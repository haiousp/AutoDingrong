"""
01_standalone.py - 成像地基自检（单文件、零依赖，直接点运行即可）

为什么需要这个文件：CanMV / MaixPy IDE 点「运行」时只把当前编辑器里的脚本
发送到板子执行，不会自动上传它 import 的本地 .py。所以 01_camera_basics.py
会报 "no module named vision_core"。本文件把需要的函数全部内联，不依赖
config.py / vision_core.py，用来先把成像地基验完。

通过之后，再按 README §0.9 把 config.py、vision_core.py 上传到板子根目录，
继续用模块化的 01_camera_basics.py / 02_target_test.py。

v2 修正（依据实测）：任意场景下「最强峰」会在多个强度相近的候选之间跳，
用它判稳定性是错的；全图四角亮度比受暗角/光源方向影响，也不代表 ROI 内质量。
故改为：mean>=50、stdev>=20、ROI 内均匀性<=3、brightness drift<2、
行曲线 RMS 帧间差<3、合计帧率>=8。峰位抖动改为参考项，靶标阶段再用 02 测。
"""
import time
import sensor

ROI = (96, 8, 128, 224)
TREND_WIN = 21
TOP_K = 4
PEAK_GAP = 8
MIN_STRENGTH = 6.0
FPS_FRAMES = 30
STABLE_FRAMES = 20
DECIMATE = 4
MIN_MEAN = 50.0
MIN_STDEV = 20.0
MAX_RATIO = 3.0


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


def top_peaks(d, k=4, gap=8, floor=6.0):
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


def sharpness(p):
    e = 0.0
    for i in range(1, len(p)):
        d = p[i] - p[i - 1]
        e += d * d
    return e


def section(t):
    print("\n==== %s ====" % t)


section("0. 初始化（auto 曝光 + 自动增益，与 config 一致）")
sensor.reset()
sensor.set_pixformat(sensor.GRAYSCALE)
sensor.set_framesize(sensor.QVGA)
sensor.set_auto_gain(True)
sensor.set_auto_whitebal(True)
sensor.set_auto_exposure(True)
sensor.skip_frames(time=2000)
print("GRAYSCALE / QVGA, AE=ON, AG=ON, warmup=2000ms")

section("1. 帧率（空采图）")
t0 = time.ticks_ms()
img = None
for _ in range(FPS_FRAMES):
    img = sensor.snapshot()
dt = time.ticks_diff(time.ticks_ms(), t0)
fps_snap = 1000.0 * FPS_FRAMES / max(dt, 1)
print("image %dx%d   fps=%.1f  (%d 帧 / %d ms)"
      % (img.width(), img.height(), fps_snap, FPS_FRAMES, dt))

section("2. 亮度 / 对比度 / 均匀性")
st = img.get_statistics()
mean = st.mean()
try:
    stdev = st.stdev()
except Exception:
    stdev = 0.0
print("full mean=%.1f  stdev=%.1f" % (mean, stdev))
pts = [(20, 20), (160, 20), (300, 20), (20, 220), (160, 220), (300, 220)]
v = [img.get_pixel(x, y) for x, y in pts]
top, bot = sum(v[:3]) / 3.0, sum(v[3:]) / 3.0
ratio = max(top, bot) / max(min(top, bot), 1.0)
print("raw_pixels=%s" % v)
print("uniformity top=%.1f bottom=%.1f ratio=%.1f" % (top, bot, ratio))

section("3. 行曲线后端与开销")
x0, y0, w, h = ROI
bw = max(4, w // 5)
bx = x0 + w // 2 - bw // 2
t1 = time.ticks_ms()
p = row_profile(img, bx, bw, y0, y0 + h)
dt_prof = time.ticks_diff(time.ticks_ms(), t1)
total_ms = int(1000.0 / fps_snap) + dt_prof
half_n = len(p) // 2
roi_top = sum(p[:half_n]) / half_n
roi_bot = sum(p[half_n:]) / (len(p) - half_n)
roi_ratio = max(roi_top, roi_bot) / max(min(roi_top, roi_bot), 1.0)
print("rows=%d  mean=%.1f  min=%.1f  max=%.1f"
      % (len(p), sum(p) / len(p), min(p), max(p)))
print("ROI 内均匀性 top=%.1f bottom=%.1f ratio=%.2f (中央列带，比全图四角更贴合算法)"
      % (roi_top, roi_bot, roi_ratio))
print("row_profile=%d ms；snapshot≈%d ms -> 合计 %d ms/帧 (%.1f fps)"
      % (dt_prof, int(1000.0 / fps_snap), total_ms, 1000.0 / max(total_ms, 1)))
d = detrend(p, TREND_WIN)
pk = top_peaks(d, TOP_K, PEAK_GAP, MIN_STRENGTH)
print("peaks=%s" % [(int(i), round(v, 1)) for i, v in pk])
print("sharpness=%.0f   <- 转动镜头让这个数尽量大（对焦评价）" % sharpness(p))
print("若合计 fps <8：缩小 ROI 高度，或改成隔行采样")

section("4. 行曲线数值（复制到 PC 画折线图）")
ya = y0
lines = []
for i in range(0, len(p), DECIMATE):
    lines.append("ROW,%d,%.2f" % (ya + i, p[i]))
print("\n".join(lines))

section("5. 静止场景稳定性（自动模式的验收门槛）")
pos, bri, diffs = [], [], []
base = None
for _ in range(STABLE_FRAMES):
    im = sensor.snapshot()
    q = row_profile(im, bx, bw, y0, y0 + h)
    if base is None:
        base = q
    sq = [q[i] - base[i] for i in range(len(q))]
    diffs.append((sum(v * v for v in sq) / len(sq)) ** 0.5)
    dq = detrend(q, TREND_WIN)
    pks = top_peaks(dq, TOP_K, PEAK_GAP, MIN_STRENGTH)
    pos.append(pks[0][0] if pks else -1)
    bri.append(sum(q) / len(q))
valid = [x for x in pos if x >= 0]
spread = (max(valid) - min(valid)) if valid else -1
drift = max(bri) - min(bri)
profile_diff = max(diffs)
print("行曲线 RMS 帧间差 = %.2f 灰阶  (应 <3，不依赖峰选取，直接反映成像稳定性)"
      % profile_diff)
print("brightness drift = %.2f 灰阶  (自动模式必须 <2)" % drift)
print("最强峰位置 min/max/spread = %d/%d/%d px  [仅参考，不参与判定]"
      % (min(valid) if valid else -1, max(valid) if valid else -1, spread))
print("  说明：任意场景下多个候选峰强度接近，最强峰来回跳属正常现象；")
print("        峰位抖动应在打印靶标后用 02_target_test.py 测。")
if not valid:
    print("未检出峰：场景太均匀，放一张有横线的纸/打印靶标再试")

section("6. 综合验收")
checks = [
    ("mean >= %.0f" % MIN_MEAN, mean >= MIN_MEAN, "%.1f" % mean),
    ("stdev >= %.0f" % MIN_STDEV, stdev >= MIN_STDEV, "%.1f" % stdev),
    ("ROI uniformity <= %.0f" % MAX_RATIO, roi_ratio <= MAX_RATIO,
     "%.2f" % roi_ratio),
    ("brightness drift < 2", drift < 2.0, "%.2f" % drift),
    ("profile RMS diff < 3", profile_diff < 3.0, "%.2f" % profile_diff),
    ("total fps >= 8", 1000.0 / max(total_ms, 1) >= 8.0,
     "%.1f" % (1000.0 / max(total_ms, 1))),
]
for label, ok, val in checks:
    print("  [%s] %-28s %s" % ("OK" if ok else "XX", label, val))
print("\n参考项（不参与判定，任意场景下本来就会波动）：")
print("  全图 uniformity ratio = %.2f  (受四角暗角/光源方向影响，看 ROI 内即可)" % ratio)
print("  最强峰 spread = %d px  (有靶标后再用 02_target_test.py 测)" % spread)
if all(c[1] for c in checks):
    print("\n>>> ALL PASS：成像地基达标，可以进靶标阶段。")
else:
    print("\n>>> 未全过：按上面 [XX] 项调整。注意 mean 够用即可，")
    print("    max 接近 255 时再加光会过曝丢细节，不要盲目提亮。")
print("\n可选提速：row_profile=%d ms 与行数成正比，把 ROI 高度从 224 缩到 160")
print("（如 (96,60,128,160)）可降到约 22ms 并避开上下无效区域；")
print("改动后记得同步 config.VISION['roi'] 以及 00/02 里硬编码的 ROI。")

print("\n下一步：把 config.py / vision_core.py 上传到板子根目录，")
print("        打印 tools/print_target.svg 贴到瓶位，运行 02_target_test.py。")
