# -*- coding: utf-8 -*-
"""
10_record_stream.py -- 录制「板端原始行曲线 + JPEG」到电脑（单文件零依赖）

用途：丝杆还没装、只能手扶相机的阶段，先把真实画面和**板端统计量**录下来，
之后在电脑上离线重放、网格搜索参数，不用一遍遍上板。

官方文档依据（2026-11-09 查证，均针对这块 CanMV_Yahboom / MicroPython v2.1.1
所用的老版 MaixPy K210 API，不是 MaixCAM 新版 maix 模块）：
  * wiki.sipeed.com/soft/maixpy/zh/api_reference/machine_vision/image/image.html
      - image.compressed([quality=50]) -> 返回 JPEG 压缩图像，原图不变，
        quality 0~100；文档警告需要较大堆空间，故用 QVGA + 低 quality。
      - image.compress([quality=50])   -> 原地压缩，会破坏原图。
      - image.size()                   -> 图像字节数（JPEG 帧长度用）。
      - image.size()                   -> 图像字节数（JPEG 帧长度用）。
      - image.Image 类：「图像还支持读缓冲区操作…若想传送一个图像，
        可以将它传递给 UART/SPI/I2C 写入函数，可实现自动传送」。
        不过本项目 06_stream_lcd.py 已定稿用 j.to_bytes() 显式取字节，
        这条路径更可控（能检查长度、分次写、不依赖 buffer 协议），
        故本脚本沿用 to_bytes()，发送时分 3 次写不拼 10KB 大 bytes。
      - statistics.a_mean()/l_mean() 是**方法**，L 0~100、a/b -128~127。
  * wiki.sipeed.com/soft/maixpy/zh/api_reference/machine/uart.html
      - UART.repl_uart() 返回 REPL 串口对象，默认 115200 8N1。
      - 官方示例 repl.init(1500000, 8, None, 1, read_buf_len=2048) 可改波特率。
      - uart.write(buf) 返回写入的数据量。
  * wiki.sipeed.com/maixpy/doc/en/video/jpeg_streaming.html 是 2024 年
    MaixCAM(MaixPy v4 / maix 模块) 的 to_jpeg()/http.JpegStreamer，**不适用**；
    但该页原文说明「逐帧压缩 JPEG 发送是最简单的方式，不适合高分辨率高帧率」，
    QVGA 320x240 / 约 7fps 正好在适用范围。

帧协议（本脚本与 tools/record_dataset.py 配套，与 06 的协议不同，勿混用）：
    AA 55 | TYPE(1) | SEQ(2,LE) | LEN(4,LE) | PAYLOAD | CRC8(1)
    CRC8 只覆盖 TYPE+SEQ+LEN 共 7 字节（poly 0x07 / init 0），
    不扫 JPEG 内容以免板端逐字节 Python 循环；PC 端另用 FFD8/FFD9 校验图像。
    TYPE 1=LOG(文本) 2=IMG(JPEG 原始字节) 3=PROF(行曲线) 4=END(结束)
    PROF = <HHfH> Y0, NSAMP, L_TO_GRAY, ROW_STEP
           + NSAMP x <h> (L*10, int16)
           + NSAMP x <h> (a*10, int16)
    行曲线是**板端原始 get_statistics() 值**、隔 ROW_STEP 行采一次，
    PC 端按 ROW_STEP 展开即与 09 的 row_profiles() 完全一致（同源仿真）。

使用方法：
  1) IDE 打开本文件点运行。板子会先显示彩色预览、等待 PC 发 START。
  2) 运行后 IDE 会立刻断连（REPL 串口被改成 460800 并被本脚本占用），
     这是预期行为，不要慌。
  3) 电脑上跑：
       python tools/record_dataset.py --port COM9 --baud 460800 \
              --out dataset/session01 --seconds 60
     PC 端发 START 开始录，手扶相机慢慢移动 / 加水，Ctrl+C 发 STOP 结束。
  4) 结束会自动把 REPL 恢复成 115200，IDE 可重新连接。
     若中途卡死，按板子 RST 即可。

零接线：只用现有 Type-C（板载 REPL 串口）。LCD 仍实时彩色预览。
"""
import time
import gc
import ustruct
import sensor
import lcd
from machine import UART

