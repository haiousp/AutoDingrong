"""
protocol.py - K210 <-> STM32F103C8T6 串口帧协议（两端共用定义）

帧: AA 55 | LEN | SEQ | CMD | PAYLOAD | CRC16-CCITT(小端) | 0D
    LEN = 1(SEQ) + 1(CMD) + len(PAYLOAD)
    CRC 覆盖 AA55 起至 PAYLOAD 结束的全部字节
115200 8N1, 3.3V TTL, TX/RX 交叉 + 共地

注意：本文件是骨架。payload 的 struct 格式两端必须逐字节对齐；
      STM32 侧用 __attribute__((packed)) 结构体或手工移位解析，勿用默认对齐结构体。
"""
import struct

HEAD = b"\xAA\x55"
TAIL = 0x0D

# ---- CMD ----
MEAS = 0x01          # K->S 周期测量帧
HEARTBEAT = 0x02     # K->S 心跳
CAM_MOVE = 0x10      # K->S 相机升降 dir,steps
SET_MODE = 0x20      # K->S 加液建议 0停/1快加/2慢滴/3单滴
DONE = 0x30          # K->S 完成上报
ERROR = 0xEE         # K->S 异常
ACK = 0x80           # S->K 确认
SET_TASK = 0x81      # S->K 切模式 mode,target_mL
Z_POS = 0x82         # S->K 当前 Z 微步数
PUMP_STEPS = 0x83    # S->K 累计泵微步数
CTRL = 0x84          # S->K START/PAUSE/RESET/CAL

# ---- 子值 ----
MODE_STOP = 0
MODE_FAST = 1
MODE_SLOW = 2
MODE_ONE_DROP = 3

TASK_VOLUMETRIC = 0  # 定容，视觉闭环
TASK_DISPENSE = 1    # 定量/滴定，纯计量，视觉不参与

CTRL_START = 1
CTRL_PAUSE = 2
CTRL_RESET = 3
CTRL_CAL = 4

ERR_NO_LINE = 1
ERR_LOW_CONF = 2
ERR_OVERSHOOT = 3
ERR_TIMEOUT = 4
ERR_UNSTABLE = 5
ERR_LINK = 6

STATE_NAMES = {
    0: "IDLE", 1: "HOMING", 2: "SEEK_LINE", 3: "ALIGN", 4: "LOCK",
    5: "FAST_ADD", 6: "SLOW_DROP", 7: "APPROACH", 8: "DONE", 9: "ERROR",
}


def crc16_ccitt(data, crc=0xFFFF):
    """CRC16-CCITT (poly 0x1021, init 0xFFFF)，纯位运算，MicroPython 可用。"""
    for b in data:
        crc ^= (b << 8)
        crc &= 0xFFFF
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def pack(seq, cmd, payload=b""):
    if isinstance(payload, (bytearray, memoryview)):
        payload = bytes(payload)
    body = struct.pack("<BB", seq & 0xFF, cmd & 0xFF) + payload
    frame = HEAD + bytes([len(body) & 0xFF]) + body
    return frame + struct.pack("<H", crc16_ccitt(frame)) + bytes([TAIL])


class Parser:
    """流式解析，喂入 uart.read() 的任意长度字节，返回 [(seq, cmd, payload), ...]。"""

    def __init__(self, max_buf=1024):
        self.buf = bytearray()
        self.max_buf = max_buf

    def feed(self, data):
        out = []
        if data:
            self.buf.extend(data)
        while True:
            i = self.buf.find(HEAD)
            if i < 0:
                self.buf = bytearray()
                break
            if i > 0:
                del self.buf[:i]
            if len(self.buf) < 4:
                break
            ln = self.buf[2]
            total = 3 + ln + 2 + 1
            if len(self.buf) < total:
                break
            frame = bytes(self.buf[:total])
            del self.buf[:total]
            if frame[-1] != TAIL:
                continue
            got = struct.unpack("<H", frame[-3:-1])[0]
            if crc16_ccitt(frame[:-3]) != got:
                continue
            seq = frame[3]
            cmd = frame[4]
            payload = frame[5:3 + ln]
            out.append((seq, cmd, payload))
        if len(self.buf) > self.max_buf:
            self.buf = bytearray()
        return out


# ---- payload 编解码（×100 表示保留 2 位小数，避免浮点） ----
def meas_payload(state, conf, delta_mm, y_line, y_m, v_ml):
    return struct.pack("<BBhhhhh",
                       state & 0xFF, max(0, min(255, int(conf))),
                       int(round(delta_mm * 100)), int(y_line), int(y_m),
                       int(round(v_ml * 100)))


def done_payload(v_total, v_fast, v_slow, drops, delta_final_mm, elapsed_s):
    return struct.pack("<hhhhhh",
                       int(round(v_total * 100)), int(round(v_fast * 100)),
                       int(round(v_slow * 100)), drops & 0xFFFF,
                       int(round(delta_final_mm * 100)), int(elapsed_s))


def cam_move_payload(direction, steps):
    """dir: 0下 1上 2回零；steps: int32 微步数（可负由 dir 表达，此处取绝对值）。"""
    return struct.pack("<Bi", direction & 0xFF, int(steps))


def unpack_cam_move(payload):
    return struct.unpack("<Bi", payload[:5])


def unpack_u32(payload):
    return struct.unpack("<i", payload[:4])[0]


def unpack_task(payload):
    mode = payload[0]
    target_ml = struct.unpack("<h", payload[1:3])[0] / 100.0
    return mode, target_ml
