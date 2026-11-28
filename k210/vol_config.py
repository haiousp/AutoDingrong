"""
vol_config.py - 完整定容视觉模块的唯一配置源（板子根目录）

改动参数只改这一个文件，其余三个模块都通过 `import vol_config as C` 读取。
上传时四个文件必须放在板子根目录，不要放进子目录。
"""
# ---------------- 目标瓶实测形态（2026-11-08 实拍照片）----------------
# 刻度线：深棕色印刷环形实线，横贯瓶颈、基本水平、两端略粗，在浅灰白背景下
#         呈高对比暗带；不是淡灰色蚀刻磨砂线。
# 干扰源：瓶颈两侧明亮的竖直玻璃反光条、瓶身下部棕色印字、瓶口螺纹白环、
#         瓶颈/瓶身过渡的弧形高光。
# 光路结论：沿用已实板验证的「浅色背景 + 正面均匀漫射光 + 遮光罩」即可，
#           **不要**按 §0.13 改成黑背景 / 侧向掠射光 / 贴黑胶带 —— 那条建议
#           是针对弱蚀刻线的，对深色印刷线反而会压低对比、放大竖反光条。
# 参数取向（v3.1 已按实板实测回调）：
#   照片里「明显」主要是**色差**（棕 vs 灰白），转成 GRAYSCALE 后是亮度差，
#   再经 9 行 detrend 削弱，实测去趋势峰强度 sig 只有 9~18，并非预估的 20~60。
#   v3 把 MIN_STRENGTH 提到 8.0 正好卡在检测下限，导致 peaks 在 0/1 之间跳、
#   频繁闪 NO LINE。故回调到 4.0，并加「丢线保持 3 帧」迟滞消除闪烁。
#   实测画面 peaks 最多 1，几乎没有干扰峰，降阈值不会带回多峰打架。
#   无色水弯月面比印刷刻线更弱，液面阈值同步保持低位。
# ---------------- 镜头 / 成像 ----------------
VFLIP = True
HMIRROR = True
ROI_X = 96
ROI_W = 128
SKIP_NECK_WALLS = True
NECK_MARGIN = 24
Y0 = 8
Y1 = 232
TREND_WIN = 9
PEAK_GAP = 3
MIN_STRENGTH = 4.0            # 实板实测 sig 9~18；4 留足余量，8 会卡在检测下限导致闪 NO LINE
ADAPTIVE_FLOOR = True
PROFILE_EMA = 0.45
WEAK_LINE_HINT = 8.0          # 低于此值才提示 WEAK LINE
LOST_HOLD_FRAMES = 3          # 未锁定时短暂丢线保持上次刻线位置，消除 NO LINE 闪烁
LENS_CORR = False
LENS_STRENGTH = 1.8
LENS_ZOOM = 1.0

# ---------------- 对线（沿用已实板验证的 03_align_lcd.py） ----------------
TOL_PX = 3
DOUBLE_MIN_GAP = 3
DOUBLE_MAX_GAP = 30
DOUBLE_RATIO = 0.30
MERGE_GAP_PX = 4.0
REQUIRE_SINGLE_LINE = True
LOCAL_HALF = 8
LOCAL_CONSIST = 2.5
CURVATURE_COEF = 0.02
ARROW_INVERT = False
SMOOTH_ALPHA = 0.4
HIST_LEN = 5

# ---------------- 液体识别（本轮新增） ----------------
# delta = DELTA_SIGN * (y_m - y_line)，约定 delta > 0 = 液面还低于刻线 -> 需要 ADD
# VFLIP 会把画面上下翻转，所以符号可能跟着反。上板后做一次校准：
#   往瓶里加一点水，串口 delta 应该变小；若变大，把 DELTA_SIGN 改成 +1。
DELTA_SIGN = -1
SIGN_Y = -1 if VFLIP else 1     # 把「物理下凹」统一映射为 curve > 0

