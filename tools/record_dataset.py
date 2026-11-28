# -*- coding: utf-8 -*-
"""
record_dataset.py -- 接收 10_record_stream.py 的帧，录成数据集存到电脑

官方文档依据见 k210/10_record_stream.py 顶部。板端协议（勿与 06 混淆）：
    AA 55 | TYPE(1) | SEQ(2,LE) | LEN(4,LE) | PAYLOAD | CRC8(1)
    CRC8(poly 0x07) 只覆盖 TYPE+SEQ+LEN 共 7 字节。
    TYPE 1=LOG 2=IMG 3=PROF 4=END
    PROF = <HHfH> Y0,NSAMP,L_TO_GRAY,ROW_STEP + NSAMP*<h> L*10 + NSAMP*<h> a*10

产出目录结构：
    <out>/
        frames/00000.jpg ...        # 每帧 JPEG（可用于看图/标注）
        profiles.jsonl              # 每帧板端原始 L/a 行曲线（仿真的数据源）
        video.mjpeg                 # 顺序拼接的 JPEG 流，可直接回看
        meta.json                   # 录制参数、帧数、板端配置快照
        README.txt                  # 下一步怎么用 replay_sim.py

用法：
    python tools/record_dataset.py --port COM9 --baud 460800 \
           --out dataset/session01 --seconds 60
    # 板端 IDE 点运行 10_record_stream.py 后，IDE 会断连（REPL 串口被接管），
    # 本脚本打开同一个 COM 口、发 START，然后手扶相机移动 / 加水。
    # Ctrl+C 或 --seconds 到点会发 STOP，板端自动把 REPL 恢复成 115200。

依赖：pyserial（pip install pyserial）。Pillow 可选，仅用于校验 JPEG。
自检：python tools/record_dataset.py --selftest
"""
import os
import sys
import json
import time
import struct
import argparse

MAGIC = b"\xAA\x55"
T_LOG, T_IMG, T_PROF, T_END = 1, 2, 3, 4
HEAD_LEN = 9          # MAGIC(2) + TYPE(1) + SEQ(2) + LEN(4)


def crc8(buf):
    crc = 0
    for b in buf:
        crc ^= b
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x07) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


class FrameParser:
    """分片安全；非帧字节（REPL 日志/乱码）按行旁路，不当成帧。"""

    def __init__(self, text_sink=None):
        self.buf = bytearray()
        self.text = bytearray()
        self.text_sink = text_sink
        self.bad_crc = 0
        self.need_sync = False

    def _emit_text(self, s):
        if self.text_sink:
            self.text_sink(s)

    def feed(self, data):
        """返回 [(typ, seq, payload), ...]"""
        out = []
        self.buf.extend(data)
        while True:
            # 找帧头
            i = self.buf.find(MAGIC)
            if i < 0:
                # 没有帧头：全部按旁路文本处理，只保留最后 1 字节（可能是 AA）
                if len(self.buf) > 1:
                    self.text.extend(self.buf[:-1])
                    del self.buf[:-1]
                break
            if i > 0:
                self.text.extend(self.buf[:i])
                del self.buf[:i]
            if len(self.buf) < HEAD_LEN:
                break
            typ = self.buf[2]
            seq = struct.unpack_from("<H", self.buf, 3)[0]
            length = struct.unpack_from("<I", self.buf, 5)[0]
            total = HEAD_LEN + length + 1
            if length > 2 * 1024 * 1024:      # 明显异常，重新同步
                self.need_sync = True
                del self.buf[0]
                continue
            if len(self.buf) < total:
                break
            payload = bytes(self.buf[HEAD_LEN:HEAD_LEN + length])
            crc = self.buf[HEAD_LEN + length]
            head_tail = bytes(self.buf[2:HEAD_LEN])   # TYPE+SEQ+LEN
            del self.buf[:total]
            if crc8(head_tail) != crc:
                self.bad_crc += 1
                continue
            out.append((typ, seq, payload))
        # 把累积的旁路文本按行吐出去
        while b"\n" in self.text:
            line, rest = self.text.split(b"\n", 1)
            self._emit_text(line.decode("utf-8", "replace").rstrip())
            self.text[:] = rest
        return out


