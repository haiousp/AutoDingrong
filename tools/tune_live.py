# -*- coding: utf-8 -*-
"""
tune_live.py -- 录制数据集的「实时调参工作台」

和 replay_sim.py 的区别：
    replay_sim.py  = 批处理：跑一次 -> 出静态报告
    tune_live.py   = 交互式：浏览器里逐帧播放真实画面，拖参数滑块 -> 立刻
                     用 09 原版算法重算整段录像 -> 标注线/曲线/指标实时更新。

关键设计（避免之前踩过的「仿真口径和板上不一致」）：
    * 后端直接 import replay_sim.py 的 load_algo / replay / score，
      算法代码就是 k210/09_volumetric_color.py 的算法区，没有第二份 JS 实现。
    * 数据源仍是 profiles.jsonl 里板端 get_statistics() 直出的原始 L/a 曲线，
      不是从 JPEG 反算的近似值。
    * 参数名、默认值全部从 09 的配置区读，导出文本可直接粘回 09。

用法：
    python tools/tune_live.py --dataset dataset/session01
    python tools/tune_live.py --dataset dataset/session01 --port 8765
    python tools/tune_live.py --dataset dataset/session01 --labels labels.csv
    python tools/tune_live.py --demo          # 没录数据时先用合成数据集体验
    python tools/tune_live.py --selftest      # 不起服务，跑端到端自测

依赖：仅 Python 标准库（不需要 numpy / opencv / flask / pyserial）。
浏览器打开 http://127.0.0.1:8765 ，Ctrl+C 结束。
"""
import os
import sys
import json
import time
import copy
import types
import math
import argparse
import threading
import webbrowser
import tempfile
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import replay_sim as sim  # noqa: E402  -- 复用 09 算法区加载/重放/评分

MUTEX = threading.Lock()

# ---------------- 可调参数定义 ----------------
# k=09 里的变量名；label/hint 用于在界面上回答「该调哪个、调了会怎样」。
PARAM_DEFS = [
    # --- 液面（最常调） ---
    {"k": "MIN_LIQ_GRAD", "g": "液面识别", "label": "液面阶跃阈值",
     "min": 1.5, "max": 12.0, "step": 0.5,
     "hint": "a 色度通道的阶跃强度低于它就不算液面。抓不到液面→调小；反光乱入→调大"},
    {"k": "GRAD_SPAN", "g": "液面识别", "label": "阶跃窗口行数",
     "min": 4, "max": 16, "step": 1,
     "hint": "用相隔多少行算落差。液面是渐变的就调大，要精确定位就调小"},
    {"k": "LIQ_Y_BELOW", "g": "液面识别", "label": "刻线下方搜索范围",
     "min": 10, "max": 90, "step": 5,
     "hint": "窗口越大越容易把圆台过渡/瓶底反光收进来。干扰多就缩小"},
    {"k": "LIQ_Y_ABOVE", "g": "液面识别", "label": "刻线上方搜索范围",
     "min": 10, "max": 90, "step": 5,
     "hint": "主要用于判 OVER。窗口太大也会收进瓶口/滴嘴"},
    {"k": "MIN_LIQ_GAP", "g": "液面识别", "label": "贴线判定间隙",
     "min": 1, "max": 8, "step": 1,
     "hint": "液面离刻线小于它就直接算合拢。太大会造成最后几毫米没读数"},
    {"k": "LIQ_SMOOTH_ALPHA", "g": "液面识别", "label": "delta 平滑系数",
     "min": 0.1, "max": 1.0, "step": 0.05,
     "hint": "越小越稳但越滞后。加水时数字爬得慢就调大"},
    {"k": "MERGE_HOLD_FRAMES", "g": "液面识别", "label": "合拢保持帧数",
     "min": 0, "max": 15, "step": 1,
     "hint": "液面偶发丢帧时保持 DONE 多久。太大会假 DONE"},
    {"k": "LIQ_NEAREST", "g": "液面识别", "label": "窗口内取最近",
     "kind": "bool",
     "hint": "开=取离刻线最近的阶跃（真液面在旁边）；关=取最强的（容易被反光抢走）"},
    {"k": "DELTA_SIGN", "g": "液面识别", "label": "delta 方向",
     "kind": "enum", "options": [1, -1],
     "hint": "加水时 delta 应单调变小趋近 0；若反而变大，切到 -1"},
    # --- 刻线 ---
    {"k": "MIN_STRENGTH", "g": "刻线", "label": "刻线峰最低强度",
     "min": 1.0, "max": 12.0, "step": 0.5,
     "hint": "太低会把反光当刻线，太高会丢线。看 sig 数值定"},
    {"k": "L_TO_GRAY", "g": "刻线", "label": "L→灰度归一化系数",
     "min": 1.5, "max": 3.5, "step": 0.1,
     "hint": "LAB 的 L(0~100) 乘多少变成灰度量纲。改它会重新展开整段曲线"},
    {"k": "PROFILE_EMA", "g": "刻线", "label": "曲线帧间平滑",
     "min": 0.0, "max": 0.9, "step": 0.05,
     "hint": "抗抖动但带来滞后；0=不做平滑"},
    {"k": "TOL_PX", "g": "刻线", "label": "对线容差",
     "min": 1, "max": 8, "step": 1,
     "hint": "err 落在 ±这个值内才算 aligned，液面门控才开"},
    {"k": "SMOOTH_ALPHA", "g": "刻线", "label": "err 平滑系数",
     "min": 0.1, "max": 1.0, "step": 0.05,
     "hint": "影响 aligned 抖动。越大跟得越快也越容易跳"},
    {"k": "LOCK_WIN", "g": "刻线", "label": "锁定跟踪窗口",
     "min": 2, "max": 14, "step": 1,
     "hint": "锁定后只在这个范围内认峰，防止被液面带走"},
    {"k": "LOCK_FRAMES", "g": "刻线", "label": "连续几帧才锁",
     "min": 1, "max": 8, "step": 1,
     "hint": "锁太快容易锁错，太慢 aligned 起不来"},
    {"k": "LOST_HOLD_FRAMES", "g": "刻线", "label": "丢线保持帧数",
     "min": 0, "max": 15, "step": 1,
     "hint": "加水瞬间反光让峰消失时，撑住不闪 NO LINE"},
    {"k": "SEEK_NEAR_PX", "g": "刻线", "label": "初始寻线中心范围",
     "min": 20, "max": 110, "step": 5,
     "hint": "只认画面中心多近的峰。手扶相机大范围移动时别设太小"},
    # --- 状态机 ---
    {"k": "ADD_SLOW_PX", "g": "状态机", "label": "快加/慢滴分界",
     "min": 4, "max": 30, "step": 1,
     "hint": "delta 大于它=ADD，介于它与容差之间=SLOW ADD"},
    {"k": "OVER_PX", "g": "状态机", "label": "超量阈值",
     "min": -12, "max": 0, "step": 1,
     "hint": "delta 小于它判 OVER。实际越过刻线多少算超，就调这里"},
    {"k": "EMPTY_AS_ADD", "g": "状态机", "label": "空瓶也显示 ADD",
     "kind": "bool",
     "hint": "关掉后没找到液面会显示 NO LIQUID，便于调试"},
]

