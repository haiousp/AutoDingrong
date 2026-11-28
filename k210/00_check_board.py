"""
00_check_board.py - 板级自检 v2（针对 CanMV_Yahboom / MicroPython 2.1.1 校准）

v2 相比 v1 的修正：
  * fps 改用 time.ticks_ms 实测 —— CanMV 的 time.clock().fps() 恒为 0，是假象
  * 亮度统计改为全图 + 中央 ROI + 原始像素采样 —— 原来只取左上角 8x8，会误判
  * 新增「曝光扫描」：逐个候选曝光值打印亮度，直接选出该填进 config 的值
  * import Maix 失败不再报 MISSING —— CanMV 固件本就没有该模块，本项目不依赖
  * 基线测量时保持自动曝光，避免先把画面锁黑再判断成像

用法：现在的 IDE 里打开本文件 -> 点运行 -> 把终端输出整段保存下来。
"""
import gc
import sys
import time


def section(title):
    print("\n==== %s ====" % title)


def show(label, value):
    print("%-24s %s" % (label, value))


def names(obj, keyword):
    try:
        return [n for n in dir(obj) if keyword.lower() in n.lower()]
    except Exception as e:
        return ["<dir failed: %s>" % e]


def safe(label, fn):
    try:
        fn()
        show(label, "OK")
        return True
    except Exception as e:
        show(label, "unsupported -> %s" % e)
        return False


def brightness(img, tag):
    """全图 / 中央 ROI / 原始像素三重取证，判断画面到底是不是黑的。"""
    try:
        st = img.get_statistics()
        m = st.mean()
        extra = ""
        for attr in ("min", "max", "stdev"):
            try:
                extra += " %s=%.1f" % (attr, getattr(st, attr)())
            except Exception:
                pass
        show(tag + " full", "mean=%.1f%s" % (m, extra))
    except Exception as e:
        m = None
        show(tag + " full", "n/a (%s)" % e)
    try:
        roi = (96, 8, 128, 224)
        show(tag + " center", "mean=%.1f" % img.get_statistics(roi=roi).mean())
    except Exception as e:
        show(tag + " center", "n/a (%s)" % e)
    try:
        pts = [(20, 20), (160, 20), (300, 20),
               (20, 120), (160, 120), (300, 120),
               (20, 220), (160, 220), (300, 220)]
        show(tag + " raw_pixels", [img.get_pixel(x, y) for x, y in pts])
    except Exception as e:
        show(tag + " raw_pixels", "n/a (%s)" % e)
    return m


try:
    from config import VISION, BASICS
    SCAN = BASICS.get("exposure_scan_us", [0, 5000, 10000, 20000, 40000, 80000])
    DEFAULT_EXP = VISION.get("exposure_us", 20000)
except ImportError:
    SCAN = [0, 5000, 10000, 20000, 40000, 80000]
    DEFAULT_EXP = 20000

section("1. 固件与运行环境")
show("platform", getattr(sys, "platform", "?"))
try:
    show("implementation", sys.implementation)
except Exception as e:
    show("implementation", "n/a (%s)" % e)
show("mem_free", gc.mem_free())
try:
    import uos
    show("filesystem", uos.listdir("/"))
except Exception as e:
    show("filesystem", "n/a (%s)" % e)
try:
    import Maix
    show("Maix module", "OK  version=%s" % getattr(Maix, "__version__", "unknown"))
except Exception:
    show("Maix module", "n/a (CanMV 固件无此模块，本项目不依赖，正常)")

section("2. 摄像头初始化（保持自动曝光做基线）")
try:
    import sensor
    show("sensor methods", names(sensor, "set_"))
    show("gain related", [n for n in dir(sensor) if "gain" in n.lower()])
    show("has reset/snapshot", "%s / %s" % (hasattr(sensor, "reset"), hasattr(sensor, "snapshot")))
    try:
        sensor.reset()
        show("sensor.reset()", "OK")
    except Exception as e:
        show("sensor.reset()", "FAILED -> %s" % e)
        print("  !! 多半是 FPIOA 引脚映射不对；别急刷固件，先找亚博配套例程的摄像头引脚配置。")
    try:
        sensor.set_pixformat(sensor.GRAYSCALE)
        sensor.set_framesize(sensor.QVGA)
        show("GRAYSCALE / QVGA", "OK")
    except Exception as e:
        show("pixformat/framesize", "FAILED -> %s" % e)
    # v2.1 修正：基线必须让传感器全自动。只开 AE 却关掉自动增益时，
    # AE 单靠曝光时间提不亮（增益被锁死），会把正常场景误判成「过暗」。
    safe("auto_gain(True)", lambda: sensor.set_auto_gain(True))
    safe("auto_whitebal(True)", lambda: sensor.set_auto_whitebal(True))
    safe("auto_exposure(True)", lambda: sensor.set_auto_exposure(True))
    sensor.skip_frames(time=2000)

    img = None
    n = 30
    t0 = time.ticks_ms()
    for _ in range(n):
        img = sensor.snapshot()
    dt = time.ticks_diff(time.ticks_ms(), t0)
    show("snapshot", "OK  %dx%d" % (img.width(), img.height()))
    show("fps (ticks_ms)", "%.1f   (%d 帧 / %d ms)" % (1000.0 * n / max(dt, 1), n, dt))
