#!/usr/bin/env python3
"""
vol_monitor.py - K210 定容视觉的电脑端实时监控 / 调参窗口

配套板子脚本：k210/06_stream_lcd.py（独立 UART1 图传，不占用 IDE 的 CH340）

安装依赖（一次）：
    pip install pyserial pillow

运行：
    python tools/vol_monitor.py                 # 打开窗口（板载模式，默认 COM 460800）
    python tools/vol_monitor.py --port COM9 --baud 460800
    python tools/vol_monitor.py --selftest     # 不打开窗口，跑帧协议自测

板载模式（06 默认 STREAM_PORT="onboard"）复用板载 Type-C，**不用额外接线**。
板子的 print() 文本与二进制帧共用一路，本窗口把非帧字节按行显示在
「串口输出」面板里 —— **一个窗口同时看画面、看日志、下发命令**，
因此不需要再开 CanMV IDE（Windows 下 COM 口也只能被一个程序打开）。

窗口内容：
    左上 实时画面（JPEG）+ 中央参考线（红/黄/绿随状态）+ 大字状态
    左下 「串口输出」面板：板子 print() 的文本与二进制帧共用一路，
         非帧字节按行显示在这里；下方输入框可发 SET / GET / DEF 或任意命令
    右上 行均值曲线折线，直接看到刻线峰在哪
    右下 参数面板，可编辑后「应用到板子」，也可「读取板子」「恢复默认」
    底部 最新状态行、帧率、字节速率、CRC 错误计数

协议（板子 -> PC）：
    AA 55 | TYPE(1) | LEN(2, little) | PAYLOAD | CRC8(1)
    TYPE 1=LOG 文本  2=IMG JPEG  3=PROF 行曲线  4=CFG 参数回显
    CRC = crc8(poly 0x07, init 0) 覆盖 TYPE + LEN + PAYLOAD
协议（PC -> 板子）：纯文本行，无需帧头
    SET MIN_STRENGTH=4.5;TOL_PX=4\n
    GET\n     读回全部参数
    DEF\n     恢复板子启动时默认值
"""
import argparse
import io
import queue
import struct
import sys
import threading
import time

MAGIC = b"\xAA\x55"
T_LOG, T_IMG, T_PROF, T_CFG = 1, 2, 3, 4

# 与 k210/06_stream_lcd.py 的 PARAM_KEYS 保持一致
PARAM_KEYS = (
    "MIN_STRENGTH", "WEAK_LINE_HINT", "MIN_LIQ_STRENGTH", "TOL_PX",
    "TREND_WIN", "PEAK_GAP", "PROFILE_EMA", "ADAPTIVE_FLOOR",
    "LINE_K", "SEEK_NEAR_PX", "LOCK_FRAMES", "LOCK_WIN", "LOCK_LOST_MAX",
    "LOST_HOLD_FRAMES", "DELTA_SIGN", "ADD_SLOW_PX", "OVER_PX",
    "MIN_LIQ_GAP", "MAX_LIQ_GAP", "MIN_LIQ_NEG", "LIQ_NEAREST",
    "EMPTY_AS_ADD", "STABLE_FRAMES", "SMOOTH_ALPHA", "ARROW_INVERT",
    "SHOW_LIQ_MARK", "JPEG_QUALITY", "STREAM_EVERY",
)

GROUPS = (
    ("寻线 / 阈值", 0, 10),
    ("液体 / 状态", 10, 25),
    ("图传 / 其它", 25, len(PARAM_KEYS)),
)


def crc8(buf):
    """CRC-8 / poly 0x07 / init 0 —— 必须与板子端 crc8 完全一致。"""
    crc = 0
    for b in buf:
        crc ^= b
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x07) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


def pack_frame(typ, payload):
    """构造一帧（主要给离线自测用）。"""
    if isinstance(payload, str):
        payload = payload.encode()
    head = MAGIC + bytes([typ]) + struct.pack("<H", len(payload))
    return head + payload + bytes([crc8(head[2:] + payload)])


