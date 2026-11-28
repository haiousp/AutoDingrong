"""
config.py - 唯一配置源

本轮（容量瓶未到）只调 VISION 段和 BASICS 段；STATE 段留到联调时再改。
所有 .py 文件必须一起上传到 K210 根目录（/flash 或 /sd），否则 import 会失败。
每次改动请把数值记录到 README 的「调试记录」表里。
"""

# ---- 引脚（占位值！联调前必须现场验证，见 wiring.html「待现场确认清单」#1）----
# 00_check_board.py 只验证了 UART 常量与 fm.register(..., force=True) 可用，
# 并没有验证下面这两个物理 IO 号。验证方法：
#   1) 查亚博板原理图 / 丝印，确认 UART1 引出脚；检查 WiFi 模块的串口跳线帽
#   2) 短接选定 TX/RX 做自发自收：uart.write(b'ping') 后 uart.read() 应回 b'ping'
#   3) 用 wiring.html 的 N41 / N42 交叉接线，并确认 K210 GND 与 STM32 GND 已共地
PINS = {
    "tx": 10,          # TODO 占位，待实测
    "rx": 9,           # TODO 占位，待实测
    "baud": 115200,
}

# ---- 视觉参数（靶标阶段主要调这一段）----
VISION = {
    "roi": (96, 8, 128, 224),   # x0, y0, w, h；QVGA 320x240 时取中央瓶颈区
    "trend_win": 21,            # 去趋势滑动窗口（行）
    "top_k": 4,                 # 每条列带保留的候选峰数
    "peak_gap": 8,              # 峰间最小间隔（行）
    "match_px": 14,             # 三带峰位配对容差（行）
    "flat_max_a": 0.6,          # |a| <= 此值判为水平直线（刻度线）
    "u_shape_min_a": 1.2,       # |a| >= 此值判为弯月面
    "min_strength": 6.0,        # 有效峰最小 |去趋势亮度|（0~255 灰阶）
    "meniscus": "lower",        # lower=凹液面最低点；upper=读上缘
    # 实测结论：固定曝光 + auto_gain=OFF 时，5000~80000us 全在 mean 0~22，此路不通。
    # 唯一达标（mean=83）的组合是「自动曝光 + 自动增益」，靠固定光源 + 遮光罩保证帧间稳定，
    # 再用 01_camera_basics.py 的 brightness drift 验证是否真的稳。
    "exposure_mode": "auto",        # "auto" | "fixed"；fixed 仅作对照，当前不推荐
    "auto_gain": True,              # auto 模式下必须开；关掉后画面掉一半亮度
    "auto_whitebal": True,          # 灰度图影响不大，保持传感器默认
    "exposure_us": 20000,           # 仅 exposure_mode="fixed" 时生效
    "auto_exposure_warmup": True,   # 上电先自动曝光稳定再工作，避免一启动就锁黑
    # 光路改造后实测 mean=69 / stdev=37 / ratio=1.2 / max=255：对比度与均匀性都很好，
    # max 已饱和说明再加光会过曝丢细节。故把亮度下限从 80 放宽到 50，改用综合验收。
    "min_image_mean": 50.0,         # 全图均值低于此值判定偏暗
    "target_mean_range": (50.0, 180.0),
    "min_contrast_stdev": 20.0,     # 对比度下限；比绝对亮度更重要
    "max_uniformity_ratio": 3.0,    # 画面上/下亮度比上限，超过说明光源不匀
    "warmup_ms": 2000,              # auto 模式需要更长时间让 AE/AG 收敛
    "vflip": False,
    "hmirror": False,
}

# ---- 基础调试参数（本轮用）----
BASICS = {
    "fps_frames": 30,           # 测帧率采样帧数
    "stability_frames": 20,     # 静止场景重复采帧数
    "dump_decimate": 4,         # 行曲线打印抽样间隔（每 N 行打一个）
    "exposure_scan_us": [0, 5000, 10000, 20000, 40000, 80000],  # 0 = 自动曝光基线
    "dump_to_uart": False,      # True 时把行曲线以 CSV 从串口输出，PC 端存文件画图
    "loop_period_ms": 200,      # 靶标实时输出的打印周期
    "ruler_band": None,         # 例 (150, 220)：标尺所在的图像行范围；先打印峰位再填
    "ruler_step_mm": 5.0,       # 打印靶标上标尺线的已知间距
    "px_per_mm": 0.0,           # 靶标标定后填入，用于把 Δ_px 换算成 mm
}

# ---- 闭环阈值（容量瓶到货 / 联调阶段才用）----
STATE = {
    "delta1_mm": 5.0,
    "delta2_mm": 1.5,
    "tol_mm": 0.8,
    "stable_frames": 5,
    "settle_ms": 500,
    "mm_per_px": 0.25,
    "z_um_per_step": 0.625,     # T8 导程 2mm / 3200 微步
    "coarse_step_um": 2500,
    "coarse_steps": 48,
    "k_vis": 0.0,
    "k_pump": 0.0,
    "min_conf": 45.0,
    "line_score_min": 8.0,
    "seek_hits": 2,
}