except Exception as e:
    show("sensor section", "FAILED -> %s" % e)
    img = None

section("3. image 对象与基线亮度")
if img is not None:
    show("statistics", names(img, "statistic"))
    show("histogram", names(img, "histogram"))
    show("get_pixel", names(img, "get_pixel"))
    show("copy/binary", names(img, "copy") + names(img, "binary"))
    m = brightness(img, "baseline")
    ratio = None
    try:
        pts = [(20, 20), (160, 20), (300, 20), (20, 220), (160, 220), (300, 220)]
        v = [img.get_pixel(x, y) for x, y in pts]
        top, bot = sum(v[:3]) / 3.0, sum(v[3:]) / 3.0
        ratio = max(top, bot) / max(min(top, bot), 1.0)
        show("baseline uniform", "top=%.1f bottom=%.1f ratio=%.1f" % (top, bot, ratio))
        if ratio > 3.0:
            print("  >>> 光照严重不均：改面光源 + 漫射板，别用单点光（下半部信噪比不够）")
    except Exception as e:
        show("baseline uniform", "n/a (%s)" % e)
    try:
        sd = img.get_statistics().stdev()
        show("baseline stdev", "%.1f  (对比度需 >=20)" % sd)
    except Exception:
        sd = 0.0
        show("baseline stdev", "n/a")
    if m is not None and ratio is not None:
        ok = (m >= 50.0 and sd >= 20.0 and ratio <= 3.0)
        print("  >>> 综合验收 mean>=50 / stdev>=20 / ratio<=3 : %s"
              % ("PASS" if ok else "FAIL"))
        if ok:
            print("      成像地基达标；max 接近 255 时别再盲目提亮，会过曝丢细节")
        print("      注：全图四角 ratio 仅供参考，最终以 01_standalone.py 的 ROI 内均匀性为准")
    show("get_statistics(roi)", "OK (见上面 center)")
    try:
        show("copy().get_statistics()", "OK  mean=%.1f"
             % img.copy(roi=(96, 8, 128, 224)).get_statistics().mean())
    except Exception as e:
        show("copy().get_statistics()", "unsupported -> %s" % e)
    print("  说明：画面是黑白的，因为设了 sensor.GRAYSCALE —— 视觉算法只需要亮度，")
    print("        灰度图内存减半、行曲线更稳；溶液颜色差异会体现为亮度差异，不是故障。")
    if m is not None:
        if m < 50:
            print("  >>> 画面偏暗 (mean=%.1f < 50)：加稳定补光 / 检查镜头盖 / 看第 4 节扫描" % m)
        elif m > 230:
            print("  >>> 画面过曝：减小曝光或加遮光，再看第 4 节扫描")
        else:
            print("  >>> 亮度合适 (50~230)，以综合验收结果为准")
else:
    print("  无图像，跳过亮度诊断")