# ==================== 配置（现场只改这里） ====================
UART_BAUD = 460800          # 官方文档示例可改 REPL 波特率；115200 也可但更慢
JPEG_QUALITY = 32           # 0~100；QVGA 约 5~10KB/帧
MAX_FRAMES = 900            # 安全上限（约 2 分钟），到点自动结束并恢复 REPL
VFLIP = True                # 与 09 实战版保持一致
HMIRROR = True
AUTO_WB = False             # 09 关 AWB 让色度稳定
AUTO_EXPOSURE = True
AUTO_GAIN = True

ROI_X = 96
ROI_W = 128
NECK_MARGIN = 24
Y0 = 8
Y1 = 232
ROW_STEP = 2                # 与 09 一致：隔行取统计，曲线长度仍 224
L_TO_GRAY = 2.4             # 与 09 一致：LAB L(0~100) -> 灰度量纲(0~255)
AX = ROI_X + NECK_MARGIN
AW = ROI_W - 2 * NECK_MARGIN
CY = 120

MAGIC = b"\xAA\x55"
T_LOG, T_IMG, T_PROF, T_END = 1, 2, 3, 4
W = 320
H = 240

# ==================== 工具 ====================
STAT_WARN = {"done": False}


def _num(v):
    """任何非数值（含空字符串）一律 0.0，绝不让它进后续运算。"""
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(v)
    except Exception:
        if not STAT_WARN["done"]:
            STAT_WARN["done"] = True
            print("[warn] non-numeric stat -> 0.0")
        return 0.0


def _stat(s, name, idx):
    """官方文档：LAB 字段是方法(要加括号)；老固件可能是属性或索引。"""
    try:
        v = getattr(s, name)
        if callable(v):
            v = v()
        return _num(v)
    except Exception:
        pass
    try:
        return _num(s[idx])
    except Exception:
        return 0.0


def crc8(buf):
    """CRC-8 / poly 0x07 / init 0（PC 端同实现）。"""
    crc = 0
    for b in buf:
        crc ^= b
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x07) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


def apply_mirror():
    for name, val in (("set_vflip", VFLIP), ("set_hmirror", HMIRROR)):
        fn = getattr(sensor, name, None)
        if fn is None:
            continue
        for arg in (val, 1 if val else 0):
            try:
                fn(arg)
                break
            except Exception:
                pass


def init_sensor():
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
    sensor.skip_frames(time=1500)
    print("[cfg] RGB565 QVGA VFLIP=%s HMIRROR=%s AWB=%s"
          % (VFLIP, HMIRROR, AUTO_WB))
    print("[cfg] sample x=%d w=%d y=%d..%d ROW_STEP=%d L_TO_GRAY=%.1f"
          % (AX, AW, Y0, Y1, ROW_STEP, L_TO_GRAY))
    print("[cfg] JPEG_QUALITY=%d UART_BAUD=%d MAX_FRAMES=%d free=%d"
          % (JPEG_QUALITY, UART_BAUD, MAX_FRAMES, gc.mem_free()))


def sample_rows(img):
    """隔行取板端原始 L/a 统计量。与 09 的 row_profiles 同源。"""
    ls = []
    as_ = []
    for y in range(Y0, Y1, ROW_STEP):
        try:
            s = img.get_statistics(roi=(AX, y, AW, 1))
            ls.append(_stat(s, "mean", 0))
            as_.append(_stat(s, "a_mean", 8))
        except Exception:
            ls.append(0.0)
            as_.append(0.0)
    return ls, as_


def jpeg_bytes(raw, quality):
    """官方三路径，每条都独立做完「压缩 + to_bytes()」；任何一步失败
    就退到下一条，避免 compressed() 成功但 to_bytes() 不可用时直接放弃。
    06_stream_lcd.py 已实板验证 to_bytes() 路径。"""
    try:
        j = raw.compressed(quality=quality)
        return j.to_bytes() if j else None
    except Exception:
        pass
    try:
        j = raw.copy().compress(quality=quality)
        return j.to_bytes() if j else None
    except Exception:
        pass
    try:
        j = raw.compress(quality=quality)   # 原地：本帧 LCD 已刷完
        return j.to_bytes() if j else None
    except Exception:
        return None


def clamp_i16(v):
    x = int(v * 10)
    if x > 32767:
        x = 32767
    elif x < -32768:
        x = -32768
    return x


