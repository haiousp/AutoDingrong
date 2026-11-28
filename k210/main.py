"""
main.py - K210 主循环骨架（双工作模式状态机）

模式 0 VOLUMETRIC：视觉闭环定容，Z 轴扫线 + Δ 驱动快加/慢滴/停
模式 1 DISPENSE  ：定量/滴定，视觉不参与，STM32 按泵微步送液，K210 只发心跳/留档

TODO（必须按实机调整）：
  1. PIN_TX/PIN_RX 与 fm.register 的 force 参数写法，以 00_check_board.py 输出为准
  2. 亚博板 WiFi 模块可能复用串口，确认选的是独立 UART1
  3. PARAM 里所有阈值、mm_per_px、z_um_per_step、k_vis、k_pump 需现场标定
  4. 事件帧的 ACK 重传、超时保护需与 stm32/README.md 的保护逻辑对齐
"""
import time
import sensor
from fpioa_manager import fm
from machine import UART

import protocol as P
import vision_core as V

# 引脚与阈值统一来自 config.py（所有 .py 必须一起上传到板子）
from config import PINS, STATE as PARAM

PIN_TX = PINS["tx"]
PIN_RX = PINS["rx"]
UART_BAUD = PINS["baud"]

# ---- 状态 ----
(S_IDLE, S_HOMING, S_SEEK, S_ALIGN, S_LOCK,
 S_FAST, S_SLOW, S_APPROACH, S_DONE, S_ERROR) = range(10)

# ---- 相机方向 ----
CAM_DOWN, CAM_UP, CAM_HOME = 0, 1, 2


def _register_pins():
    try:
        fm.register(PIN_TX, fm.fpioa.UART1_TX, force=True)
        fm.register(PIN_RX, fm.fpioa.UART1_RX, force=True)
    except TypeError:
        fm.register(PIN_TX, fm.fpioa.UART1_TX, forceTrue=True)
        fm.register(PIN_RX, fm.fpioa.UART1_RX, forceTrue=True)


_register_pins()
uart = UART(UART.UART1, UART_BAUD, 8, 0, 0, timeout=50, read_buf_len=4096)
parser = P.Parser()
cam = V.init_sensor()


class Link:
    """事件帧发后等 ACK，超时重发 3 次；周期帧不等 ACK。"""

    def __init__(self, u):
        self.u = u
        self.seq = 0
        self.pending = None      # (seq, cmd, payload, frame, t0, retries)

    def send(self, cmd, payload=b"", ack=True):
        self.seq = (self.seq + 1) & 0xFF
        frame = P.pack(self.seq, cmd, payload)
        self.u.write(frame)
        if ack:
            self.pending = (self.seq, cmd, payload, frame, time.ticks_ms(), 0)

    def on_ack(self, seq, cmd_echo):
        if self.pending and self.pending[0] == seq and self.pending[1] == cmd_echo:
            self.pending = None

    def tick(self, now):
        if not self.pending:
            return False
        seq, cmd, payload, frame, t0, retries = self.pending
        if time.ticks_diff(now, t0) < 200:
            return False
        if retries >= 3:
            self.pending = None
            self.send(P.ERROR, bytes([P.ERR_LINK]), ack=False)
            return True          # 断链，交给上层置 ERROR
        self.u.write(frame)
        self.pending = (seq, cmd, payload, frame, now, retries + 1)
        return False


class VolumeMeter:
    """两路体积统计 + 交叉校验。定容模式以视觉为主，滴定模式以泵为主。"""

    def __init__(self):
        self.reset()

    def reset(self):
        self.v_fast = 0.0
        self.v_slow = 0.0
        self.v_drop = 0.0
        self.drops = 0
        self.pump_steps = 0
        self.p_start = None
        self.v_vis = 0.0
        self.v_pump = 0.0
        self.mode = P.TASK_VOLUMETRIC
        self.t_start = time.ticks_ms()

    def set_mode(self, mode):
        self.mode = mode
        self.reset()
        self.mode = mode

    def on_pump_steps(self, steps, phase):
        """STM32 上报累计微步数（增量）。phase: 1 快加 / 2 慢滴 / 3 单滴。"""
        if steps <= 0:
            return
        self.pump_steps += steps
        dv = PARAM["k_pump"] * steps
        self.v_pump += dv
        if phase == P.MODE_FAST:
            self.v_fast += dv
        else:
            self.v_slow += dv
        if phase == P.MODE_ONE_DROP:
            self.drops += 1
            self.v_drop += dv

    def on_vision(self, y_m):
        """液面像素位置 -> 视觉体积。p_start 在 LOCK 时锁定。"""
        if self.p_start is None:
            self.p_start = y_m
            return
        self.v_vis = max(0.0, PARAM["k_vis"] * (self.p_start - y_m))

    def total(self):
        if self.mode == P.TASK_DISPENSE:
            return self.v_pump
        return self.v_vis if self.v_vis > 0 else self.v_pump

    def cross_check(self):
        if self.v_pump <= 0 or self.v_vis <= 0:
            return True
        return abs(self.v_vis - self.v_pump) / max(self.v_pump, 1.0) < 0.08