# ---- 寻线门控（v2 修复真实画面「多峰打架」）----
# 寻线阶段只用单极性峰（与 03_align_lcd.py 一致），绝不让液面/反光参与竞争；
# 刻线连续对齐后锁定，之后只在锁定值附近跟踪，不会被更强的液面抢走。
LINE_K = 8                      # 寻线保留的峰数：弱刻线常比液面/反光弱，必须留够候选
LOCK_FRAMES = 3                 # 连续 N 帧对齐后锁定刻线
LOCK_WIN = 6                    # 锁定后的跟踪窗口 ±px
LOCK_LOST_MAX = 5               # 连续 N 帧找不到锁定线才解锁、回到全局搜索
SEEK_NEAR_PX = 60               # 寻线只在中心 ±N px 内挑，避免锁到更强但更远的液面/反光

# ---- 液体识别：只在刻线锁定后、限定方向内取「一个」最强峰 ----
K_PEAKS = 8                     # 液面搜索的候选上限（只取最强的一个）
FLAT_MAX_PX = 2.2               # 三带位置差 <= 此值判为水平直线（刻线）
MEN_CURVE_PX = 1.2              # |curve| >= 此值判为弯月面（仅用于合拢）
MIN_LIQ_GAP = 6                 # 液面与刻线最小像素间距（|off|<此值视为合拢）
MAX_LIQ_GAP = 160               # 最大搜索间距
MIN_LIQ_NEG = -25               # 允许液面越过刻线到这个距离，用于判 OVER
MIN_LIQ_STRENGTH = 4.0          # 无色水弯月面比印刷刻线更弱，同步保持低门槛
LIQ_FLOOR_RATIO = 1.3           # 液面阈值 = max(MIN_LIQ_STRENGTH, 噪声×此倍数)
EMPTY_AS_ADD = True             # 空瓶 / 液面在视野外时，找不到弯月面也显示 ADD
LIQ_NEAREST = True              # 液面取「离刻线最近的合格峰」而非最强峰；
                                # 实拍瓶的印字/反光都在远处，最近优先可避开它们。
                                # 若现场发现瓶颈内有强反光贴着刻线，改 False 退回最强峰。
LIQ_STRONG_RATIO = 1.6          # 液面明显强于刻线时，可放宽形状判据
LIQ_SMOOTH_ALPHA = 0.35         # delta 一阶低通，抑制液面晃动
STABLE_FRAMES = 3               # DONE 需要连续 N 帧稳定
MERGE_HOLD_FRAMES = 20          # 液面与刻线合拢后，单峰状态最多保持 N 帧

# 状态阈值（单位 px，按 delta）
ADD_SLOW_PX = 12                # delta > 12 -> ADD；3 < delta <= 12 -> SLOW ADD
OVER_PX = -3                    # delta < -3 -> OVER（超调）

# ---------------- 串口 / 显示 ----------------
PRINT_EVERY = 15
PRINT_WARMUP = 3
SHOW_LIQ_MARK = True            # 在液面位置画一条黄色横线

# ---------------- 颜色（RGB565 整数，实测 draw_string 只吃整数） ----------------
def rgb565(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)

LCD_RED = rgb565(255, 0, 0)
LCD_GREEN = rgb565(0, 255, 0)
LCD_YELLOW = rgb565(255, 220, 0)
LCD_CYAN = rgb565(0, 220, 220)
LCD_WHITE = 0xFFFF
LCD_BLACK = 0x0000
C_RED = (255, 0, 0)            # 备用：部分固件 fill_rectangle 吃 tuple
C_GREEN = (0, 255, 0)

# 实际采样区：左右内缩，避开瓶颈两侧深色玻璃壁
AX = ROI_X + (NECK_MARGIN if SKIP_NECK_WALLS else 0)
AW = ROI_W - (2 * NECK_MARGIN if SKIP_NECK_WALLS else 0)