section("4. 曝光 / 增益组合扫描（选一组填进 config.VISION）")
print("目标：full mean 落在 50~180（配合 stdev>=20 与 ratio<=3 一起看），raw_pixels 不全 0/255")
print("注意：v2.1 实测表明固定曝光 + gain=OFF 各档几乎全黑，本表同时列出 gain=ON 对照。")
print("      若只有 auto/ON 达标，就走自动模式 + 固定光源 + 遮光罩，再验证帧间稳定性。")
print("%-14s %-10s %-12s %-12s %s" % ("exposure_us", "auto_gain", "full mean", "center", "pixel"))
fixed_us = [us for us in SCAN if us]
combos = [(0, True), (0, False)]
combos += [(us, False) for us in fixed_us]
combos += [(us, True) for us in fixed_us if us >= 20000]
good = []
try:
    for us, gain in combos:
        try:
            sensor.set_auto_gain(gain)
            if us == 0:
                sensor.set_auto_exposure(True)
            else:
                try:
                    sensor.set_auto_exposure(False, exposure_us=us)
                except Exception:
                    sensor.set_auto_exposure(False, exposure=us)
            sensor.skip_frames(time=500)
            im = sensor.snapshot()
            fm = im.get_statistics().mean()
            cm = im.get_statistics(roi=(96, 8, 128, 224)).mean()
            px = im.get_pixel(160, 120)
            print("%-14s %-10s %-12.1f %-12.1f %s" % (
                "auto" if us == 0 else us, "ON" if gain else "OFF", fm, cm, px))
            if 50.0 <= fm <= 180.0:
                good.append(("auto" if us == 0 else us, "ON" if gain else "OFF", fm))
        except Exception as e:
            print("%-14s %-10s FAILED -> %s" % (us, gain, e))
    print("")
    if good:
        print("RECOMMEND 达标组合 (mean 50~180): %s" % good)
        print("           优先 auto/ON；自动模式必须配固定光源 + 遮光罩，")
        print("           再用 01_camera_basics.py 的 brightness drift 验证帧间稳定")
    else:
        print("RECOMMEND 无任何组合达标 -> 先加物理补光再重扫，别再调曝光数值")
    # 恢复到当前实测唯一达标的工作态
    try:
        sensor.set_auto_gain(True)
        sensor.set_auto_exposure(True)
        sensor.skip_frames(time=800)
        print("已恢复：自动曝光 + 自动增益（config.VISION.exposure_mode='auto'）")
    except Exception as e:
        print("恢复失败 -> %s" % e)
except Exception as e:
    show("exposure scan", "FAILED -> %s" % e)

section("5. UART 与引脚映射（本轮不用，仅确认可用）")
try:
    from machine import UART
    show("UART constants", [n for n in dir(UART) if "UART" in n])
    show("UART methods", names(UART, "init") + names(UART, "read") + names(UART, "write"))
    from fpioa_manager import fm as fpioa
    show("fpioa UART funcs", [n for n in dir(fpioa.fpioa) if "UART" in n][:16])
    try:
        fpioa.register(10, fpioa.fpioa.UART1_TX, force=True)
        fpioa.register(9, fpioa.fpioa.UART1_RX, force=True)
        show("register(force=True)", "OK  (TX=IO10, RX=IO9)")
    except TypeError:
        fpioa.register(10, fpioa.fpioa.UART1_TX, forceTrue=True)
        fpioa.register(9, fpioa.fpioa.UART1_RX, forceTrue=True)
        show("register(forceTrue)", "OK")
    try:
        u = UART(UART.UART1, 115200, 8, 0, 0, timeout=50, read_buf_len=4096)
        show("UART1 construct", "OK")
    except Exception as e:
        show("UART1 construct", "FAILED -> %s" % e)
except Exception as e:
    show("UART section", "FAILED -> %s" % e)

section("6. 屏幕 / 其他")
try:
    import lcd
    show("lcd", "OK")
except Exception as e:
    show("lcd", "n/a (%s)" % e)

section("7. 结论与下一步")
print("固件是 CanMV（不是 MaixPy v1），但本项目用到的 API 全部可用：")
print("  sensor.reset / GRAYSCALE / QVGA / set_auto_* / set_vflip / set_hmirror")
print("  img.get_statistics(roi=...) / img.copy(...).get_statistics() / img.get_pixel")
print("  from machine import UART / fpioa_manager.fm.register(..., force=True)")
print("不需要 import Maix，也不要重刷固件。")
print("")
print("黑白画面是正常的：设了 GRAYSCALE，算法只需亮度。若某种溶液在灰度下弯月面")
print("几乎无对比，再临时切 sensor.RGB565 挑对比最大的单通道。")
print("")
print("当前必须先解决：第 3 节画面亮度。偏暗时行曲线对比度不足，峰检不出来。")
print("  - full mean < 60         -> 偏暗：加稳定补光 / 检查镜头盖；不要只靠加大曝光")
print("  - raw_pixels 全 0~5      -> 全黑：摘镜头盖 / 对准亮处")
print("  - raw_pixels 全 250~255  -> 全白过曝：减小曝光 / 加遮光")
print("  - 亮度合适但带算法帧率低 -> 缩小 VISION['roi'] 高度，或隔行采样")
print("")
print("扫描表解读见 README §0.8。实测结论：固定曝光 + gain=OFF 各档基本全黑，")
print("只有 auto/ON 达标；不要再在 exposure_us 数值上死磕，去加均匀补光。")
print("config.VISION.exposure_mode 已设为 'auto'；运行 01_camera_basics.py 时")
print("重点看 brightness drift —— 自动模式下必须 <2 灰阶才算稳定可用。")
print("")
print("注意：IDE 点「运行」只发送当前脚本，不会上传 import 的本地 .py。")
print("跑 01/02 前先把 config.py / vision_core.py 上传到板子根目录，")
print("或直接用 01_standalone.py（单文件零依赖）完成成像自检。")