def unpack_profile(payload):
    """返回 dict：y0, n, l_to_gray, row_step, L[], a[]（原始 L 0~100 / a -128~127）"""
    y0, n, l2g, step = struct.unpack_from("<HHfH", payload, 0)
    off = 10
    vals = struct.unpack_from("<%dh" % (2 * n), payload, off)
    L = [v / 10.0 for v in vals[:n]]
    A = [v / 10.0 for v in vals[n:]]
    return {"y0": y0, "n": n, "l_to_gray": l2g, "row_step": step,
            "L": L, "a": A}


def ensure_dir(p):
    os.makedirs(p, exist_ok=True)


def write_readme(out, used_frames):
    txt = """录制数据集
==========

frames/        每帧 JPEG，按到达顺序编号。可用看图工具翻看、人工标注液面位置。
profiles.jsonl 每帧板端原始 L/a 行曲线（get_statistics 直出，口径与板上 100% 一致）。
video.mjpeg    顺序拼接的 JPEG 流，可直接回看。

回看视频（任选其一）：
    ffplay -f mjpeg -framerate 7 video.mjpeg
    vlc video.mjpeg
    ffmpeg -f mjpeg -framerate 7 -i video.mjpeg -c:v libx264 -pix_fmt yuv420p video.mp4

离线仿真与参数优化：
    python tools/replay_sim.py --dataset <本目录>

可选人工标注（几帧即可，用于有监督评分）：
    建 labels.csv，每行 "帧序号,液面y,刻线y"，例如
        0,132,120
        30,128,120
    然后 python tools/replay_sim.py --dataset <本目录> --labels labels.csv

共录制 __N__ 帧。
""".replace("__N__", str(used_frames))
    with open(os.path.join(out, "README.txt"), "w", encoding="utf-8") as f:
        f.write(txt)


def selftest():
    p = FrameParser()
    frames = []

    def mk(typ, seq, payload):
        h = MAGIC + bytes([typ]) + struct.pack("<HI", seq, len(payload))
        return h + payload + bytes([crc8(h[2:])])

    # PROF 帧构造
    n = 112
    prof = struct.pack("<HHfH", 8, n, 2.4, 2)
    prof += struct.pack("<%dh" % (2 * n), *([670] * n + [120] * n))
    frames.append(("PROF", mk(T_PROF, 1, prof)))
    jpg = b"\xff\xd8FAKEJPEG\xff\xd9"
    frames.append(("IMG", mk(T_IMG, 2, jpg)))
    frames.append(("LOG", mk(T_LOG, 3, b"f=30 fps=6.9 free=700000")))
    frames.append(("END", mk(T_END, 4, b"stop")))

    # 分片喂入 + 混入非帧文本
    stream = b"==== record stream v1 ====\n" + b"".join(x[1] for x in frames)
    got = []
    for i in range(0, len(stream), 7):
        got += p.feed(stream[i:i + 7])
    assert len(got) == 4, "expected 4 frames, got %d" % len(got)
    assert got[0][0] == T_PROF and got[1][0] == T_IMG
    assert got[1][2] == jpg
    assert p.bad_crc == 0
    d = unpack_profile(got[0][2])
    assert d["n"] == n and d["row_step"] == 2 and abs(d["l_to_gray"] - 2.4) < 1e-5
    assert abs(d["L"][0] - 67.0) < 1e-6 and abs(d["a"][0] - 12.0) < 1e-6

    # 坏 CRC 应被拒绝
    bad = bytearray(mk(T_LOG, 9, b"bad"))
    bad[-1] ^= 0xFF
    p2 = FrameParser()
    assert p2.feed(bytes(bad)) == [] and p2.bad_crc == 1
    print("SELFTEST OK: fragmentation, mixed text, CRC reject, profile unpack")
    return True