class FrameParser:
    """流式帧解析 + 旁路文本：支持分片、print 文本、坏 CRC 拒绝。

    板子复用 REPL 串口时，print() 的 ASCII 文本与二进制帧共用一路。
    本解析器把「不属于帧」的字节按行收集到 text_lines / text_sink，
    这样一个窗口就能同时显示画面、显示串口输出、并下发命令 ——
    不需要再开 CanMV IDE，也就不存在「两个程序抢 COM 口」。
    """

    def __init__(self, text_sink=None):
        self.state = 0          # 0=SEEK  1=HEAD  2=BODY
        self.pend = False       # 刚收到一个可能是帧头的 0xAA
        self.head = bytearray()
        self.body = bytearray()
        self.typ = 0
        self.length = 0
        self.frames = 0
        self.crc_errors = 0
        self.text_buf = bytearray()
        self.text_lines = []
        self.text_sink = text_sink

    def _push_text(self, data):
        self.text_buf.extend(data)
        while b"\n" in self.text_buf:
            line, self.text_buf = self.text_buf.split(b"\n", 1)
            s = line.decode("utf-8", "replace").replace("\r", "").rstrip()
            if not s:
                continue
            self.text_lines.append(s)
            if len(self.text_lines) > 500:
                self.text_lines.pop(0)
            if self.text_sink:
                self.text_sink(s)

    def feed(self, data):
        out = []
        for b in data:
            if self.state == 0:
                if self.pend:
                    self.pend = False
                    if b == 0x55:
                        self.state = 1
                        self.head = bytearray()
                    else:
                        self._push_text(b"\xAA")
                        if b == 0xAA:
                            self.pend = True
                        else:
                            self._push_text(bytes([b]))
                    continue
                if b == 0xAA:
                    self.pend = True
                else:
                    self._push_text(bytes([b]))
            elif self.state == 1:
                self.head.append(b)
                if len(self.head) == 3:
                    self.typ = self.head[0]
                    self.length = self.head[1] | (self.head[2] << 8)
                    if self.length > 200000:
                        self._push_text(b"[bad frame: length]\n")
                        self.crc_errors += 1
                        self.state = 0
                    else:
                        self.body = bytearray()
                        self.state = 2
            else:
                self.body.append(b)
                if len(self.body) == self.length + 1:
                    payload = bytes(self.body[:self.length])
                    crc = self.body[self.length]
                    head = bytes([self.typ]) + struct.pack("<H", self.length)
                    if crc8(head + payload) == crc:
                        self.frames += 1
                        out.append((self.typ, payload))
                    else:
                        self.crc_errors += 1
                        self._push_text(b"[bad frame: crc]\n")
                    self.state = 0
        return out


def build_set_command(values):
    """把参数字典编码成一行 SET 命令。"""
    parts = ["%s=%s" % (k, values[k]) for k in PARAM_KEYS if k in values]
    return "SET " + ";".join(parts) + "\n"


def parse_cfg(payload):
    """解析 CFG 回显 k=v;k=v... -> dict。"""
    out = {}
    for part in payload.decode("utf-8", "replace").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


class Reader(threading.Thread):
    def __init__(self, ser, parser, q):
        super().__init__(daemon=True)
        self.ser = ser
        self.parser = parser
        self.q = q
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            try:
                data = self.ser.read(4096)
            except Exception as e:
                self.q.put(("err", str(e)))
                return
            if not data:
                continue
            self.q.put(("bytes", len(data)))
            for typ, payload in self.parser.feed(data):
                self.q.put(("frame", typ, payload))


