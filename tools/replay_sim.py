# -*- coding: utf-8 -*-
"""
replay_sim.py -- 用录制数据集离线重放 09 的算法并做参数优化

关键点：仿真用的是**板端 get_statistics() 直出的原始 L/a 行曲线**
（10_record_stream.py 通过 PROF 帧发来），不是从 JPEG 反算的近似值，
所以口径与板上 100% 一致，调出来的参数可以直接搬回 09。

原理：
  1) 读 profiles.jsonl，按 ROW_STEP 把隔行采样还原成 224 长曲线，
     pg = L * L_TO_GRAY、pa = a（与 09 的 row_profiles 完全相同）。
  2) exec 09_volumetric_color.py 的算法区（打桩 sensor/lcd），
     把 row_profiles 替换成「返回当前帧录制曲线」的函数。
  3) 逐帧顺序跑 analyze() + 复刻 09 主循环状态机（LOCK/HOLD/EMA 都保留），
     因此 LOCK_FREEZE 等跨帧行为和上板一致。
  4) 坐标下降式网格搜索关键参数，按稳定性指标评分，输出推荐配置。

用法：
    python tools/replay_sim.py --dataset dataset/session01
    python tools/replay_sim.py --dataset dataset/session01 --labels labels.csv
    python tools/replay_sim.py --dataset dataset/session01 --grid full
    python tools/replay_sim.py --selftest

产出（写到 dataset 目录）：
    report.html        参数排名 + L/a 曲线 + y_line/delta/状态时间线
    player.html        逐帧画面播放器（画面 + 刻线/液面标注 + 播放/拖动）
    recommended.txt    可直接粘回 09 顶部配置区的参数块
    replay.csv         最佳参数下逐帧结果，便于自己再分析

依赖：仅 Python 标准库（不需要 numpy / opencv / matplotlib）。
"""
import os
import sys
import csv
import json
import types
import math
import argparse
from statistics import median

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ALGO = os.path.join(ROOT, "k210", "09_volumetric_color.py")
MARKER = "# ==================== 主程序 ===================="

# 参与搜索的参数（名称 -> 候选值）。坐标下降默认逐个扫。
GRID = {
    "MIN_LIQ_GRAD": [2.5, 4.0, 6.0, 9.0],
    "MIN_STRENGTH": [2.5, 4.0, 6.0],
    "LIQ_Y_BELOW": [25, 40, 55],
    "GRAD_SPAN": [6, 8, 12],
    "MIN_LIQ_GAP": [2, 3, 5],
    "LOCK_WIN": [4, 6, 9],
    "L_TO_GRAY": [2.0, 2.4, 2.8],
}


def load_algo():
    """加载 09 的算法区（主程序之前），打桩板端模块，返回命名空间。"""
    src = open(ALGO, encoding="utf-8").read()
    i = src.index(MARKER)
    body = src[:i]
    for name in ("sensor", "lcd", "gc"):
        sys.modules[name] = types.ModuleType(name)
    ns = {"__name__": "algo_replay"}
    exec(compile(body, ALGO, "exec"), ns)
    return ns