def main():
    ap = argparse.ArgumentParser(description="录制 K210 板端帧到电脑")
    ap.add_argument("--port", required=False, help="串口，如 COM9 / /dev/ttyUSB0")
    ap.add_argument("--baud", type=int, default=460800)
    ap.add_argument("--out", default="dataset/session01")
    ap.add_argument("--seconds", type=float, default=0,
                    help="录制秒数，0 = 直到 Ctrl+C")
    ap.add_argument("--max-frames", type=int, default=0, help="帧数上限，0=不限")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return

    if not args.port:
        ap.error("需要 --port，例如 --port COM9（或用 --selftest 自检）")

    try:
        import serial
    except ImportError:
        print("缺少 pyserial，请先： pip install pyserial")
        sys.exit(1)

    out = os.path.abspath(args.out)
    frames_dir = os.path.join(out, "frames")
    ensure_dir(frames_dir)
    mjpeg_path = os.path.join(out, "video.mjpeg")
    jsonl_path = os.path.join(out, "profiles.jsonl")
    meta_path = os.path.join(out, "meta.json")

    try:
        ser = serial.Serial(args.port, args.baud, timeout=0.05)
    except Exception as e:
        print("打不开串口 %s：%s" % (args.port, e))
        print("确认：① IDE 已断开连接（同一 COM 口只能一个程序打开）"
              " ② 设备管理器里的端口号 ③ 波特率与板端 UART_BAUD 一致")
        sys.exit(1)

    parser = FrameParser(text_sink=lambda s: print("[board] %s" % s))
    mjpeg = open(mjpeg_path, "wb")
    jsonl = open(jsonl_path, "w", encoding="utf-8")

    meta = {"port": args.port, "baud": args.baud,
            "started": time.strftime("%Y-%m-%d %H:%M:%S"),
            "frames": 0, "profiles": 0, "bad_crc": 0,
            "protocol": "AA55|TYPE|SEQ2|LEN4|PAYLOAD|CRC8",
            "source": "k210/10_record_stream.py"}
    pending = None
    img_count = 0
    t0 = time.time()
    ended = False
    print("[rec] %s @ %d -> %s" % (args.port, args.baud, out))
    if args.seconds > 0:
        print("[rec] 发送 START ... 录制中，请等 %g 秒自动 STOP（这期间不要按 Ctrl+C）"
              % args.seconds)
    else:
        print("[rec] 发送 START ... 录制中，录完按 Ctrl+C 停止")

    try:
        ser.reset_input_buffer()
    except Exception:
        pass
    ser.write(b"START\n")
    ser.flush()

    try:
        while True:
            if args.seconds > 0 and time.time() - t0 >= args.seconds:
                print("[rec] 到时，发送 STOP")
                break
            if args.max_frames and meta["frames"] >= args.max_frames:
                print("[rec] 达到帧数上限")
                break
            try:
                data = ser.read(4096)
            except Exception as e:
                print("[rec] read error -> %s" % e)
                break
            if not data:
                continue
            for typ, seq, payload in parser.feed(data):
                if typ == T_LOG:
                    print("[board] %s" % payload.decode("utf-8", "replace"))
                elif typ == T_PROF:
                    try:
                        pending = unpack_profile(payload)
                        pending["seq"] = seq
                    except Exception as e:
                        print("[warn] bad profile -> %s" % e)
                elif typ == T_IMG:
                    fn = "frames/%05d.jpg" % img_count
                    with open(os.path.join(out, fn), "wb") as f:
                        f.write(payload)
                    mjpeg.write(payload)
                    img_count += 1
                    meta["frames"] = img_count
                    if pending is not None:
                        pending["img"] = fn
                        jsonl.write(json.dumps(pending, separators=(",", ":")) + "\n")
                        jsonl.flush()
                        meta["profiles"] += 1
                        pending = None
                elif typ == T_END:
                    print("[board] END: %s" % payload.decode("utf-8", "replace"))
                    ended = True
                    break
            if ended:
                break
    except KeyboardInterrupt:
        print("\n[rec] Ctrl+C，发送 STOP")
    finally:
        try:
            ser.write(b"STOP\n")
            ser.flush()
            time.sleep(0.1)
        except Exception:
            pass
        mjpeg.close()
        jsonl.close()
        ser.close()
        meta["bad_crc"] = parser.bad_crc
        meta["elapsed_s"] = round(time.time() - t0, 1)
        meta["ended_by_board"] = ended
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2, ensure_ascii=False)
        write_readme(out, img_count)
        print("[rec] 完成：%d 帧 / %d 条曲线 / 坏CRC %d / %.1fs"
              % (img_count, meta["profiles"], parser.bad_crc,
                 meta["elapsed_s"]))
        if img_count == 0:
            print("[rec] 警告：一帧都没收到。检查：① IDE 里是否出现 "
                  "\"[rec] waiting for PC 'START'\"（即 10_record_stream.py 真的在跑）"
                  " ② 板子端波特率是否 460800 ③ 是否被 IDE 抢着同一个 COM 口")
        print("[rec] 目录：%s" % out)
        print("[rec] 下一步： python tools/replay_sim.py --dataset %s" % out)


if __name__ == "__main__":
    main()