def _selftest():
    """不依赖 pyserial / pillow / 串口的协议自测。"""
    import ast
    import os
    import re

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    board_src = io.open(os.path.join(root, "k210", "06_stream_lcd.py"),
                        encoding="utf-8").read()
    ast.parse(board_src, filename="06_stream_lcd.py")

    # 两边 crc8 实现必须逐字节一致：把板子端函数源码单独 exec 出来对比
    m = re.search(r"^def crc8\(buf\):\n(?:[ \t].*\n|\n)*?(?=^\S)",
                  board_src, re.M)
    assert m, "board crc8 not found"
    ns = {}
    exec(m.group(0), ns)
    board_crc8 = ns["crc8"]
    for data in (b"", b"\x01", b"\xAA\x55\x02\x05\x00hello",
                 bytes(range(64)), b"\xff" * 33):
        assert board_crc8(data) == crc8(data), data
    print("[1] board crc8 == PC crc8 on 5 vectors")

    # 四种帧 + 分片 + 噪声前缀 + 坏 CRC
    log = "f=1 err=+0.00 state=ADD sig=9.2 floor=4.0"
    jpeg = b"\xff\xd8\xff\xe0" + bytes(range(256)) + b"\xff\xd9"
    prof = struct.pack("<HHff", 8, 224, 10.0, 140.0) + bytes(
        [(i * 7) % 256 for i in range(224)])
    cfg = "MIN_STRENGTH=4.0;TOL_PX=3;LIQ_NEAREST=True"
    frames = [pack_frame(T_LOG, log), pack_frame(T_IMG, jpeg),
              pack_frame(T_PROF, prof), pack_frame(T_CFG, cfg)]

    p = FrameParser()
    stream = b"\x00\x11noise" + b"".join(frames)
    got = []
    for i in range(0, len(stream), 7):          # 故意按 7 字节碎片喂
        got.extend(p.feed(stream[i:i + 7]))
    assert len(got) == 4, len(got)
    assert got[0] == (T_LOG, log.encode())
    assert got[1] == (T_IMG, jpeg)
    assert got[2] == (T_PROF, prof)
    assert got[3] == (T_CFG, cfg.encode())
    print("[2] 4 frame types parsed across 7-byte chunks + noise prefix")

    bad = bytearray(pack_frame(T_LOG, "corrupt"))
    bad[-1] ^= 0x55
    p2 = FrameParser()
    assert p2.feed(bytes(bad)) == [] and p2.crc_errors == 1
    print("[3] bad CRC rejected")
    p3 = FrameParser()
    p3.feed(b"[cfg] display=rgb565_to_gray\r\nf=1 err=+0.0 state=ADD\r\n")
    assert p3.text_lines == ["[cfg] display=rgb565_to_gray",
                             "f=1 err=+0.0 state=ADD"], p3.text_lines
    p4 = FrameParser()
    got4 = p4.feed(b"hello\n" + pack_frame(T_LOG, "frame log") + b"world\n")
    assert len(got4) == 1 and got4[0][0] == T_LOG
    assert p4.text_lines == ["hello", "world"], p4.text_lines
    sink = []
    p5 = FrameParser(text_sink=sink.append)
    p5.feed(b"line A\nline B\n")
    assert sink == ["line A", "line B"], sink
    print("[3b] text bypass: print lines + mixed text/frames + sink OK")

    # 参数命令 / 回显
    vals = dict((k, "1") for k in PARAM_KEYS)
    vals["MIN_STRENGTH"] = "4.5"
    cmd = build_set_command(vals)
    assert cmd.startswith("SET ") and cmd.endswith("\n")
    assert "MIN_STRENGTH=4.5" in cmd
    assert len(cmd.split(";")) == len(PARAM_KEYS)
    back = parse_cfg(("MIN_STRENGTH=4.5;TOL_PX=3;LIQ_NEAREST=True").encode())
    assert back == {"MIN_STRENGTH": "4.5", "TOL_PX": "3",
                    "LIQ_NEAREST": "True"}, back
    print("[4] SET command (%d params) + CFG parse OK" % len(PARAM_KEYS))

    # 板子端 PARAM_KEYS 与 PC 端一致
    bm = re.search(r"PARAM_KEYS = \(([\s\S]*?)\)", board_src)
    board_keys = re.findall(r'"([A-Z_]+)"', bm.group(1))
    assert tuple(board_keys) == PARAM_KEYS, (
        board_keys[:5], PARAM_KEYS[:5])
    print("[5] board/PC PARAM_KEYS identical (%d keys)" % len(PARAM_KEYS))
    assert 'STREAM_PORT = "onboard"' in board_src, "default must be zero-wiring"
    assert "UART.repl_uart()" in board_src, "onboard must use repl_uart()"
    print("[6] board defaults to zero-wiring onboard Type-C mode")
    print("ALL PASS - stream protocol ready")
    return 0