link = Link(uart)
vm = VolumeMeter()
state = S_IDLE
last_meas_ms = 0
last_hb_ms = 0
next_capture_ms = 0
stable_count = 0
scan_count = 0
seek_hits = 0
best_score = -1.0
best_z_step = 0
z_step = 0
last_result = None
y_line_ref = None
target_ml = 0.0


def send_mode(mode, ack=False):
    link.send(P.SET_MODE, bytes([mode]), ack=ack)


def send_move(direction, steps, ack=True):
    # steps 为 int32 微步数（粗扫返回最优位置时可能达十几万，不能用 16 位）
    link.send(P.CAM_MOVE, P.cam_move_payload(direction, steps), ack=ack)


def fail(code):
    global state
    if state == S_ERROR:
        return                      # 只上报一次，避免断链时错误帧无限重发
    state = S_ERROR
    send_mode(P.MODE_STOP)
    link.pending = None             # 丢弃未确认帧，防止重传循环
    link.send(P.ERROR, bytes([code]), ack=False)


def handle_frame(seq, cmd, payload):
    global state, target_ml, z_step
    if cmd == P.ACK and len(payload) >= 2:
        link.on_ack(payload[0], payload[1])
    elif cmd == P.SET_TASK and len(payload) >= 3:
        mode, target_ml = P.unpack_task(payload)
        vm.set_mode(mode)
        if mode == P.TASK_DISPENSE:
            state = S_IDLE          # 视觉不参与，等 STM32 自己按 target_ml 走泵
            print("[task] DISPENSE target=%.2f mL" % target_ml)
        else:
            state = S_HOMING
            print("[task] VOLUMETRIC, homing Z")
    elif cmd == P.Z_POS and len(payload) >= 4:
        z_step = P.unpack_u32(payload)
    elif cmd == P.PUMP_STEPS and len(payload) >= 5:
        vm.on_pump_steps(P.unpack_u32(payload), payload[4] if len(payload) > 4 else 0)
    elif cmd == P.CTRL:
        code = payload[0] if payload else 0
        if code == P.CTRL_START and vm.mode == P.TASK_VOLUMETRIC:
            state = S_HOMING
        elif code == P.CTRL_PAUSE:
            send_mode(P.MODE_STOP)
            state = S_IDLE
        elif code == P.CTRL_RESET:
            vm.reset()
            state = S_IDLE
        elif code == P.CTRL_CAL:
            print("[cal] 请用称重结果写入 PARAM['k_pump'] / PARAM['k_vis']")