def read_profiles(path):
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def expand(row, length=224):
    """隔行采样 -> 224 长曲线；与 09 的 row_profiles 完全等价。"""
    step = max(1, int(row.get("row_step", 1)))
    l2g = float(row.get("l_to_gray", 2.4))
    L = row["L"]
    A = row["a"]
    pg = []
    pa = []
    for i in range(length):
        k = min(i // step, len(L) - 1)
        pg.append(float(L[k]) * l2g)
        pa.append(float(A[k]))
    return pg, pa


def make_runner(ns, frames):
    """把 row_profiles 换成录制曲线；返回 (run_once, 取当前帧曲线)。"""
    cur = {"pg": None, "pa": None}
    Y0 = ns["Y0"]

    def fake_row_profiles(img, x, w, y0, y1):
        a = y0 - Y0
        b = y1 - Y0
        pg = cur["pg"]
        pa = cur["pa"]
        if pg is None:
            return [0.0] * (y1 - y0), [0.0] * (y1 - y0)
        a = max(0, a)
        b = min(len(pg), b)
        if b <= a:
            return [0.0] * max(0, y1 - y0), [0.0] * max(0, y1 - y0)
        return list(pg[a:b]), list(pa[a:b])

    ns["row_profiles"] = fake_row_profiles
    return cur


def replay(ns, cur, frames, labels=None):
    """逐帧顺序重放，复刻 09 主循环状态机。返回每帧结果列表。"""
    ns["reset_lock"]()
    CY = ns["CY"] if "CY" in ns else 120
    TOL = ns["TOL_PX"]
    SLOW = ns["ADD_SLOW_PX"]
    OVER = ns["OVER_PX"]
    ALPHA = ns["SMOOTH_ALPHA"]
    HIST = ns["HIST_LEN"]
    LSA = ns["LIQ_SMOOTH_ALPHA"]
    HOLD = ns["MERGE_HOLD_FRAMES"]
    EMPTY_AS_ADD = ns["EMPTY_AS_ADD"]

    hist = []
    smooth_err = 0.0
    smooth_delta = None
    ema_g = None
    ema_a = None
    merge_hold = 0
    prev_aligned = False
    out = []

    for idx, (pg, pa) in enumerate(frames):
        cur["pg"] = pg
        cur["pa"] = pa
        r, ema_g, ema_a = ns["analyze"](None, CY, ema_g, ema_a, prev_aligned)

        if r["y_line"] is None:
            smooth_err = 0.0
            smooth_delta = None
            hist = []
            valid = False
            prev_aligned = False
            ns["reset_lock"]()
        else:
            valid = True
            hist.append(r["err"])
            if len(hist) > HIST:
                hist.pop(0)
            m = median(hist)
            smooth_err = ALPHA * m + (1 - ALPHA) * smooth_err

        aligned = valid and abs(smooth_err) <= TOL
        prev_aligned = aligned

        if r["delta"] is None:
            if smooth_delta is not None and -SLOW <= smooth_delta <= SLOW:
                smooth_delta = 0.0
                merge_hold += 1
                if merge_hold > HOLD:
                    smooth_delta = None
                    merge_hold = 0
            else:
                smooth_delta = None
                merge_hold = 0
        else:
            merge_hold = 0
            if smooth_delta is None:
                smooth_delta = r["delta"]
            else:
                smooth_delta = LSA * r["delta"] + (1 - LSA) * smooth_delta

        if not valid:
            state = "NO LINE"
        elif not aligned:
            state = "SEEK"
        elif smooth_delta is None:
            state = "ADD" if EMPTY_AS_ADD else "NO LIQUID"
        elif smooth_delta > SLOW:
            state = "ADD"
        elif smooth_delta > TOL:
            state = "SLOW ADD"
        elif smooth_delta >= OVER:
            state = "DONE"
        else:
            state = "OVER"

        rec = {"i": idx, "y_line": r["y_line"], "y_m": r["y_m"],
               "delta": smooth_delta, "sig": r["signal"],
               "liq": r["liq_signal"], "rng": r["rng"],
               "aligned": aligned, "locked": r["locked"],
               "state": state}
        if labels and idx in labels:
            rec["true_line"] = labels[idx][0]
            rec["true_liq"] = labels[idx][1]
        out.append(rec)
    return out


def score(records, labels=None):
    """无标注：稳定性/覆盖率/平滑度综合分（越大越好）。
    有标注：以 y_line 与 y_m 的 MAE 为主。"""
    n = len(records)
    if n == 0:
        return -1e9, {}
    ys = [r["y_line"] for r in records if r["y_line"] is not None]
    ds = [r["delta"] for r in records if r["delta"] is not None]
    liq = [r["liq"] for r in records]

    aligned_rate = sum(1 for r in records if r["aligned"]) / float(n)
    delta_cov = len(ds) / float(n)
    liq_cov = sum(1 for v in liq if v > 0) / float(n)
    liq_mean = (sum(liq) / float(n)) if liq else 0.0

    line_jump = 0.0
    if len(ys) > 1:
        line_jump = median([abs(ys[i] - ys[i - 1])
                            for i in range(1, len(ys))])
    delta_jump = 0.0
    if len(ds) > 1:
        delta_jump = median([abs(ds[i] - ds[i - 1])
                             for i in range(1, len(ds))])
    flips = sum(1 for i in range(1, n)
                if records[i]["state"] != records[i - 1]["state"])

    metrics = {"aligned_rate": aligned_rate, "delta_cov": delta_cov,
               "liq_cov": liq_cov, "liq_mean": liq_mean,
               "line_jump": line_jump, "delta_jump": delta_jump,
               "flips": flips}

    if labels:
        le = [abs(r["y_line"] - r["true_line"]) for r in records
              if r["y_line"] is not None and "true_line" in r]
        me = [abs(r["y_m"] - r["true_liq"]) for r in records
              if r["y_m"] is not None and "true_liq" in r]
        mae_l = sum(le) / len(le) if le else 100.0
        mae_m = sum(me) / len(me) if me else 100.0
        metrics["mae_line"] = mae_l
        metrics["mae_liq"] = mae_m
        s = 100.0 - 2.0 * mae_l - 3.0 * mae_m + 10.0 * delta_cov
        return s, metrics

    s = (40.0 * aligned_rate + 35.0 * delta_cov + 10.0 * liq_cov
         + 5.0 * min(liq_mean / 15.0, 1.0)
         - 6.0 * min(line_jump, 20.0)
         - 3.0 * min(delta_jump, 20.0)
         - 0.5 * flips)
    return s, metrics


def read_labels(path):
    d = {}
    if not path:
        return d
    with open(path, "r", encoding="utf-8") as f:
        for row in csv.reader(f):
            if len(row) < 3:
                continue
            try:
                d[int(row[0])] = (float(row[1]), float(row[2]))
            except ValueError:
                continue
    return d


def optimize(ns, cur, frames, labels, grid_mode="coord"):
    base = {k: ns[k] for k in GRID}
    best = dict(base)
    best_rec = replay(ns, cur, frames, labels)
    best_s, best_m = score(best_rec, labels)
    ranking = [("baseline", dict(base), best_s, best_m)]

    if grid_mode == "full":
        import itertools
        keys = list(GRID)
        combos = itertools.product(*[GRID[k] for k in keys])
        for vals in combos:
            for k, v in zip(keys, vals):
                ns[k] = v
            rec = replay(ns, cur, frames, labels)
            s, m = score(rec, labels)
            if s > best_s:
                best_s, best_m, best_rec = s, m, rec
                best = {k: ns[k] for k in keys}
            ranking.append(("grid", {k: ns[k] for k in keys}, s, m))
    else:
        # 坐标下降：逐参数扫候选，保留最优，再进入下一个参数
        for k, vals in GRID.items():
            for v in vals:
                ns[k] = v
                rec = replay(ns, cur, frames, labels)
                s, m = score(rec, labels)
                cand = {kk: ns[kk] for kk in GRID}
                ranking.append((k, cand, s, m))
                if s > best_s:
                    best_s, best_m, best_rec = s, m, rec
                    best[k] = v
            ns[k] = best[k]
        for k in GRID:
            ns[k] = best[k]
        best_rec = replay(ns, cur, frames, labels)
        best_s, best_m = score(best_rec, labels)
    return best, best_s, best_m, best_rec, ranking


# ---------------- 报告（纯标准库 HTML + inline SVG） ----------------
def svg_line(series, w, h, color, ymin=None, ymax=None, label=""):
    vals = [v for v in series if v is not None]
    if not vals:
        vals = [0.0]
    lo = ymin if ymin is not None else min(vals)
    hi = ymax if ymax is not None else max(vals)
    if hi - lo < 1e-6:
        hi = lo + 1.0
    n = max(1, len(series) - 1)
    pts = []
    for i, v in enumerate(series):
        if v is None:
            continue
        x = 40 + (w - 50) * i / float(n)
        y = h - 20 - (h - 30) * (v - lo) / (hi - lo)
        pts.append("%.1f,%.1f" % (x, y))
    poly = ('<polyline points="%s" fill="none" stroke="%s" '
            'stroke-width="1.6"/>' % (" ".join(pts), color)) if pts else ""
    return ('<svg width="%d" height="%d" style="background:#fafafa;'
            'border:1px solid #ddd">'
            '<text x="6" y="14" font-size="11" fill="#333">%s</text>'
            '<text x="6" y="%d" font-size="10" fill="#888">%.1f</text>'
            '<text x="6" y="28" font-size="10" fill="#888">%.1f</text>'
            '%s</svg>' % (w, h, label, h - 6, lo, hi, poly))


def svg_row_curve(pg, pa, w=620, h=150):
    """首帧 L/a 曲线对照（横轴 = 行号 y）。"""
    def one(vals, color, name, lo, hi):
        pts = []
        n = max(1, len(vals) - 1)
        for i, v in enumerate(vals):
            x = 40 + (w - 50) * i / float(n)
            y = h - 20 - (h - 30) * (v - lo) / (hi - lo)
            pts.append("%.1f,%.1f" % (x, y))
        return ('<polyline points="%s" fill="none" stroke="%s" '
                'stroke-width="1.3"/>' % (" ".join(pts), color))
    return ('<svg width="%d" height="%d" style="background:#fafafa;'
            'border:1px solid #ddd">'
            '<text x="6" y="14" font-size="11" fill="#333">'
            '首帧行曲线：L*2.4(蓝) / a(橙)，横轴 y=8..231</text>'
            '%s%s</svg>'
            % (w, h, one(pg, "#1565c0", "L", min(pg), max(pg)),
               one(pa, "#e65100", "a", min(pa) - 1, max(pa) + 1)))


def write_report(out, dataset, frames, rec, best, best_s, best_m, ranking,
                 params_src):
    rows = []
    for name, cfg, s, m in ranking:
        rows.append("<tr><td>%s</td><td>%.2f</td>"
                    "<td>%.2f</td><td>%.2f</td><td>%.1f</td>"
                    "<td>%.2f</td><td>%d</td></tr>"
                    % (name, s, m.get("aligned_rate", 0),
                       m.get("delta_cov", 0), m.get("liq_mean", 0),
                       m.get("line_jump", 0), m.get("flips", 0)))
    cfg_html = "<br>".join("%s = %s" % (k, v) for k, v in best.items())
    states = [r["state"] for r in rec]
    colors = {"ADD": "#f9a825", "SLOW ADD": "#f57c00",
              "DONE": "#2e7d32", "OVER": "#c62828",
              "SEEK": "#607d8b", "NO LINE": "#9e9e9e",
              "NO LIQUID": "#8e24aa"}
    blocks = []
    for i, st in enumerate(states):
        x = 40 + 580 * i / float(max(1, len(states)))
        blocks.append('<rect x="%.1f" y="8" width="%.1f" height="12" '
                      'fill="%s"/>' % (x, max(1.0, 580.0 / len(states)),
                                       colors.get(st, "#ccc")))
    timeline = ('<svg width="640" height="40" style="border:1px solid #ddd">'
                '<text x="4" y="34" font-size="10" fill="#666">状态时间线'
                '</text>%s</svg>' % "".join(blocks))

    pg, pa = frames[0] if frames else ([0], [0])
    html = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>定容视觉离线仿真报告</title>
<style>
body{font-family:system-ui,"Microsoft YaHei",sans-serif;margin:24px;
     color:#222;max-width:1000px;line-height:1.6}
h1{font-size:22px}h2{font-size:17px;margin-top:28px}
table{border-collapse:collapse;width:100%%;font-size:13px}
th,td{border:1px solid #ddd;padding:5px 8px;text-align:left}
th{background:#f0f3f7}code{background:#f4f4f4;padding:2px 5px}
.box{background:#f7f9fc;border:1px solid #dde3ec;padding:12px 16px;
     border-radius:6px}
.small{color:#666;font-size:12px}
</style></head><body>
<h1>定容视觉 · 离线重放与参数优化报告</h1>
<p class="small">数据集：%s ｜ 帧数：%d ｜ 算法源：k210/09_volumetric_color.py
（仿真用板端原始 L/a 曲线，口径一致）｜ 最佳综合分 %.2f</p>
<div class="box"><b>推荐配置</b>（可直接粘回 09 顶部配置区）<br><code>%s</code></div>
<p><a href="player.html">打开逐帧画面播放器</a>
（真实画面 + 算法标注的刻线/液面 + 播放/暂停/拖动）</p>
<h2>1. 最佳参数下的指标</h2>
<table><tr><th>指标</th><th>值</th></tr>%s</table>
<h2>2. 首帧行曲线</h2>%s
<h2>3. 刻线位置 / delta / 状态时间线</h2>
%s%s%s
<h2>4. 参数搜索过程（前 %d 条）</h2>
<table><tr><th>轮次</th><th>分数</th><th>aligned率</th><th>delta覆盖</th>
<th>liq均值</th><th>刻线跳动</th><th>状态翻转</th></tr>%s</table>
<h2>说明与边界</h2>
<ul class="small">
<li>profiles.jsonl 是板端 get_statistics() 直出的原始 L/a 值，未经过 JPEG
有损压缩，因此仿真与板上算法同源。</li>
<li>三带合拢判定（tri_band）在仿真里用中央带的曲线近似，窄带差异会带来
少量误差；贴线 ±2px 的行为以实板为准。</li>
<li>录的是手扶相机的真实移动，刻线位置会变；LOCK_FREEZE 生效后仿真里
刻线会锁定在首次对齐的位置，这与上板一致。</li>
<li>推荐参数仍需上板做一次加水验证：ad=|delta| 应单调变小到 0。</li>
</ul>
</body></html>""" % (
        dataset, len(frames), best_s, cfg_html,
        "".join("<tr><td>%s</td><td>%.3f</td></tr>" % (k, v)
                for k, v in best_m.items()),
        svg_row_curve(pg, pa),
        svg_line([r["y_line"] for r in rec], 640, 130, "#1565c0",
                 label="y_line（刻线位置，应平稳）"),
        svg_line([r["delta"] for r in rec], 640, 130, "#e65100",
                 label="smooth_delta（加水应单调趋近 0）"),
        timeline,
        min(len(ranking), 60), "".join(rows[:60]))
    path = os.path.join(out, "report.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)

    txt = ["# 由 tools/replay_sim.py 生成，可直接替换 09 顶部配置区", ""]
    for k, v in best.items():
        txt.append("%s = %s" % (k, v))
    txt.append("")
    txt.append("# 综合分 %.2f，指标：%s" % (best_s, best_m))
    with open(os.path.join(out, "recommended.txt"), "w",
              encoding="utf-8") as f:
        f.write("\n".join(txt))

    with open(os.path.join(out, "replay.csv"), "w",
              encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["frame", "y_line", "y_m", "delta", "sig", "liq",
                    "rng", "aligned", "locked", "state"])
        for r in rec:
            w.writerow([r["i"], r["y_line"], r["y_m"], r["delta"],
                        round(r["sig"], 2), round(r["liq"], 2),
                        round(r["rng"], 2), r["aligned"], r["locked"],
                        r["state"]])
    write_player(out, rec)
    return path


def write_player(out, rec):
    """生成逐帧画面播放器：真实 JPEG + 算法标注 + delta 曲线跳帧。
    纯 HTML/JS，图片用相对路径引用 frames/，不需要额外依赖或本地服务器。"""
    data = []
    for r in rec:
        data.append({"i": r["i"],
                     "yl": r["y_line"], "ym": r["y_m"],
                     "d": (round(r["delta"], 3)
                           if r["delta"] is not None else None),
                     "st": r["state"], "al": bool(r["aligned"]),
                     "lq": round(r["liq"], 2)})
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    html = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>定容视觉 · 逐帧画面回放</title>
<style>
body{font-family:system-ui,"Microsoft YaHei",sans-serif;margin:20px;
     color:#222;max-width:720px;line-height:1.5}
h1{font-size:18px}
canvas{display:block}
#cv{background:#222;border:1px solid #ccc}
.row{margin:10px 0;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
button,select{font-size:13px;padding:4px 10px;cursor:pointer}
input[type=range]{flex:1;min-width:200px}
.badge{display:inline-block;padding:2px 10px;border-radius:4px;
       color:#fff;font-size:13px}
.info{font-family:monospace;font-size:13px;color:#444}
.small{color:#666;font-size:12px}
#cv2{border:1px solid #ddd;background:#fafafa;cursor:crosshair;margin-top:6px}
a{color:#185FA5}
</style></head><body>
<h1>定容视觉 · 逐帧画面回放</h1>
<p class="small">蓝线 = 算法刻线 y_line ｜ 橙线 = 液面 y_m ｜
黄色带 = 中心 ±3px 容差 ｜ 灰虚线 = 画面中心 y=120。
图片来自 frames/，算法结果来自 replay.csv。<a href="report.html">返回报告</a></p>
<canvas id="cv" width="640" height="480"></canvas>
<div class="row">
<button id="btnPlay">播放</button>
<button id="btnPrev">上一帧</button>
<button id="btnNext">下一帧</button>
<select id="selSpeed"><option value="1">1x</option>
<option value="2">2x</option><option value="4">4x</option></select>
<span class="badge" id="badge">--</span>
<span class="info" id="info">--</span>
</div>
<div class="row"><input type="range" id="slider" min="0" max="1" value="0"></div>
<canvas id="cv2" width="640" height="110"></canvas>
<p class="small">点击 delta 曲线可跳帧；键盘 ← → 逐帧、空格播放/暂停。
若某帧显示「无图像」，说明录制时该帧 JPEG 丢失，曲线仍可重放。</p>
<script>
const D = __DATA__;
const W=640,H=480,S=2;
const $=id=>document.getElementById(id);
const ctx=$('cv').getContext('2d'), c2=$('cv2').getContext('2d');
const COL={ADD:'#f9a825','SLOW ADD':'#f57c00',DONE:'#2e7d32',
 OVER:'#c62828',SEEK:'#607d8b','NO LINE':'#9e9e9e','NO LIQUID':'#8e24aa'};
let idx=0,playing=false,timer=null;
const img=new Image();
function path(i){return 'frames/'+String(i).padStart(5,'0')+'.jpg';}
function overlay(){
 const r=D[idx]; if(!r)return;
 ctx.fillStyle='rgba(249,168,37,0.18)';ctx.fillRect(0,(120-3)*S,W,6*S);
 ctx.strokeStyle='rgba(255,255,255,0.55)';ctx.setLineDash([6,5]);
 ctx.lineWidth=1;ctx.beginPath();ctx.moveTo(0,120*S);ctx.lineTo(W,120*S);
 ctx.stroke();ctx.setLineDash([]);
 if(r.yl!==null){const y=r.yl*S;
  ctx.strokeStyle='#42a5f5';ctx.lineWidth=2;ctx.beginPath();
  ctx.moveTo(0,y);ctx.lineTo(W,y);ctx.stroke();
  ctx.fillStyle='#42a5f5';ctx.font='12px sans-serif';
  ctx.fillText('刻线 '+r.yl.toFixed(1),6,Math.max(14,y-5));}
 if(r.ym!==null){const y=r.ym*S;
  ctx.strokeStyle='#ff9800';ctx.lineWidth=2;ctx.beginPath();
  ctx.moveTo(0,y);ctx.lineTo(W,y);ctx.stroke();
  ctx.fillStyle='#ff9800';ctx.font='12px sans-serif';
  ctx.fillText('液面 '+r.ym.toFixed(1),W-110,Math.max(14,y-5));}
}
function draw(){ctx.clearRect(0,0,W,H);
 try{ctx.drawImage(img,0,0,W,H);}catch(e){} overlay();}
img.onload=draw;
img.onerror=function(){ctx.fillStyle='#222';ctx.fillRect(0,0,W,H);
 ctx.fillStyle='#aaa';ctx.font='14px sans-serif';
 ctx.fillText('该帧无图像：'+path(idx),20,40);overlay();};
function info(){const r=D[idx];if(!r)return;
 const b=$('badge');b.textContent=r.st;
 b.style.background=COL[r.st]||'#777';
 $('info').textContent='帧 '+r.i+'/'+(D.length-1)+
  '  delta='+(r.d===null?'--':r.d.toFixed(1))+
  '  liq='+r.lq.toFixed(1)+'  '+(r.al?'aligned':'seek');
 $('slider').value=idx;}
function curve(){c2.clearRect(0,0,640,110);
 const ds=D.map(r=>r.d===null?null:r.d);
 const vals=ds.filter(v=>v!==null);
 let lo=Math.min.apply(null,vals.concat([0]));
 let hi=Math.max.apply(null,vals.concat([1]));
 if(hi-lo<1)hi=lo+1;
 const zy=100-100*(0-lo)/(hi-lo);
 c2.strokeStyle='#ddd';c2.lineWidth=1;c2.beginPath();
 c2.moveTo(0,zy);c2.lineTo(640,zy);c2.stroke();
 c2.strokeStyle='#e65100';c2.lineWidth=1.5;c2.beginPath();
 let started=false;
 ds.forEach(function(v,i){if(v===null){started=false;return;}
  const x=640*i/Math.max(1,D.length-1);
  const y=100-100*(v-lo)/(hi-lo);
  if(!started){c2.moveTo(x,y);started=true;}else c2.lineTo(x,y);});
 c2.stroke();
 const x=640*idx/Math.max(1,D.length-1);
 c2.strokeStyle='#1565c0';c2.lineWidth=1;c2.beginPath();
 c2.moveTo(x,0);c2.lineTo(x,110);c2.stroke();}
function show(i){idx=Math.max(0,Math.min(D.length-1,i));
 const p=path(idx);
 if(!img.src.endsWith(p))img.src=p;else draw();
 info();curve();}
function stop(){playing=false;clearTimeout(timer);
 $('btnPlay').textContent='播放';}
function tick(){if(!playing)return;
 show(idx+1);
 if(idx>=D.length-1){stop();return;}
 timer=setTimeout(tick,200/parseFloat($('selSpeed').value));}
function play(){if(playing){stop();return;}
 if(idx>=D.length-1)idx=0;
 playing=true;$('btnPlay').textContent='暂停';tick();}
$('btnPlay').onclick=play;
$('btnPrev').onclick=function(){stop();show(idx-1);};
$('btnNext').onclick=function(){stop();show(idx+1);};
$('slider').max=D.length-1;
$('slider').oninput=function(e){stop();show(parseInt(e.target.value));};
$('cv2').onclick=function(e){
 const rect=$('cv2').getBoundingClientRect();
 stop();show(Math.round((e.clientX-rect.left)/640*(D.length-1)));};
document.onkeydown=function(e){
 if(e.key===' '){e.preventDefault();play();}
 else if(e.key==='ArrowLeft'){stop();show(idx-1);}
 else if(e.key==='ArrowRight'){stop();show(idx+1);}};
show(0);
</script></body></html>"""
    html = html.replace("__DATA__", payload)
    path = os.path.join(out, "player.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    return path


def selftest():
    import tempfile
    import shutil
    tmp = tempfile.mkdtemp(prefix="replay_selftest_")
    try:
        # 合成 20 帧：刻线@118、液面 132 -> 122 逐渐上移
        prof = os.path.join(tmp, "profiles.jsonl")
        with open(prof, "w", encoding="utf-8") as f:
            for k in range(20):
                edge = 132 - k // 2
                L = []
                A = []
                for y in range(8, 232, 2):
                    v = 67.0
                    if 116 <= y <= 120:
                        v = 45.0
                    L.append(v)
                    A.append(28.0 if y < edge else 10.0)
                f.write(json.dumps({"y0": 8, "n": len(L),
                                    "l_to_gray": 2.4, "row_step": 2,
                                    "L": L, "a": A}) + "\n")
        ns = load_algo()
        rows = read_profiles(prof)
        frames = [expand(r) for r in rows]
        cur = make_runner(ns, frames)
        rec = replay(ns, cur, frames)
        assert len(rec) == 20
        assert any(r["delta"] is not None for r in rec)
        best, s, m, best_rec, ranking = optimize(ns, cur, frames, None,
                                                 grid_mode="coord")
        assert isinstance(best, dict) and len(ranking) > 10
        p = write_report(tmp, "selftest", frames, best_rec, best, s, m,
                         ranking, None)
        assert os.path.exists(p) and os.path.getsize(p) > 1000
        assert os.path.exists(os.path.join(tmp, "recommended.txt"))
        assert os.path.exists(os.path.join(tmp, "replay.csv"))
        pp = os.path.join(tmp, "player.html")
        assert os.path.exists(pp) and os.path.getsize(pp) > 3000
        phtml = open(pp, encoding="utf-8").read()
        assert "__DATA__" not in phtml and '"st":"ADD"' in phtml
        assert 'href="report.html"' in phtml
        states = [r["state"] for r in best_rec]
        print("SELFTEST OK: 20 frames replayed, %d params tried, "
              "best score %.2f, states=%s"
              % (len(ranking), s, "/".join(sorted(set(states)))))
        return True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="离线重放 + 参数优化")
    ap.add_argument("--dataset", help="record_dataset.py 产出的目录")
    ap.add_argument("--labels", help="可选 labels.csv: frame,liquid_y,line_y")
    ap.add_argument("--grid", choices=["coord", "full", "none"],
                    default="coord", help="coord=坐标下降(默认,快) full=全网格 none=只重放")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return
    if not args.dataset:
        ap.error("需要 --dataset，或用 --selftest 自检")

    out = os.path.abspath(args.dataset)
    prof_path = os.path.join(out, "profiles.jsonl")
    if not os.path.exists(prof_path):
        print("找不到 %s，先跑 record_dataset.py 录制" % prof_path)
        sys.exit(1)

    rows = read_profiles(prof_path)
    if not rows:
        print("profiles.jsonl 是空的")
        sys.exit(1)
    frames = [expand(r) for r in rows]
    labels = read_labels(args.labels)
    print("[sim] 载入 %d 帧板端原始曲线%s"
          % (len(frames), "，含 %d 条标注" % len(labels) if labels else ""))

    ns = load_algo()
    cur = make_runner(ns, frames)
    print("[sim] 09 算法区已加载：DELTA_SIGN=%d LOCK_FREEZE=%s ROW_STEP=%d"
          % (ns["DELTA_SIGN"], ns["LOCK_FREEZE"], ns["ROW_STEP"]))

    if args.grid == "none":
        rec = replay(ns, cur, frames, labels)
        s, m = score(rec, labels)
        best = {k: ns[k] for k in GRID}
        ranking = []
    else:
        best, s, m, rec, ranking = optimize(ns, cur, frames, labels, args.grid)
    print("[sim] 最佳综合分 %.2f" % s)
    for k, v in best.items():
        if ns.get(k) != v or k in best:
            print("    %-16s -> %s" % (k, v))
    print("[sim] 指标：%s" % m)

    path = write_report(out, out, frames, rec, best, s, m, ranking, None)
    print("[sim] 报告：%s" % path)
    print("[sim] 逐帧画面播放器：%s" % os.path.join(out, "player.html"))
    print("[sim] 推荐配置：%s" % os.path.join(out, "recommended.txt"))
    print("[sim] 逐帧结果：%s" % os.path.join(out, "replay.csv"))


if __name__ == "__main__":
    main()