class App:
    def __init__(self, root, args):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk = tk, ttk
        self.root = root
        self.args = args
        self.q = queue.Queue()
        self.parser = FrameParser()
        self.ser = None
        self.reader = None
        self.vars = {}
        self.state = "NO LINE"
        self.status_text = "未连接"
        self.byte_count = 0
        self.img_count = 0
        self.t0 = time.time()
        self._photo = None
        self._build()
        self.root.after(40, self._drain)
        if args.port:
            self.port_var.set(args.port)
            self.root.after(200, self._connect)

    def _build(self):
        tk, ttk = self.tk, self.ttk
        self.root.title("K210 定容视觉 · 实时监控与调参")
        self.root.geometry("1180x880")

        top = ttk.Frame(self.root, padding=6)
        top.pack(side=tk.TOP, fill=tk.X)
        ttk.Label(top, text="串口").pack(side=tk.LEFT)
        self.port_var = tk.StringVar(value="")
        self.port_box = ttk.Combobox(top, textvariable=self.port_var, width=14)
        self.port_box.pack(side=tk.LEFT, padx=4)
        self.port_box["values"] = self._ports()
        ttk.Button(top, text="刷新", command=self._refresh_ports).pack(side=tk.LEFT)
        ttk.Label(top, text="波特率").pack(side=tk.LEFT, padx=(12, 0))
        self.baud_var = tk.StringVar(value=str(self.args.baud))
        ttk.Entry(top, textvariable=self.baud_var, width=9).pack(side=tk.LEFT, padx=4)
        self.btn_conn = ttk.Button(top, text="连接", command=self._toggle)
        self.btn_conn.pack(side=tk.LEFT, padx=8)
        self.link_var = tk.StringVar(value="未连接")
        ttk.Label(top, textvariable=self.link_var, foreground="#b00").pack(side=tk.LEFT)
        ttk.Label(top, text="本窗口同时看画面 + 串口输出（无需开 IDE）",
                  foreground="#a60").pack(side=tk.LEFT, padx=(14, 0))

        body = ttk.Frame(self.root, padding=6)
        body.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        left = ttk.LabelFrame(body, text="实时画面", padding=4)
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.canvas_img = tk.Canvas(left, width=640, height=480, bg="#202020")
        self.canvas_img.pack()
        logf = ttk.LabelFrame(left, text="串口输出（本窗口已接管 IDE 终端）", padding=4)
        logf.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.log_text = tk.Text(logf, height=7, wrap=tk.NONE, bg="#141414",
                                fg="#d8d8d8", font=("Consolas", 9))
        logs = ttk.Scrollbar(logf, orient=tk.VERTICAL,
                             command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=logs.set, state=tk.DISABLED)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        logs.pack(side=tk.RIGHT, fill=tk.Y)

        sendf = ttk.Frame(left, padding=(0, 4, 0, 0))
        sendf.pack(side=tk.TOP, fill=tk.X)
        self.cmd_var = tk.StringVar()
        cmd_entry = ttk.Entry(sendf, textvariable=self.cmd_var)
        cmd_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        cmd_entry.bind("<Return>", lambda e: self._send_cmd())
        ttk.Button(sendf, text="发送", command=self._send_cmd).pack(side=tk.LEFT, padx=4)
        ttk.Button(sendf, text="GET",
                   command=lambda: self._send("GET\n")).pack(side=tk.LEFT)
        ttk.Button(sendf, text="清空",
                   command=self._clear_log).pack(side=tk.LEFT, padx=4)

        right = ttk.Frame(body, width=420)
        right.pack(side=tk.RIGHT, fill=tk.Y)
        right.pack_propagate(False)

        pf = ttk.LabelFrame(right, text="行均值曲线", padding=4)
        pf.pack(side=tk.TOP, fill=tk.X)
        self.canvas_prof = tk.Canvas(pf, width=400, height=150, bg="#fafafa")
        self.canvas_prof.pack()

        par = ttk.LabelFrame(right, text="参数（改完点应用）", padding=4)
        par.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        cvs = tk.Canvas(par, width=400)
        scr = ttk.Scrollbar(par, orient=tk.VERTICAL, command=cvs.yview)
        inner = ttk.Frame(cvs)
        cvs.configure(yscrollcommand=scr.set)
        cvs.create_window((0, 0), window=inner, anchor="nw")
        cvs.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scr.pack(side=tk.RIGHT, fill=tk.Y)
        inner.bind("<Configure>", lambda e: cvs.configure(
            scrollregion=cvs.bbox("all")))
        row = 0
        for title, a, b in GROUPS:
            ttk.Label(inner, text=title, font=("", 9, "bold")).grid(
                row=row, column=0, columnspan=2, sticky="w", pady=(6, 2))
            row += 1
            for k in PARAM_KEYS[a:b]:
                ttk.Label(inner, text=k, width=20, anchor="w").grid(
                    row=row, column=0, sticky="w", padx=(6, 2))
                v = tk.StringVar(value="")
                ttk.Entry(inner, textvariable=v, width=12).grid(
                    row=row, column=1, sticky="w")
                self.vars[k] = v
                row += 1

        btns = ttk.Frame(right, padding=4)
        btns.pack(side=tk.TOP, fill=tk.X)
        ttk.Button(btns, text="应用到板子", command=self._apply).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text="读取板子", command=lambda: self._send("GET\n")).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text="恢复默认", command=lambda: self._send("DEF\n")).pack(side=tk.LEFT, padx=2)

        self.foot = tk.StringVar(value="未连接 · 选择串口后点连接")
        ttk.Label(self.root, textvariable=self.foot, anchor="w",
                  relief=tk.SUNKEN, padding=4).pack(side=tk.BOTTOM, fill=tk.X)

    def _ports(self):
        try:
            from serial.tools import list_ports
            return [p.device for p in list_ports.comports()]
        except Exception:
            return []

    def _refresh_ports(self):
        ports = self._ports()
        self.port_box["values"] = ports
        if ports and not self.port_var.get():
            self.port_var.set(ports[-1])

    def _toggle(self):
        if self.ser:
            self._disconnect()
        else:
            self._connect()

    def _connect(self):
        try:
            import serial
            port = self.port_var.get().strip()
            baud = int(self.baud_var.get())
            if not port:
                self.link_var.set("请选择串口")
                return
            self.ser = serial.Serial(port, baud, timeout=0.05)
            self.parser = FrameParser(
                text_sink=lambda s: self.q.put(("text", s)))
            self.reader = Reader(self.ser, self.parser, self.q)
            self.reader.start()
            self.link_var.set("已连接 " + port)
            self.btn_conn.configure(text="断开")
            self._send("GET\n")
        except Exception as e:
            self.link_var.set("失败: %s" % e)
            self.foot.set("COM 口只能被一个程序打开：先关闭 CanMV IDE / 串口助手")
            self.ser = None

    def _disconnect(self):
        if self.reader:
            self.reader.stop.set()
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None
        self.reader = None
        self.link_var.set("未连接")
        self.btn_conn.configure(text="连接")

    def _send(self, text):
        if not self.ser:
            self.foot.set("未连接，无法下发")
            return
        try:
            self.ser.write(text.encode())
        except Exception as e:
            self.foot.set("下发失败: %s" % e)

    def _apply(self):
        vals = dict((k, v.get().strip()) for k, v in self.vars.items()
                    if v.get().strip())
        if not vals:
            self.foot.set("参数为空")
            return
        self._send(build_set_command(vals))
        self.foot.set("已下发 %d 项参数，等待板子回显" % len(vals))

    def _append_log(self, s):
        tk = self.tk
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, s + "\n")
        if int(self.log_text.index("end-1c").split(".")[0]) > 500:
            self.log_text.delete("1.0", "2.0")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _clear_log(self):
        tk = self.tk
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _send_cmd(self):
        s = self.cmd_var.get().strip()
        if not s:
            return
        self._send(s + "\n")
        self.cmd_var.set("")

    def _drain(self):
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[0]
                if kind == "err":
                    self.foot.set("串口错误: %s" % item[1])
                    self._disconnect()
                elif kind == "text":
                    self._append_log(item[1])
                elif kind == "bytes":
                    self.byte_count += item[1]
                elif kind == "frame":
                    self._on_frame(item[1], item[2])
        except queue.Empty:
            pass
        dt = max(time.time() - self.t0, 0.001)
        self.foot.set("%s | img %d (%.1f fps) | %.1f KB/s | CRC错 %d" % (
            self.status_text, self.img_count, self.img_count / dt,
            self.byte_count / dt / 1024.0, self.parser.crc_errors))
        self.root.after(40, self._drain)

    def _on_frame(self, typ, payload):
        if typ == T_LOG:
            text = payload.decode("utf-8", "replace")
            self.status_text = text
            import re
            m = re.search(r"state=(.+?)\s+\w+=", text)
            if m:
                self.state = m.group(1).strip()
        elif typ == T_IMG:
            self._show_image(payload)
        elif typ == T_PROF:
            self._show_profile(payload)
        elif typ == T_CFG:
            cfg = parse_cfg(payload)
            for k, v in cfg.items():
                if k in self.vars:
                    self.vars[k].set(v)

    def _show_image(self, jpeg):
        try:
            from PIL import Image, ImageTk
        except ImportError:
            self.status_text = "缺少 Pillow：pip install pillow"
            return
        try:
            im = Image.open(io.BytesIO(jpeg)).convert("RGB")
            w, h = im.size
            scale = min(640.0 / w, 480.0 / h)
            dw, dh = int(w * scale), int(h * scale)
            im = im.resize((dw, dh))
            self._photo = ImageTk.PhotoImage(im)
            c = self.canvas_img
            c.delete("all")
            ox, oy = (640 - dw) // 2, (480 - dh) // 2
            c.create_image(ox, oy, anchor="nw", image=self._photo)
            cy = oy + dh / 2.0
            color = "#00d000" if self.state == "DONE" else (
                "#e8c000" if self.state in ("ADD", "SLOW ADD") else "#e03030")
            c.create_line(ox, cy, ox + dw, cy, fill=color, width=2)
            c.create_text(ox + 8, oy + 14, anchor="nw", text=self.state,
                          fill="#ffffff", font=("Arial", 18, "bold"))
            self.img_count += 1
        except Exception as e:
            self.status_text = "JPEG 解码失败: %s" % e

    def _show_profile(self, payload):
        try:
            y0, n, lo, span = struct.unpack("<HHff", payload[:12])
            q = payload[12:12 + n]
            if len(q) != n:
                return
            c = self.canvas_prof
            c.delete("all")
            W, H = 400, 150
            pts = []
            for i, v in enumerate(q):
                x = 4 + i * (W - 8) / max(n - 1, 1)
                y = H - 6 - (v / 255.0) * (H - 14)
                pts.extend((x, y))
            if len(pts) >= 4:
                c.create_line(*pts, fill="#1d6fb8", width=1)
            cx = 4 + (120 - y0) * (W - 8) / max(n - 1, 1)
            c.create_line(cx, 0, cx, H, fill="#e03030", dash=(3, 3))
            c.create_text(6, 6, anchor="nw", fill="#555",
                          text="lo=%.1f span=%.1f  center=120" % (lo, span))
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser(description="K210 定容视觉实时监控 / 调参")
    ap.add_argument("--port", default="", help="串口，如 COM10（不填则手动选）")
    ap.add_argument("--baud", type=int, default=460800,
                    help="板载 CH340 默认 460800；独立 UART1 模块可提到 921600")
    ap.add_argument("--selftest", action="store_true", help="只跑协议自测")
    args = ap.parse_args()
    if args.selftest:
        return _selftest()
    try:
        import serial  # noqa
    except ImportError:
        print("缺少 pyserial，请先运行: pip install pyserial pillow")
        return 1
    try:
        import tkinter  # noqa
    except ImportError:
        print("缺少 tkinter（Windows 自带 Python 一般都有）")
        return 1
    root = tkinter.Tk()
    App(root, args)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