class Sender:
    def __init__(self, uart):
        self.u = uart
        self.seq = 0
        self.ok = True

    def _write_all(self, b):
        off = 0
        while off < len(b):
            try:
                n = self.u.write(b[off:])
            except Exception:
                return False
            if not n:
                return False
            off += n
        return True

    def head(self, typ, length):
        """只返回 MAGIC+TYPE+SEQ+LEN 共 9 字节；CRC 在 payload 之后单独发。"""
        return MAGIC + bytes([typ]) + ustruct.pack("<HI",
                                                   self.seq & 0xFFFF, length)

    def crc_for(self, h):
        return bytes([crc8(h[2:])])

    def send_bytes(self, typ, payload):
        if not self.ok:
            return
        h = self.head(typ, len(payload))
        if not self._write_all(h + payload + self.crc_for(h)):
            self.ok = False
        self.seq += 1

    def send_image(self, b):
        """JPEG bytes 分 3 次写（头 / 数据 / CRC），不拼 10KB 大 bytes。"""
        if not self.ok or not b:
            return
        h = self.head(T_IMG, len(b))
        if not self._write_all(h):
            self.ok = False
            return
        if not self._write_all(b):
            self.ok = False
            return
        if not self._write_all(self.crc_for(h)):
            self.ok = False
        self.seq += 1

    def send_profile(self, ls, as_):
        n = len(ls)
        b = ustruct.pack("<HHfH", Y0, n, L_TO_GRAY, ROW_STEP)
        for v in ls:
            b += ustruct.pack("<h", clamp_i16(v))
        for v in as_:
            b += ustruct.pack("<h", clamp_i16(v))
        self.send_bytes(T_PROF, b)

    def log(self, s):
        self.send_bytes(T_LOG, s.encode())


def open_uart():
    """官方文档：UART.repl_uart() 拿 REPL 串口，再 init 改波特率。"""
    repl = UART.repl_uart()
    try:
        repl.init(UART_BAUD, 8, None, 1, read_buf_len=4096)
        print("[uart] repl_uart() -> %d 8N1" % UART_BAUD)
    except Exception as e:
        print("[uart] init failed -> %s (try 115200)" % e)
        try:
            repl.init(115200, 8, None, 1, read_buf_len=4096)
        except Exception:
            pass
    return repl


def restore_repl(repl):
    try:
        repl.init(115200, 8, None, 1, read_buf_len=2048)
    except Exception:
        pass


# ==================== 主程序 ====================
print("==== record stream v1 ====")
init_sensor()
try:
    lcd.init()
except Exception:
    pass

uart = open_uart()
tx = Sender(uart)
rxbuf = b""
started = False
frame = 0
t0 = time.ticks_ms()

print("[rec] waiting for PC 'START' ... (LCD shows live preview)")
print("[rec] NOTE: IDE will disconnect now - REPL UART is taken over")

while True:
    # --- 命令（PC -> 板）---
    try:
        d = uart.read()
    except Exception:
        d = None
    if d:
        rxbuf += d
        while b"\n" in rxbuf:
            line, rxbuf = rxbuf.split(b"\n", 1)
            cmd = line.strip().upper()
            if cmd == b"START":
                started = True
                t0 = time.ticks_ms()
            elif cmd == b"STOP":
                tx.send_bytes(T_END, b"stop")
                restore_repl(uart)
                print("[rec] stopped by PC, frames=%d" % frame)
                raise SystemExit

    raw = sensor.snapshot()

    if not started:
        try:
            lcd.display(raw)
        except Exception:
            pass
        gc.collect()
        continue

    # 1) 板端原始行曲线（必须在 JPEG 压缩之前取）
    ls, as_ = sample_rows(raw)
    tx.send_profile(ls, as_)

    # 2) LCD 彩色预览（compressed 不改原图；原地兜底也已刷完）
    try:
        lcd.display(raw)
    except Exception:
        pass

    # 3) JPEG 帧（分 3 次写，CRC 在 payload 之后）
    b = jpeg_bytes(raw, JPEG_QUALITY)
    if b:
        tx.send_image(b)
    del b

    frame += 1
    if frame % 30 == 0:
        dt = time.ticks_diff(time.ticks_ms(), t0)
        fps = 1000.0 * frame / max(dt, 1)
        tx.log("f=%d fps=%.1f free=%d" % (frame, fps, gc.mem_free()))
    gc.collect()

    if frame >= MAX_FRAMES or not tx.ok:
        tx.send_bytes(T_END, b"max frames" if frame >= MAX_FRAMES
                      else "uart error")
        restore_repl(uart)
        print("[rec] ended, frames=%d ok=%s" % (frame, tx.ok))
        break