def volumetric_tick(now):
    """定容状态机。每个状态的采图都由 next_capture_ms 控制（电机停稳后再采）。"""
    global state, next_capture_ms, stable_count, scan_count, seek_hits
    global best_score, best_z_step, last_result, y_line_ref

    if now < next_capture_ms:
        return
    img = cam.snapshot()
    r = V.measure(img, V.CFG, y_line_ref)
    last_result = r
    cy = V.CFG["roi"][1] + V.CFG["roi"][3] / 2.0

    if r["conf"] < PARAM["min_conf"]:
        fail(P.ERR_LOW_CONF)
        return

    if state == S_HOMING:
        send_move(CAM_HOME, 0)
        next_capture_ms = now + 800
        state = S_SEEK
        scan_count = 0
        seek_hits = 0
        best_score = -1.0
        return

    if state == S_SEEK:
        # 全行程粗扫：每步采一帧，给「水平细线」打分，记录最优 Z
        score = V.horizontal_line_score(img, V.CFG)
        if score > best_score:
            best_score, best_z_step = score, z_step
        # 连续 N 帧强命中才算找到，避免瓶身标签/文字造成提前收敛
        seek_hits = seek_hits + 1 if score >= PARAM["line_score_min"] else 0
        found = seek_hits >= PARAM["seek_hits"]
        if found or scan_count >= PARAM["coarse_steps"]:
            if best_score < PARAM["line_score_min"]:
                fail(P.ERR_NO_LINE)
                return
            # 回到最优位置后进入精调（步数差由 STM32 的 Z_POS 换算）
            delta_steps = int(best_z_step - z_step)
            if delta_steps != 0:
                send_move(CAM_UP if delta_steps > 0 else CAM_DOWN, abs(delta_steps))
            state = S_ALIGN
            next_capture_ms = now + 600
            return
        send_move(CAM_UP, int(PARAM["coarse_step_um"] / PARAM["z_um_per_step"]))
        scan_count += 1
        next_capture_ms = now + 150
        return

    if state == S_ALIGN:
        if r["line"] is None:
            fail(P.ERR_NO_LINE)
            return
        err_px = r["line"]["y"] - cy
        if abs(err_px) <= 1.5:
            y_line_ref = r["line"]["y"]
            vm.p_start = None
            state = S_LOCK
            next_capture_ms = now + 100
            return
        steps = max(1, int(abs(err_px) * PARAM["mm_per_px"] * 1000 /
                          PARAM["z_um_per_step"]))
        # 刻线在光轴下方 -> 相机下移；反之上移
        send_move(CAM_DOWN if err_px > 0 else CAM_UP, min(steps, 400))
        next_capture_ms = now + 250
        return

    if state == S_LOCK:
        y_line_ref = r["line"]["y"] if r["line"] else cy
        vm.p_start = r["y_m"]
        state = S_FAST
        next_capture_ms = now + 100
        return

    if state in (S_FAST, S_SLOW, S_APPROACH):
        if r["delta_px"] is None:
            fail(P.ERR_LOW_CONF)
            return
        d_mm = r["delta_px"] * PARAM["mm_per_px"]
        vm.on_vision(r["y_m"])
        if d_mm < -PARAM["tol_mm"]:
            fail(P.ERR_OVERSHOOT)
            return
        if abs(d_mm) <= PARAM["tol_mm"]:
            stable_count += 1
            send_mode(P.MODE_STOP)
            if stable_count >= PARAM["stable_frames"]:
                state = S_DONE
                send_mode(P.MODE_STOP)
                link.send(P.DONE, P.done_payload(
                    vm.total(), vm.v_fast, vm.v_slow, vm.drops, d_mm,
                    time.ticks_diff(now, vm.t_start) // 1000))
                if not vm.cross_check():
                    print("[warn] 视觉体积与泵体积偏差 >8%，检查 k_vis/k_pump 标定")
            next_capture_ms = now + 200
            return
        stable_count = 0
        if d_mm > PARAM["delta1_mm"]:
            state = S_FAST
            send_mode(P.MODE_FAST)
            next_capture_ms = now + 200
        elif d_mm > PARAM["delta2_mm"]:
            state = S_SLOW
            send_mode(P.MODE_SLOW)
            next_capture_ms = now + PARAM["settle_ms"]
        else:
            state = S_APPROACH
            send_mode(P.MODE_ONE_DROP)
            next_capture_ms = now + PARAM["settle_ms"]
        return


def dispense_tick(now):
    """滴定模式：K210 不闭环，只按 1 Hz 上报观测体积（可选）。"""
    global last_meas_ms
    if time.ticks_diff(now, last_meas_ms) < 1000:
        return
    last_meas_ms = now
    # 不采图、不动 Z 轴；体积完全由 STM32 上报的 PUMP_STEPS 累计
    print("[dispense] V=%.2f mL / target=%.2f mL" % (vm.total(), target_ml))


def send_periodic(now):
    global last_meas_ms, last_hb_ms
    if vm.mode == P.TASK_VOLUMETRIC and time.ticks_diff(now, last_meas_ms) >= 100:
        last_meas_ms = now
        r = last_result or {}
        link.send(P.MEAS, P.meas_payload(
            state, r.get("conf", 0),
            (r.get("delta_px") or 0) * PARAM["mm_per_px"],
            int(r.get("y_line") or 0), int(r.get("y_m") or 0),
            vm.total()), ack=False)
    if time.ticks_diff(now, last_hb_ms) >= 1000:
        last_hb_ms = now
        link.send(P.HEARTBEAT, bytes([now & 0xFF]), ack=False)


def run():
    while True:
        now = time.ticks_ms()
        data = uart.read()
        if data:
            for seq, cmd, payload in parser.feed(data):
                handle_frame(seq, cmd, payload)
        if link.tick(now):
            fail(P.ERR_LINK)
        if vm.mode == P.TASK_VOLUMETRIC and state not in (S_IDLE, S_DONE, S_ERROR):
            volumetric_tick(now)
        else:
            dispense_tick(now)
        send_periodic(now)


run()