# 自动优化 / 敏感度只扫这些（改动收益最明显的一组）
CORE_KEYS = ["MIN_LIQ_GRAD", "MIN_STRENGTH", "LIQ_Y_BELOW", "GRAD_SPAN",
             "MIN_LIQ_GAP", "LOCK_WIN", "L_TO_GRAY"]

BY_KEY = dict((d["k"], d) for d in PARAM_DEFS)


def clamp(defn, v):
    kind = defn.get("kind")
    if kind == "bool":
        return bool(v)
    if kind == "enum":
        try:
            v = int(v)
        except Exception:
            return defn["options"][0]
        return v if v in defn["options"] else defn["options"][0]
    try:
        v = float(v)
    except Exception:
        return None
    lo, hi = float(defn["min"]), float(defn["max"])
    return max(lo, min(hi, v))


def is_int_param(d):
    """step/min/max 都是整数 => 该参数会进 range() / 比较索引，必须是 int。"""
    try:
        return (float(d["step"]) == int(float(d["step"]))
                and float(d["min"]) == int(float(d["min"]))
                and float(d["max"]) == int(float(d["max"])))
    except Exception:
        return False


def as_number(v, d=None):
    """整数值保持 int，避免把 GRAD_SPAN 变成 8.0 影响 range()。"""
    if isinstance(v, bool):
        return v
    if d is not None and is_int_param(d):
        return int(round(float(v)))
    f = float(v)
    return int(f) if f == int(f) else f


# ---------------- 数据集 / 算法状态 ----------------
class Workspace(object):
    def __init__(self, dataset, labels_path=None):
        self.dataset = os.path.abspath(dataset)
        self.frames_dir = os.path.join(self.dataset, "frames")
        prof = os.path.join(self.dataset, "profiles.jsonl")
        if not os.path.exists(prof):
            raise RuntimeError("找不到 %s\n先跑： python tools/record_dataset.py "
                               "--port COM9 --out %s" % (prof, dataset))
        self.rows = sim.read_profiles(prof)
        if not self.rows:
            raise RuntimeError("profiles.jsonl 是空的，没有可重放的帧")
        self.labels = sim.read_labels(labels_path) if labels_path else {}
        self.ns = sim.load_algo()
        self.cur = sim.make_runner(self.ns, [])
        self.defaults = {}
        for d in PARAM_DEFS:
            k = d["k"]
            if k in self.ns:
                self.defaults[k] = self.ns[k]
            else:
                self.defaults[k] = (False if d.get("kind") == "bool"
                                    else (d["options"][0] if d.get("kind") == "enum"
                                          else (d["min"] + d["max"]) / 2.0))
        self.params = dict(self.defaults)
        self._cache_key = None
        self._cache_frames = None
        self.imgs = []
        for r in self.rows:
            rel = r.get("img") or ""
            p = os.path.join(self.dataset, rel.replace("/", os.sep))
            self.imgs.append(p if os.path.exists(p) else None)
        self.cy = self.ns["CY"] if "CY" in self.ns else 120
        self.h = self.ns["Y1"] - self.ns["Y0"] if "Y1" in self.ns else 224

    def frames_for(self, l2g):
        key = round(float(l2g), 4)
        if self._cache_key == key and self._cache_frames is not None:
            return self._cache_frames
        length = 224
        out = []
        for row in self.rows:
            step = max(1, int(row.get("row_step", 1)))
            L, A = row["L"], row["a"]
            pg, pa = [], []
            for i in range(length):
                k = min(i // step, len(L) - 1)
                pg.append(float(L[k]) * key)
                pa.append(float(A[k]))
            out.append((pg, pa))
        self._cache_key = key
        self._cache_frames = out
        return out

    def apply(self, params):
        for k, v in params.items():
            d = BY_KEY.get(k)
            if d is None:
                continue
            cv = clamp(d, v)
            if cv is None:
                continue
            if d.get("kind") not in ("bool", "enum"):
                cv = as_number(cv, d)
            self.ns[k] = cv
            self.params[k] = cv
        return dict(self.params)

    def run(self, params=None, want_records=True):
        """用给定参数把整段录像从头重放一遍，返回 (score, metrics, records)。"""
        if params is not None:
            self.apply(params)
        frames = self.frames_for(self.params.get("L_TO_GRAY", 2.4))
        rec = sim.replay(self.ns, self.cur, frames, self.labels)
        s, m = sim.score(rec, self.labels)
        return s, m, (rec if want_records else None)

    def compact(self, rec):
        out = []
        for r in rec:
            out.append([
                r["i"],
                None if r["y_line"] is None else round(r["y_line"], 1),
                None if r["y_m"] is None else round(r["y_m"], 1),
                None if r["delta"] is None else round(r["delta"], 1),
                round(r["sig"], 1), round(r["liq"], 1),
                int(bool(r["aligned"])), int(bool(r["locked"])),
                r["state"],
            ])
        return out

    def sensitivity(self):
        """单参数扰动，回答「现在最该调哪个数、往哪个方向调」。"""
        base_params = dict(self.params)
        base_s, _, _ = self.run(base_params)
        results = []
        for k in CORE_KEYS:
            d = BY_KEY[k]
            cur = base_params[k]
            step = float(d["step"])
            best_gain, best_val, best_s = 0.0, cur, base_s
            for sign in (-1, 1):
                v = clamp(d, float(cur) + sign * step * 2)
                if float(v) == float(cur):
                    continue
                p2 = dict(base_params)      # 每次都从基线出发，扰动不能累积
                p2[k] = as_number(v, d)
                s2, _, _ = self.run(p2, want_records=False)
                if s2 - base_s > best_gain:
                    best_gain, best_val, best_s = s2 - base_s, as_number(v, d), s2
            results.append({"k": k, "label": d["label"], "gain": round(best_gain, 2),
                            "cur": cur, "suggest": best_val, "hint": d["hint"],
                            "base": round(base_s, 2), "after": round(best_s, 2)})
        self.run(base_params, want_records=False)   # 恢复，别把参数留在扰动值
        results.sort(key=lambda x: -x["gain"])
        return {"base": round(base_s, 2), "items": results}

    def optimize(self):
        """坐标下降快速建议：只扫 CORE_KEYS 的代表性候选。

        60 秒录像约 420 帧，全量 × 117 组要 50 秒。这里用「帧等距子集」
        试算、最后用**全量录像**验证，并把不升反降的结果回退，保证不会
        给你一组比现在更差的参数。要穷举请用 replay_sim.py --grid full。
        """
        before, _, _ = self.run()
        base_params = dict(self.params)
        frames_all = self.frames_for(self.params.get("L_TO_GRAY", 2.4))
        stride = max(1, int(math.ceil(len(frames_all) / 60.0)))
        sframes = frames_all[::stride] if stride > 1 else None

        def trial(p):
            self.apply(p)
            if sframes is not None:
                r = sim.replay(self.ns, self.cur, sframes, None)
                return sim.score(r, None)[0]
            r = sim.replay(self.ns, self.cur, frames_all, self.labels)
            return sim.score(r, self.labels)[0]

        def candidates(d, cur):
            lo, hi, st = float(d["min"]), float(d["max"]), float(d["step"])
            vals = [float(cur)]
            for j in (-2, -1, 1, 2):
                vals.append(float(cur) + j * st)
            for frac in (0.15, 0.5, 0.85):       # 少量全范围代表值，量化到 step 网格
                raw = lo + (hi - lo) * frac
                vals.append(lo + round((raw - lo) / st) * st)
            out, seen = [], []
            for v in vals:
                v = as_number(clamp(d, v), d)
                if float(v) not in seen:
                    seen.append(float(v))
                    out.append(v)
            out.sort(key=lambda v: abs(float(v) - float(cur)))
            return out

        best = dict(base_params)
        best_s = trial(best)
        trials = 1
        for k in CORE_KEYS:
            d = BY_KEY[k]
            for v in candidates(d, best[k]):
                p2 = dict(best)
                p2[k] = v
                s2 = trial(p2)
                trials += 1
                if s2 > best_s + 1e-6:
                    best_s, best[k] = s2, v
        # 全量验证：子集试算只是加速，最终分数/曲线必须以完整录像为准
        s, m, rec = self.run(best)
        if s < before - 1e-6:                     # 不许变差
            best = dict(base_params)
            s, m, rec = self.run(best)
        return {"before": round(before, 2), "after": round(s, 2),
                "trials": trials, "params": best, "metrics": m,
                "records": self.compact(rec),
                "stride": stride, "n": len(frames_all)}

    def export_text(self, params):
        changed = []
        for d in PARAM_DEFS:
            k = d["k"]
            v = params.get(k, self.defaults[k])
            if v != self.defaults[k]:
                changed.append((k, v))
        if not changed:
            return ("# 当前配置与 09 默认值完全一致 —— 不用改任何参数。\n"
                    "# 把整段录像播一遍，看标注线贴不贴液面即可。\n")
        lines = ["# 由 tune_live.py 生成，粘回 k210/09_volumetric_color.py 顶部配置区",
                 "# 数据集：%s" % self.dataset, ""]
        for k, v in changed:
            lines.append("%s = %s" % (k, repr(v)))
        lines.append("")
        lines.append("# 上板验收：加水时 ad=|delta| 单调变小到 0，")
        lines.append("# state 走 ADD -> SLOW ADD -> DONE -> OVER")
        return "\n".join(lines)


# ---------------- HTTP ----------------
class Handler(BaseHTTPRequestHandler):
    ws = None

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        ws = Handler.ws
        if u.path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
            return
        if u.path == "/api/init":
            with MUTEX:
                s, m, rec = ws.run()
                defs = []
                for d in PARAM_DEFS:
                    dd = dict(d)
                    dd["default"] = ws.defaults.get(d["k"])
                    defs.append(dd)
                self._json({
                    "ok": True, "n": len(ws.rows), "cy": ws.cy,
                    "params": defs, "values": dict(ws.params),
                    "defaults": dict(ws.defaults),
                    "labels": len(ws.labels),
                    "dataset": ws.dataset,
                    "has_frames": sum(1 for p in ws.imgs if p),
                    "records": ws.compact(rec), "score": round(s, 2),
                    "metrics": m,
                })
            return
        if u.path == "/api/frame":
            try:
                i = int(q.get("i", ["0"])[0])
            except ValueError:
                i = 0
            ws = Handler.ws
            p = ws.imgs[i] if 0 <= i < len(ws.imgs) else None
            if not p:
                self._send(404, b"", "image/jpeg")
                return
            with open(p, "rb") as f:
                self._send(200, f.read(), "image/jpeg")
            return
        if u.path == "/api/curve":
            try:
                i = int(q.get("i", ["0"])[0])
            except ValueError:
                i = 0
            ws = Handler.ws
            with MUTEX:
                frames = ws.frames_for(ws.params.get("L_TO_GRAY", 2.4))
                pg, pa = frames[max(0, min(i, len(frames) - 1))]
            self._json({"L": [round(v / max(ws.params.get("L_TO_GRAY", 2.4), 0.1), 1)
                              for v in pg[::2]],
                        "a": [round(v, 1) for v in pa[::2]],
                        "y0": ws.ns.get("Y0", 8)})
            return
        self._send(404, "not found", "text/plain; charset=utf-8")

    def do_POST(self):
        u = urlparse(self.path)
        ws = Handler.ws
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception as e:
            self._json({"ok": False, "error": "bad json: %s" % e}, 400)
            return
        try:
            with MUTEX:
                if u.path == "/api/recompute":
                    s, m, rec = ws.run(body.get("params"))
                    self._json({"ok": True, "records": ws.compact(rec),
                                "metrics": m, "score": round(s, 2),
                                "values": dict(ws.params)})
                elif u.path == "/api/sensitivity":
                    ws.apply(body.get("params"))
                    self._json(dict({"ok": True}, **ws.sensitivity()))
                elif u.path == "/api/optimize":
                    ws.apply(body.get("params"))
                    r = ws.optimize()
                    r["ok"] = True
                    self._json(r)
                elif u.path == "/api/export":
                    p = ws.apply(body.get("params"))
                    self._json({"ok": True, "text": ws.export_text(p),
                                "values": dict(ws.params)})
                else:
                    self._json({"ok": False, "error": "unknown endpoint"}, 404)
        except Exception as e:
            import traceback
            traceback.print_exc()
            self._json({"ok": False, "error": str(e)}, 500)


# ---------------- 前端（单页，原生 JS，零依赖） ----------------
PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>容量瓶视觉 · 实时调参台</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#10141c;color:#dfe6f0;font:13px/1.5 "Segoe UI","Microsoft YaHei",sans-serif}
a{color:#6fb6ff}
header{display:flex;align-items:center;gap:16px;padding:10px 18px;background:#171d28;border-bottom:1px solid #2a3444}
header h1{font-size:15px;margin:0;font-weight:600;letter-spacing:.5px}
.sub{color:#8593a8;font-size:12px}
.wrap{display:grid;grid-template-columns:minmax(420px,1fr) 360px;gap:14px;padding:14px;align-items:start}
.card{background:#171d28;border:1px solid #2a3444;border-radius:8px;padding:12px;margin-bottom:12px}
.card h2{font-size:12px;margin:0 0 10px;color:#8fa4c0;text-transform:uppercase;letter-spacing:1px;font-weight:600}
.stage{position:relative;width:100%;aspect-ratio:4/3;background:#000;border:1px solid #33405a;border-radius:4px;overflow:hidden}
.stage img{width:100%;height:100%;object-fit:fill;display:block}
.stage canvas{position:absolute;inset:0;width:100%;height:100%}
.ln{position:absolute;left:0;width:100%;height:2px;pointer-events:none}
.ln span{position:absolute;right:4px;top:-16px;font-size:11px;padding:1px 5px;border-radius:3px;background:rgba(0,0,0,.65);white-space:nowrap}
#lnLine{background:#4ea1ff;box-shadow:0 0 6px #4ea1ff}
#lnLiq{background:#ff9f43;box-shadow:0 0 6px #ff9f43}
#lnCenter{border-top:1px dashed rgba(200,210,230,.55);height:0}
#band{position:absolute;left:0;width:100%;background:rgba(255,214,80,.13);pointer-events:none}
#demo{display:none;position:absolute;inset:0;width:100%;height:100%}
#noimg{display:none;position:absolute;top:50%;width:100%;text-align:center;color:#7a879c;font-size:12px}
.ctl{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:10px}
button{background:#243044;color:#dfe6f0;border:1px solid #3a4a63;border-radius:5px;padding:5px 11px;cursor:pointer;font-size:12px}
button:hover{background:#2e3d57}
button.pri{background:#1f6feb;border-color:#1f6feb;color:#fff}
button.pri:hover{background:#2b7ff5}
button:disabled{opacity:.45;cursor:wait}
input[type=range]{width:100%;accent-color:#4ea1ff}
.seek{flex:1;min-width:150px}
.badge{display:inline-block;padding:2px 9px;border-radius:11px;font-weight:600;font-size:12px}
.kv{display:grid;grid-template-columns:repeat(4,1fr);gap:7px;margin-top:10px}
.kv div{background:#101722;border:1px solid #26324a;border-radius:5px;padding:6px 8px}
.kv b{display:block;font-size:16px;color:#e8f0ff;font-weight:600}
.kv small{color:#7c8ba3;font-size:10px}
#timeline{width:100%;height:110px;display:block;background:#101722;border:1px solid #26324a;border-radius:4px;cursor:crosshair}
.pgroup{margin-bottom:12px}
.pgroup>h3{font-size:11px;color:#6fb6ff;margin:0 0 7px;padding-bottom:4px;border-bottom:1px solid #26324a;font-weight:600}
.prow{margin-bottom:9px}
.prow .top{display:flex;justify-content:space-between;align-items:baseline;gap:6px}
.prow label{color:#cdd8e8;font-size:12px}
.prow .val{font-family:Consolas,monospace;color:#ffd166;font-size:12px;min-width:42px;text-align:right}
.prow .hint{color:#6f7f96;font-size:10px;line-height:1.35;margin-top:2px}
.prow.changed label{color:#ffd166}
.prow.changed label::before{content:"● ";color:#ffd166}
.chk{display:flex;align-items:center;gap:8px;margin-bottom:8px}
.chk label{font-size:12px}
select{background:#101722;color:#dfe6f0;border:1px solid #3a4a63;border-radius:4px;padding:3px 6px}
#metrics{display:grid;grid-template-columns:repeat(3,1fr);gap:6px}
#metrics div{background:#101722;border:1px solid #26324a;border-radius:5px;padding:6px}
#metrics b{display:block;font-size:15px;color:#9fd6a0}
#metrics small{color:#7c8ba3;font-size:10px}
#sens{margin-top:8px;font-size:11px;color:#9fb0c8}
#sens .it{padding:5px 6px;background:#101722;border:1px solid #26324a;border-radius:4px;margin-bottom:4px}
#sens .it b{color:#ffd166}
pre{background:#0b1019;border:1px solid #26324a;border-radius:5px;padding:9px;color:#b9e6bd;font-size:11px;white-space:pre-wrap;max-height:190px;overflow:auto}
#status{color:#8593a8;font-size:11px;margin-left:auto}
.err{color:#ff8080}
@media(max-width:1000px){.wrap{grid-template-columns:1fr}}
</style></head><body>
<header>
  <h1>容量瓶视觉 · 实时调参台</h1>
  <span class="sub" id="ds">载入中…</span>
  <span id="status"></span>
</header>
<div class="wrap">
 <div>
  <div class="card">
   <h2>逐帧画面 · 标注线</h2>
   <div class="stage" id="stage">
     <img id="img" alt="frame">
     <canvas id="demo"></canvas>
     <div id="band"></div>
     <div class="ln" id="lnCenter"></div>
     <div class="ln" id="lnLine"><span>刻线</span></div>
     <div class="ln" id="lnLiq"><span>液面</span></div>
     <div id="noimg">（该帧无 JPEG，显示由 L/a 曲线合成的示意画面）</div>
   </div>
   <div class="ctl">
     <button id="play">▶ 播放</button>
     <button id="prev">◀ 上一帧</button>
     <button id="next">下一帧 ▶</button>
     <input type="range" class="seek" id="seek" min="0" max="1" value="0">
     <span id="fno" style="font-family:Consolas,monospace;color:#ffd166">0 / 0</span>
     <select id="speed"><option value="1">1x</option><option value="2">2x</option><option value="4">4x</option></select>
   </div>
   <div class="kv">
     <div><small>状态</small><b><span class="badge" id="st">-</span></b></div>
     <div><small>刻线 y_line</small><b id="yl">-</b></div>
     <div><small>液面 y_m</small><b id="ym">-</b></div>
     <div><small>delta</small><b id="dl">-</b></div>
     <div><small>sig 刻线强度</small><b id="sg">-</b></div>
     <div><small>liq 液面强度</small><b id="lq">-</b></div>
     <div><small>aligned</small><b id="al">-</b></div>
     <div><small>locked</small><b id="lk">-</b></div>
   </div>
  </div>
  <div class="card">
   <h2>时间线（点击跳帧）· 蓝=刻线 y_line，橙=|delta|</h2>
   <canvas id="timeline"></canvas>
  </div>
  <div class="card">
   <h2>实时指标 · 改参数立刻变</h2>
   <div id="metrics"></div>
   <div style="margin-top:9px;display:flex;gap:8px;flex-wrap:wrap">
     <button class="pri" id="auto">自动找最佳参数</button>
     <button id="sensBtn">该调哪个？</button>
     <button id="reset">恢复 09 默认</button>
     <button id="export">导出可粘回 09 的配置</button>
   </div>
   <div id="sens"></div>
   <pre id="out" style="display:none"></pre>
  </div>
 </div>
 <div>
  <div class="card">
   <h2>参数 · 拖动即刻重算</h2>
   <div id="panel"></div>
  </div>
  <div class="card">
   <h2>颜色说明</h2>
   <div style="font-size:12px;color:#9fb0c8;line-height:1.9">
    <span style="color:#4ea1ff">━━</span> 蓝 = 算法认定的刻线<br>
    <span style="color:#ff9f43">━━</span> 橙 = 算法认定的液面<br>
    <span style="color:#ffd166">▬</span> 黄带 = 画面中心 ±TOL_PX 容差<br>
    <span style="color:#aab6c8">┄┄</span> 灰虚线 = 画面中心 CY<br>
    拖动任一滑块 → 后端用 09 原版算法把整段录像重跑一遍 → 线和时间线同步刷新。
   </div>
  </div>
 </div>
</div>
<script>
var S={n:0,idx:0,rec:[],playing:false,speed:1,vals:{},defs:{},defaults:{},cy:120,timer:null,busy:false,pending:false,curveCache:{}};
var $=function(id){return document.getElementById(id)};
function setStatus(t,bad){$('status').textContent=t;$('status').className=bad?'err':''}
function api(path,body){return fetch(path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{}).then(function(r){return r.json()})}
function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;')}

function buildPanel(defs,values,defaults){
 var groups={},order=[];
 defs.forEach(function(d){if(!groups[d.g]){groups[d.g]=[];order.push(d.g)}groups[d.g].push(d)});
 var html='';
 order.forEach(function(g){
  html+='<div class="pgroup"><h3>'+esc(g)+'</h3>';
  groups[g].forEach(function(d){
   var k=d.k,v=values[k],chg=(v!==defaults[k]);
   html+='<div class="prow'+(chg?' changed':'')+'" id="row_'+k+'"><div class="top"><label title="'+esc(d.hint)+'">'+esc(d.label)+'</label>';
   if(d.kind==='bool'){
     html+='<input type="checkbox" data-k="'+k+'" '+(v?'checked':'')+'></div>';
   }else if(d.kind==='enum'){
     html+='<select data-k="'+k+'">'+d.options.map(function(o){return '<option value="'+o+'" '+(o==v?'selected':'')+'>'+o+'</option>'}).join('')+'</select></div>';
   }else{
     html+='<span class="val" id="v_'+k+'">'+v+'</span></div>';
     html+='<input type="range" data-k="'+k+'" min="'+d.min+'" max="'+d.max+'" step="'+d.step+'" value="'+v+'">';
   }
   html+='<div class="hint">'+esc(d.hint)+'</div></div>';
  });
  html+='</div>';
 });
 $('panel').innerHTML=html;
 Array.prototype.forEach.call($('panel').querySelectorAll('[data-k]'),function(el){
  el.addEventListener(el.type==='checkbox'||el.tagName==='SELECT'?'change':'input',function(){
    var k=el.dataset.k,d=S.defs[k];
    var v=el.type==='checkbox'?el.checked:(el.tagName==='SELECT'?parseInt(el.value):parseFloat(el.value));
    S.vals[k]=v;
    if($('v_'+k))$('v_'+k).textContent=v;
    var row=$('row_'+k);if(row)row.classList.toggle('changed',v!==S.defaults[k]);
    queueRecompute();
  });
 });
}
function setValues(values){
 S.vals=values;
 Object.keys(values).forEach(function(k){
  var el=document.querySelector('[data-k="'+k+'"]');if(!el)return;
  if(el.type==='checkbox')el.checked=!!values[k];else el.value=values[k];
  if($('v_'+k))$('v_'+k).textContent=values[k];
  var row=$('row_'+k);if(row)row.classList.toggle('changed',values[k]!==S.defaults[k]);
 });
}
var deb=null;
function queueRecompute(){clearTimeout(deb);deb=setTimeout(recompute,110)}
function recompute(){
 if(S.busy){S.pending=true;return}
 S.busy=true;setStatus('重算中…');
 api('/api/recompute',{params:S.vals}).then(function(j){
   if(!j.ok)throw new Error(j.error);
   S.rec=j.records;S.vals=j.values;
   renderMetrics(j.metrics,j.score);render();
   setStatus('就绪 · 综合分 '+j.score);
 }).catch(function(e){setStatus('重算失败: '+e.message,true)}).then(function(){
   S.busy=false;if(S.pending){S.pending=false;recompute()}
 });
}
function renderMetrics(m,s){
 var items=[['aligned 率',(m.aligned_rate*100).toFixed(0)+'%'],['delta 覆盖',(m.delta_cov*100).toFixed(0)+'%'],
  ['液面覆盖',(m.liq_cov*100).toFixed(0)+'%'],['刻线跳动',m.line_jump.toFixed(1)+'px'],
  ['delta 跳动',m.delta_jump.toFixed(1)+'px'],['状态翻转',m.flips],
  ['综合分',s.toFixed(1)],['液面均强',m.liq_mean.toFixed(1)],['帧数',S.n]];
 $('metrics').innerHTML=items.map(function(x){return '<div><b>'+x[1]+'</b><small>'+x[0]+'</small></div>'}).join('');
}
var COLORS={'ADD':'#1f6feb','SLOW ADD':'#c78b16','DONE':'#1f9d55','OVER':'#d64545','SEEK':'#5b6b83','NO LINE':'#7a4a4a','NO LIQUID':'#5b6b83'};
function pct(y){return (y/240*100)}
function loadFrame(i){
 var im=$('img');im.src='/api/frame?i='+i+'&t='+Date.now();
 im.onerror=function(){im.style.display='none';$('demo').style.display='block';$('noimg').style.display='block';drawDemo(i)};
 im.onload=function(){im.style.display='block';$('demo').style.display='none';$('noimg').style.display='none'};
}
function drawDemo(i){
 var c=$('demo'),ctx=c.getContext('2d');c.width=320;c.height=240;
 if(S.curveCache[i]){paint(ctx,S.curveCache[i]);return}
 api('/api/curve?i='+i).then(function(j){S.curveCache[i]=j;paint(ctx,j)});
 function paint(ctx,j){
  ctx.fillStyle='#20242c';ctx.fillRect(0,0,320,240);
  var L=j.L,A=j.a,y0=j.y0||8;
  for(var r=0;r<240;r++){
   var k=Math.min(Math.floor(r/2),L.length-1);
   var g=Math.max(0,Math.min(255,Math.round(L[k]*1.35)));
   ctx.fillStyle='rgb('+g+','+g+','+g+')';ctx.fillRect(70,r,180,1);
  }
  ctx.strokeStyle='rgba(80,160,255,.5)';ctx.beginPath();
  for(var r=0;r<240;r++){
   var k=Math.min(Math.floor(r/2),A.length-1);
   var y=235-A[k]*3;if(r===0)ctx.moveTo(260,y);else ctx.lineTo(260,y);
  }
  ctx.stroke();
  ctx.fillStyle='#8895a8';ctx.font='11px sans-serif';ctx.fillText('L 曲线合成的示意画面（非真实拍摄）',76,18);
  ctx.fillText('右侧蓝线 = a 色度通道',182,232);
 }
}
function render(){
 var i=S.idx,r=S.rec[i]||[i,null,null,null,0,0,0,0,'-'];
 var yl=r[1],ym=r[2],d=r[3],st=r[8];
 $('fno').textContent=i+' / '+Math.max(0,S.n-1);
 $('seek').value=i;
 $('lnCenter').style.top=pct(S.cy)+'%';
 var tol=parseFloat(S.vals.TOL_PX||3);
 $('band').style.top=pct(S.cy-tol)+'%';$('band').style.height=pct(2*tol)+'%';
 $('lnLine').style.display=yl==null?'none':'block';
 if(yl!=null){$('lnLine').style.top=pct(yl)+'%';$('lnLine').querySelector('span').textContent='刻线 '+yl}
 $('lnLiq').style.display=ym==null?'none':'block';
 if(ym!=null){$('lnLiq').style.top=pct(ym)+'%';$('lnLiq').querySelector('span').textContent='液面 '+ym}
 var b=$('st');b.textContent=st;b.style.background=COLORS[st]||'#444';b.style.color='#fff';
 $('yl').textContent=yl==null?'-':yl;$('ym').textContent=ym==null?'-':ym;
 $('dl').textContent=d==null?'-':(d>0?'+':'')+d;
 $('sg').textContent=r[4];$('lq').textContent=r[5];
 $('al').textContent=r[6]?'YES':'NO';$('lk').textContent=r[7]?'YES':'NO';
 loadFrame(i);drawTimeline();
}
function drawTimeline(){
 var c=$('timeline'),w=c.clientWidth||600,h=110;c.width=w;c.height=h;
 var ctx=c.getContext('2d');ctx.clearRect(0,0,w,h);
 ctx.strokeStyle='#26324a';ctx.beginPath();ctx.moveTo(0,h/2);ctx.lineTo(w,h/2);ctx.stroke();
 if(!S.rec.length)return;
 function line(getter,color,lo,hi){
  ctx.strokeStyle=color;ctx.lineWidth=1.5;ctx.beginPath();var started=false;
  for(var i=0;i<S.rec.length;i++){
   var v=getter(S.rec[i]);if(v==null){started=false;continue}
   var x=i/Math.max(1,S.rec.length-1)*w;
   var y=h-6-(v-lo)/(hi-lo)*(h-12);y=Math.max(3,Math.min(h-3,y));
   if(!started){ctx.moveTo(x,y);started=true}else ctx.lineTo(x,y);
  }
  ctx.stroke();
 }
 line(function(r){return r[1]},'#4ea1ff',60,180);
 line(function(r){return r[3]==null?null:Math.abs(r[3])},'#ff9f43',0,80);
 var x=S.idx/Math.max(1,S.rec.length-1)*w;
 ctx.strokeStyle='#e8f0ff';ctx.lineWidth=1;ctx.beginPath();ctx.moveTo(x,0);ctx.lineTo(x,h);ctx.stroke();
 ctx.fillStyle='#7c8ba3';ctx.font='10px sans-serif';
 ctx.fillText('刻线 60~180px',6,12);ctx.fillStyle='#ff9f43';ctx.fillText('|delta| 0~80px',100,12);
}
function goto(i){S.idx=Math.max(0,Math.min(S.n-1,i));render()}
function tick(){
 if(!S.playing)return;
 goto(S.idx+1);
 S.timer=setTimeout(tick,200/S.speed);
}
$('play').onclick=function(){
 S.playing=!S.playing;$('play').textContent=S.playing?'❚❚ 暂停':'▶ 播放';
 if(S.playing)tick();else clearTimeout(S.timer);
};
$('prev').onclick=function(){goto(S.idx-1)};
$('next').onclick=function(){goto(S.idx+1)};
$('seek').oninput=function(){goto(parseInt(this.value))};
$('speed').onchange=function(){S.speed=parseFloat(this.value)};
$('timeline').onclick=function(e){var b=this.getBoundingClientRect();goto(Math.round((e.clientX-b.left)/b.width*(S.n-1)))};
document.addEventListener('keydown',function(e){
 if(e.target.tagName==='INPUT'||e.target.tagName==='SELECT')return;
 if(e.key==='ArrowLeft')goto(S.idx-1);else if(e.key==='ArrowRight')goto(S.idx+1);
 else if(e.key===' '){e.preventDefault();$('play').click()}
});
$('reset').onclick=function(){setValues(Object.assign({},S.defaults));recompute()};
$('export').onclick=function(){
 api('/api/export',{params:S.vals}).then(function(j){
  $('out').style.display='block';$('out').textContent=j.text;setStatus('配置已生成，复制粘回 09 即可');
 });
};
$('sensBtn').onclick=function(){
 var b=$('sensBtn');b.disabled=true;setStatus('正在逐个参数试算…（几秒）');
 api('/api/sensitivity',{params:S.vals}).then(function(j){
  var top=j.items.slice(0,4);
  $('sens').innerHTML='<div style="margin:6px 0;color:#cdd8e8">当前综合分 '+j.base+' · 影响最大的参数：</div>'+
   top.map(function(x){return '<div class="it"><b>'+esc(x.label)+'</b> （'+x.k+'）· 建议 '+x.cur+' → <b>'+x.suggest+'</b>，预计 +'+x.gain+' 分<br><span style="color:#6f7f96">'+esc(x.hint)+'</span></div>'}).join('')+
   (top[0]&&top[0].gain<=0?'<div style="color:#9fd6a0;margin-top:6px">当前附近没有能再提分的单参数改动 —— 参数基本不用动，重点看画面标注准不准。</div>':'');
  setStatus('敏感度算完');
 }).catch(function(e){setStatus('失败 '+e.message,true)}).then(function(){b.disabled=false});
};
$('auto').onclick=function(){
 var b=$('auto');b.disabled=true;setStatus('自动搜索中…（可能十几秒）');
 api('/api/optimize',{params:S.vals}).then(function(j){
  setValues(j.params);S.rec=j.records;renderMetrics(j.metrics,j.after);render();
  var fast=j.stride>1?'（每 '+j.stride+' 帧取 1 帧快速试算，最终按全量 '+j.n+' 帧验证）':'';
  $('sens').innerHTML='<div style="color:#9fd6a0;padding:6px">试了 '+j.trials+' 组'+fast+'，综合分 '+j.before+' → <b>'+j.after+'</b>。参数已写回滑块，点「导出可粘回 09 的配置」即可。<br>要彻底穷举用 <code>python tools/replay_sim.py --dataset ... --grid full</code>。</div>';
  setStatus('自动优化完成');
 }).catch(function(e){setStatus('失败 '+e.message,true)}).then(function(){b.disabled=false});
};
api('/api/init').then(function(j){
 if(!j.ok)throw new Error(j.error||'init failed');
 S.n=j.n;S.cy=j.cy;S.rec=j.records;S.vals=j.values;S.defaults=j.defaults;
 j.params.forEach(function(d){S.defs[d.k]=d});
 $('seek').max=Math.max(0,j.n-1);
 $('ds').textContent=j.n+' 帧 · '+j.has_frames+' 张图'+(j.labels?' · '+j.labels+' 个标注':'')+' · '+j.dataset;
 buildPanel(j.params,j.values,j.defaults);
 renderMetrics(j.metrics,j.score);render();setStatus('就绪 · 综合分 '+j.score);
}).catch(function(e){setStatus('载入失败: '+e.message,true)});
</script></body></html>
"""


# ---------------- 合成数据集（--demo / --selftest 用） ----------------
def make_demo(path, n=90):
    os.makedirs(path, exist_ok=True)
    prof = os.path.join(path, "profiles.jsonl")
    with open(prof, "w", encoding="utf-8") as f:
        for k in range(n):
            # 0~24 静止 / 25~49 相机上下移动 / 50~89 加水从远到越过刻线
            if k < 25:
                line_y, edge = 120, 138
            elif k < 50:
                line_y = 120 + int(14 * math.sin((k - 25) / 25.0 * math.pi))
                edge = line_y + 18
            else:
                line_y = 120
                edge = 138 - int((k - 50) * 0.65)   # 液面逐步上升，最后越过刻线
            L, A = [], []
            for y in range(8, 232, 2):
                nz = ((y * 7 + k) % 3) - 1
                g = 67.0 + nz
                if abs(y - line_y) <= 2:
                    g = 45.0 + nz
                L.append(g)
                a = 15.0 + nz
                if edge - 30 <= y < edge - 8:
                    a = 26 + nz
                elif edge - 8 <= y < edge:
                    a = 28 + nz
                elif y >= edge:
                    a = 10 + nz
                A.append(a)
            f.write(json.dumps({"y0": 8, "n": len(L), "l_to_gray": 2.4,
                                "row_step": 2, "L": L, "a": A,
                                "img": "frames/%05d.jpg" % k},
                               separators=(",", ":")) + "\n")
    return path


# ---------------- 自测 ----------------
def selftest():
    import ast
    ast.parse(open(os.path.abspath(__file__), encoding="utf-8").read())
    print("[selftest] syntax OK")

    tmp = tempfile.mkdtemp(prefix="tune_live_")
    ds = make_demo(tmp, n=36)
    ws = Workspace(ds)
    print("[selftest] dataset frames=%d, params=%d" % (len(ws.rows), len(PARAM_DEFS)))
    assert len(ws.rows) == 36
    assert "MIN_LIQ_GRAD" in ws.params and ws.ns["MIN_LIQ_GRAD"] == 4.0

    s, m, rec = ws.run()
    assert len(rec) == 36 and len(rec[0]) > 0
    assert "aligned_rate" in m and "flips" in m
    print("[selftest] baseline score=%.2f aligned=%.2f delta_cov=%.2f"
          % (s, m["aligned_rate"], m["delta_cov"]))

    c = ws.compact(rec)
    assert len(c) == 36 and len(c[0]) == 9
    assert any(r[8] == "ADD" for r in c), "should see ADD"
    assert any(r[3] is not None for r in c), "should see delta"

    # 参数确实能改变结果
    p2 = dict(ws.params)
    p2["MIN_LIQ_GRAD"] = 9.0
    s2, _, rec2 = ws.run(p2)
    assert len(rec2) == 36
    print("[selftest] param change score %.2f -> %.2f" % (s, s2))
    ws.run(dict(ws.defaults))

    sen = ws.sensitivity()
    assert len(sen["items"]) == len(CORE_KEYS)
    print("[selftest] sensitivity top: %s (gain %.2f)"
          % (sen["items"][0]["label"], sen["items"][0]["gain"]))

    opt = ws.optimize()
    assert opt["trials"] > 10 and opt["after"] >= opt["before"] - 1e-6
    print("[selftest] optimize %d trials, %.2f -> %.2f"
          % (opt["trials"], opt["before"], opt["after"]))

    txt = ws.export_text(dict(ws.defaults))
    assert "不用改任何参数" in txt
    ws.params["TOL_PX"] = 5
    txt2 = ws.export_text(ws.params)
    assert "TOL_PX = 5" in txt2
    print("[selftest] export OK")

    # HTTP 端到端
    port = 18765
    Handler.ws = Workspace(ds)
    srv = None
    for p in range(port, port + 10):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            port = p
            break
        except OSError:
            continue
    assert srv is not None
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = "http://127.0.0.1:%d" % port
    try:
        html = urllib.request.urlopen(base + "/", timeout=5).read().decode("utf-8")
        assert "实时调参台" in html and "api/recompute" in html
        init = json.loads(urllib.request.urlopen(base + "/api/init", timeout=10)
                          .read().decode("utf-8"))
        assert init["ok"] and init["n"] == 36 and len(init["records"]) == 36
        assert len(init["params"]) == len(PARAM_DEFS)
        cv = json.loads(urllib.request.urlopen(base + "/api/curve?i=3", timeout=5)
                        .read().decode("utf-8"))
        assert len(cv["L"]) == 112 and len(cv["a"]) == 112
        req = urllib.request.Request(
            base + "/api/recompute",
            data=json.dumps({"params": {"MIN_LIQ_GRAD": 6.0}}).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        rp = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8"))
        assert rp["ok"] and len(rp["records"]) == 36
        assert rp["values"]["MIN_LIQ_GRAD"] == 6.0
        req2 = urllib.request.Request(
            base + "/api/export", data=json.dumps({"params": init["defaults"]}).encode(),
            headers={"Content-Type": "application/json"})
        ex = json.loads(urllib.request.urlopen(req2, timeout=5).read().decode("utf-8"))
        assert ex["ok"] and "text" in ex
        print("[selftest] HTTP / /api/init /api/curve /api/recompute /api/export OK")
    finally:
        srv.shutdown()
        srv.server_close()
    print("SELFTEST OK")


def main():
    ap = argparse.ArgumentParser(description="容量瓶视觉 · 实时调参工作台")
    ap.add_argument("--dataset", default=None, help="录制数据集目录")
    ap.add_argument("--labels", default=None, help="可选 labels.csv（帧号,液面y,刻线y）")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--demo", action="store_true", help="生成合成数据集，先体验界面")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return

    if args.demo:
        ds = os.path.join(ROOT, "dataset", "demo_synthetic")
        make_demo(ds, n=90)
        print("[demo] 合成数据集：%s（90 帧，无真实 JPEG，浏览器会显示曲线示意图）" % ds)
        args.dataset = ds

    if not args.dataset:
        ap.error("需要 --dataset dataset/session01（或 --demo 先体验 / --selftest 自检）")

    try:
        ws = Workspace(args.dataset, args.labels)
    except Exception as e:
        print("[live] %s" % e)
        sys.exit(1)

    Handler.ws = ws
    srv = None
    port = args.port
    for p in range(args.port, args.port + 10):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            port = p
            break
        except OSError:
            continue
    if srv is None:
        print("[live] 端口 %d~%d 都被占用，用 --port 换一个" %
              (args.port, args.port + 9))
        sys.exit(1)

    url = "http://127.0.0.1:%d" % port
    print("[live] 数据集：%s" % ws.dataset)
    print("[live] %d 帧 / %d 张 JPEG / %d 个标注" %
          (len(ws.rows), sum(1 for p in ws.imgs if p), len(ws.labels)))
    print("[live] 打开：%s" % url)
    print("[live] Ctrl+C 结束")
    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[live] bye")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
