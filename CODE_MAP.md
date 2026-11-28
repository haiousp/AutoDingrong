# 代码目录 · 每段代码的结构与功能

> 本文件是**代码导航**，不是方案说明。方案、BOM、接线、烧录、调试记录都在 `README.md`。
> 最后更新：2026-11-28
>
> 一句话：STM32F103C8T6 负责执行（步进 / 蠕动泵 / 安全），K210 负责看（刻线 + 液面），
> PC 负责录制与离线调参。当前视觉主推脚本是 **`k210/09_volumetric_color.py`**；
> 录制 → 仿真链路是 **`10_record_stream.py` → `record_dataset.py` → `tune_live.py`**。

---

## 0. 先看这张链路图（其他都是历史）

| 阶段 | 在哪跑 | 用哪个文件 | 干什么 |
|---|---|---|---|
| ① 录制 | CanMV IDE（点运行） | `k210/10_record_stream.py` | 手扶相机采集，板子发 JPEG + 原始 L/a 曲线 |
| ② 收数据 | Windows PowerShell | `tools/record_dataset.py` | 存成 `dataset/session01/` |
| ③ 实时调参 | PowerShell → 浏览器 | `tools/tune_live.py` | 播放画面、拖参数、标注线实时动、导出配置 |
| ③' 批处理报告 | PowerShell | `tools/replay_sim.py` | 参数排名 + 静态报告 + 播放器 |
| ④ 上板 | CanMV IDE | `k210/09_volumetric_color.py` | 粘回推荐参数，实战定容 |
| ⑤ 执行侧 | Keil / CubeIDE | `stm32/` | 烧录自检与后续控制代码 |

**从 00 到 10 不是十个都要用** —— 编号是迭代痕迹。真正活跃的只有 `03`（对线，已实板验证）、`09`（彩色定容，主推）、`10`（录制），其余是早期探索或已被单文件取代。

---

## 1. 目录树

```
AutoDingrong/
├── README.md                  总方案 + 全部调试记录（最权威）
├── CODE_MAP.md                本文件：代码导航
├── assembly.html              组装示意（离线可打印）
├── wiring.html                引脚级接线图（含线号 N01–N52）
├── bom.html                   采购详表（含勾选框）
│
├── k210/                      —— 开发板侧（CanMV_Yahboom / MicroPython v2.1.1）
│   ├── 00_check_board.py      板级自检：固件能力 / 摄像头 / 曝光
│   ├── 01_camera_basics.py    成像地基自检（模块化，需上传依赖）
│   ├── 01_standalone.py       同上，单文件零依赖版 ★推荐先跑这个
│   ├── 02_target_test.py      打印靶标测试（容量瓶到货前用）
│   ├── 03_align_lcd.py        LCD 对线助手 v5.1b（实板验证）★
│   ├── 04_volumetric.py       完整定容（模块化四文件版，历史）
│   ├── vol_config.py          ┐
│   ├── vol_core.py            ├ 04 的三个依赖模块（历史）
│   ├── vol_lcd.py             ┘
│   ├── 05_volumetric_lcd.py   完整定容 v3.1 灰度单文件（历史主线）
│   ├── 06_stream_lcd.py       05 + PC 图传/调参（配 vol_monitor）
│   ├── 07_uart_check.py       外接 UART1 自检（默认零接线，用不到）
│   ├── 08_color_probe.py      彩色通道探测（得出"液面只在 a 通道"）
│   ├── 09_volumetric_color.py 彩色完整版 v4.0 ★当前主推
│   ├── 10_record_stream.py    录制数据集：JPEG + 原始曲线 ★
│   ├── config.py              ┐
│   ├── vision_core.py         │ 最早期的模块化骨架，现在基本不用
│   ├── protocol.py            │（K210↔STM32 帧协议定义）
│   └── main.py                ┘
│
├── tools/                     —— PC 侧（Python 3 + 标准库，部分需 pyserial/pillow）
│   ├── vol_monitor.py         06 的实时监控窗口（画面+日志+曲线+调参）
│   ├── record_dataset.py      10 的接收端：存数据集 ★
│   ├── replay_sim.py          离线重放 + 参数网格搜索 + 静态报告
│   ├── tune_live.py           实时调参工作台（浏览器滑块）★
│   ├── offline_selftest.py    vision_core 算法单测（不接板）
│   ├── test_volumetric.py     04/05 状态机打桩测试
│   ├── test_stream.py         06 图传帧打桩测试
│   ├── print_target.svg       A4 靶标（容量瓶到货前用）
│   └── print_meniscus_card.html  液面读数卡打印稿
│
├── stm32/                     —— STM32F103C8T6 侧
│   ├── README.md              工具链 / 引脚定稿 / 烧录五坑 / 安全设计
│   └── 00_flash_test.c        纯寄存器烧录自检（唯一完整可编译代码）
│
└── dataset/                   —— 录制产出（不进版本管理）
    ├── session01/             真实录制：frames/ + profiles.jsonl + video.mjpeg
    └── demo_synthetic/        --demo 生成的合成数据（无真实 JPEG）
```

---

## 2. K210 端脚本逐个说明

### 2.1 `00_check_board.py` — 板级自检 v2（288 行）

- **定位**：第一次上板跑它，摸清这块板到底支持什么 API。
- **结构**：`section()` / `show()` / `names()` / `safe()` 四个打印辅助 → 逐段探测 sensor、image、LCD、UART、定时函数。
- **功能**：输出固件信息、摄像头型号、曝光/增益扫描表、帧率。修正了 CanMV 上 `time.clock().fps()` 恒返回 0 的假象（改用 `ticks_ms()` 实测）。
- **状态**：历史（已完成使命，结论写进 README §0.6–0.8）。

### 2.2 `01_camera_basics.py` / `01_standalone.py` — 成像地基自检

- **`01_camera_basics.py`**（159 行）：模块化版，依赖 `config.py` + `vision_core.py` 已上传到板子根目录。回答四个问题：灰度图稳不稳、行均值走哪个后端、对焦好不好、固定曝光下漂移多大。
- **`01_standalone.py`**（208 行）：把依赖全部内联的**单文件零依赖版**。因为 CanMV IDE 点"运行"只发当前脚本、不会自动上传 import 的本地 `.py`，模块化版会报 `no module named vision_core`。
- **判据**：`mean≥50`、`stdev≥20`、ROI 均匀性≤3、亮度漂移<2、行曲线 RMS 帧间差<3、帧率≥8。
- **状态**：历史（已验收通过，README §0.9–0.11）。现在只想复查成像就跑 standalone 版。

### 2.3 `02_target_test.py` — 打印靶标测试（128 行）

- **定位**：容量瓶没到时的替代品。打印 `tools/print_target.svg`（A4 100%）贴瓶位，靶上有模拟刻线和凹液面。
- **结构**：`list_peaks()` 打印指定行范围的所有峰 → 主循环实时输出 `y_line / y_m / delta_px / delta_mm / conf / 形状二次项 a / fps`。
- **功能**：验证"水平线判为 line、U 形线判为 meniscus_lower"、上下平移时 delta 线性且符号正确、极性反转仍能检出、标尺线组能算 px_per_mm。
- **状态**：历史（已完成）。

### 2.4 `03_align_lcd.py` — LCD 对线助手 v5.1b（700 行）★

- **定位**：**实板验证过**的工具 —— LCD 实时显示灰度瓶颈，中央一条参考线，上下移动相机让刻线落在线上。
- **结构**：
  - 顶部配置：`VFLIP/HMIRROR`（实板都 True）、`ARROW_INVERT`、`TOL_PX`、`LENS_CORR`（默认关）
  - `signed_peaks()`：小去趋势窗口 + 峰间距 + 亚像素插值，找同极性峰
  - `subpixel()`：三点抛物线亚像素
  - `confirm_double()`：左右带交叉验证，识别环形刻线双影
  - `tri_band()`：三带一致性容差随离中心距离自适应放宽（对抗桶形畸变）
  - 显示层：三路径 LCD 探测（RGB565→灰度 / 灰度直采 / 低饱和度兜底），彩色用 RGB565 **整数**（传 tuple 会报错）
  - 主循环：未对齐红线和上下箭头，对齐绿线 + YES
- **关键结论**：`VFLIP=True` 上下翻转画面（箭头方向可能要 `ARROW_INVERT=True`）；`HMIRROR` 只翻 x 不影响上下判定。
- **状态**：**活跃** —— 丝杆装好前手动对线就用它。README §0.12–0.16 有完整调试记录。

### 2.5 `04_volumetric.py` + `vol_config.py` / `vol_core.py` / `vol_lcd.py` — 模块化完整版（历史）

- **定位**：在 03 基础上加液体识别，产生 ADD / SLOW ADD / DONE / OVER / NO LIQUID 状态。
- **分工**：
  - `vol_config.py`：四个模块的唯一配置源（`DELTA_SIGN`、阈值、颜色常量）
  - `vol_core.py`：纯算法层，不 import sensor/lcd，方便 PC 打桩。`both_peaks()` 同时找暗带和亮带峰，`tri_band()` 靠二次项区分水平刻线与下凹弯月面
  - `vol_lcd.py`：显示层，三路径探测 + RGB565 整数颜色
  - `04_volumetric.py`：主循环串起来
- **为什么不用了**：IDE 点运行不会自动上传 import 的模块，四个文件必须手工传到板子根目录，改一次参数容易踩缓存坑 → 被单文件版 05 取代。
- **状态**：历史，但 `tools/test_volumetric.py` 仍拿它做双版本一致性测试。

### 2.6 `05_volumetric_lcd.py` — 灰度完整定容 v3.1（1000 行，历史主线）

- **定位**：04 的单文件化 —— 零本地依赖，IDE 打开点运行就行。
- **核心改动**：
  - 分阶段门控：先寻线并 `LOCK`，锁定后只在小窗口跟踪；只有 `aligned=True` 才启用液面识别（解决"好几个峰互相冲突"）
  - 按 2026-11-08 实拍定参：棕色印刷刻线 `sig` 只有 9~18 → `MIN_STRENGTH 8→4`、`WEAK_LINE_HINT 12→8`、`MIN_LIQ_STRENGTH 5→4`
  - `LOST_HOLD_FRAMES=3`：短暂丢线保持上次位置，消除 NO LINE 闪烁
  - `LIQ_NEAREST=True`：液面取离刻线最近的合格峰，避开远处印字/反光
- **状态**：**已被 09 取代**。失败的教训：灰度里无色液面梯度只有 1.0，算法抓的是瓶底固定反光 → 满屏 OVER。这个病根由 08 探测、09 修复。

### 2.7 `06_stream_lcd.py` — 05 + PC 图传（1243 行）

- **定位**：05 的超集，增加 JPEG / 行曲线 / 状态实时发电脑 + 接收 PC 回写参数。
- **协议**：`AA 55 | TYPE | LEN(2,LE) | PAYLOAD | CRC8`，TYPE 1=LOG 2=IMG 3=PROF 4=CFG；PC→板 `SET MIN_STRENGTH=4.5;TOL_PX=4\n` / `GET\n` / `DEF\n`。
- **默认配置**：`STREAM_PORT="onboard"`（复用板载 Type-C，零接线）、`UART_BAUD=460800`、`JPEG_QUALITY=30`、`STREAM_EVERY=4`。
- **配套**：`tools/vol_monitor.py`（一个窗口同时看画面、日志、曲线、参数面板）。
- **状态**：历史但可用。注意它的协议和 10 的录制协议**不同**，别拿 vol_monitor 去接录制脚本。

### 2.8 `07_uart_check.py` — 外接 UART1 自检（85 行）

- **定位**：只在 06 设了 `STREAM_PORT="uart1"` 时才需要。默认 onboard 模式**零接线，直接跳过**。
- **功能**：验证 PIN_TX/PIN_RX 物理 IO 号、USB-TTL 的 TX/RX 有没有交叉接反、921600 能否稳定收发（PING/ECHO）。
- **状态**：备用。

### 2.9 `08_color_probe.py` — 彩色通道探测（546 行）

- **定位**：**改变方案的那个实验**。LCD 彩色直出，只扫刻线上方，逐通道算垂直梯度找最强跃变。
- **关键结论（实板数据）**：
  - `get_statistics()` 的 LAB 通道是真可用的：`a_mean()=17`、`s[8]=17`，与灰度 `mean=67` 不同；`l_mean` 与 `mean` 相同是文档规定的镜像行为
  - 灰度 `mean/l_mean` 在液面处梯度只有 1.0~1.2 → 无色液面在灰度里**不可见**
  - `a_mean` 在液面处梯度 2.7~5.5、range 15~20，且随加水移动 → **真液面只在 a 色度通道里可见**
- **官方文档依据**：Sipeed MaixPy image API（`l_mean()/a_mean()/b_mean()` 是方法要加括号）、machine.UART（`UART.repl_uart()`）。
- **状态**：历史（探测工具，结论已落到 09）。

### 2.10 `09_volumetric_color.py` — 彩色完整定容 v4.0（1000 行）★当前主推

- **定位**：08 的探测结论落地。单文件零依赖，IDE 点运行即可。
- **核心分工**：
  | 目标 | 通道 | 方法 |
  |---|---|---|
  | 刻线 | 灰度（`mean()×L_TO_GRAY=2.4` 归一化） | 05 已验证的找峰 + LOCK 冻结 |
  | 液面 | **a 色度通道** | **梯度/阶跃**检测 + 窗口内单行落差细化 |
- **函数结构**（按位置）：
  - **配置区**（35–140）：成像、刻线、液面、状态机、稳定性开关全在这里
  - **基础算法**（157–380）：`_num/_read_stat/_safe_idx`（数值入口防污染）、`row_profiles`（隔行取 L/a，曲线长度仍 224）、`detrend`、`subpixel`、`signed_peaks`、`window_peaks`、`local_peak`、`tri_band`（三带形状）
  - **刻线**（381–479）：`reset_lock`、`find_line` —— LOCK 冻结后刻线不再被液面带跑
  - **液面**（480–545）：`find_liquid` —— 只在 `y_line±40` 窗口内找阶跃，取离刻线最近的候选（下方圆台/瓶底反光物理上进不了竞争）
  - **合拢**（546–589）：`analyze` —— 门控 + 合拢兜底 + 出结果
  - **显示**（590–807）：`probe_lcd`、`apply_mirror`、`probe_ink`、`init`、`draw_hline`、`label`、`label_big`、`overlay`、`big_text`
  - **主程序**（808+）：`choose_line_color` → `init()` → `while True: try/except`（异常打串口 Traceback）
- **关键参数**：`DELTA_SIGN=+1`（实拍确认液面在刻线下方、加水向上靠近）、`ROW_STEP=2`（统计调用 224→112 次/帧，解决掉线）、`LOCK_FREEZE=True`、`MIN_LIQ_GAP=2`、`GRAD_SPAN=8`、`MIN_LIQ_GRAD=4.0`。
- **稳定性设置**：`DRAW_ON_IMAGE=False`、`LCD_TEXT=False`、`GC_EVERY=1` —— 跑稳后逐个打开。
- **状态**：**活跃主推**。上板验收看 `yl` 恒定、`aligned` 常驻 True、加水 `ad=|delta|` 单调变小到 0、state 走 ADD → SLOW ADD → DONE → OVER。

### 2.11 `10_record_stream.py` — 录制数据集（374 行）★

- **定位**：丝杆没装、只能手扶相机时，先把真实画面和板端统计量录下来，之后在电脑上调参。
- **函数结构**：
  - 配置区（62）：`UART_BAUD=460800`、`JPEG_QUALITY=32`、`MAX_FRAMES=900`、镜像/曝光/ROI
  - 工具（88–213）：`_num`、`_stat`（兼容方法/属性/索引三种 LAB API）、`crc8`、`apply_mirror`、`init_sensor`、`sample_rows`（隔行原始 L/a）、`jpeg_bytes`（`compressed→to_bytes` 三路径回退）、`clamp_i16`
  - `Sender` 类（214）：`send_bytes`、`send_profile`、`send_image`、`log`、`head` —— 帧格式 `AA55|TYPE|SEQ2|LEN4|PAYLOAD|CRC8`（CRC 在 payload 之后）
  - `open_uart` / `restore_repl`：接管 REPL 串口，结束恢复 115200
  - 主程序（298+）：等待 PC 的 `START`，收到后每帧发 PROF + LCD 预览 + IMG，`STOP` 发 END
- **关键**：PROF 发的是 `get_statistics()` 直出的**原始 L/a**（隔行），不是从 JPEG 反算的近似值 —— 这是仿真与板子同源的根本保证。
- **状态**：**活跃**。

### 2.12 早期骨架：`config.py` / `vision_core.py` / `protocol.py` / `main.py`

- `config.py`：PINS（早期 UART1 占位值）、VISION、BASICS、STATE 三段配置。
- `vision_core.py`：行均值 → 去趋势 → 三带二次拟合判形状的最早算法层。
- `protocol.py`：K210↔STM32 帧协议（CMD 定义：MEAS / HEARTBEAT / CAM_MOVE / SET_MODE / DONE 等），文件自己标注"骨架"。
- `main.py`：双工作模式状态机骨架（VOLUMETRIC / DISPENSE），TODO 一堆待现场标定。
- **状态**：骨架/历史，等待 STM32 联调时再拾起。

---

## 3. PC 端工具逐个说明

### 3.1 `tools/vol_monitor.py` — 实时监控窗口（626 行）

- **配套**：`k210/06_stream_lcd.py`（不是 10）。
- **依赖**：`pip install pyserial pillow`。
- **结构**：`crc8` / `pack_frame` → `FrameParser`（分片、坏 CRC 拒绝、非帧字节按行旁路到"串口输出"面板）→ `build_set_command` / `parse_cfg` → `Reader` 线程收串口 → `App` 类（Tkinter 四象限 GUI）。
- **窗口内容**：左上实时画面、左下串口输出+命令输入框、右上曲线、右下 28 项参数面板。
- **运行**：`python tools/vol_monitor.py --port COM9 --baud 460800`；`--selftest` 只跑协议自检。
- **状态**：可用，但配的是历史脚本 06。

### 3.2 `tools/record_dataset.py` — 录制接收端（333 行）

- **配套**：`k210/10_record_stream.py`。
- **结构**：`crc8` → `FrameParser`（分片 / 混文本 / 坏 CRC）→ `unpack_profile`（解 `<HHfH` + int16  curves）→ `write_readme` → `main`（发 START/STOP、写盘）。
- **产出**：`frames/00000.jpg…`、`profiles.jsonl`、`video.mjpeg`、`meta.json`、`README.txt`。
- **运行**：
  ```powershell
  python tools/record_dataset.py --port COM4 --baud 460800 --out dataset/session01 --seconds 60
  ```
- **状态**：活跃。已修复 README 里 `100%` 被当格式符的 bug。

### 3.3 `tools/replay_sim.py` — 离线重放 + 网格搜索（708 行）

- **定位**：把录制的曲线注入 09 算法区逐帧重放，做参数优化。
- **结构**：
  - `load_algo()`：exec `09_volumetric_color.py` 主程序之前的算法区，打桩 sensor/lcd —— **没有第二份算法实现**
  - `read_profiles` / `expand` / `make_runner`：隔行曲线还原成 224 长，替换 `row_profiles` 指向录制数据
  - `replay()`：复刻 09 主循环（LOCK/HOLD/EMA/状态机都按帧顺序保留）
  - `score()`：aligned 率 / delta 覆盖 / 刻线跳动 / 状态翻转综合评分；有 labels.csv 时改用 MAE
  - `optimize()`：7 参数坐标下降或全网格
  - `svg_line` / `svg_row_curve` / `write_report` / `write_player`：输出 `report.html` + `player.html` + `recommended.txt` + `replay.csv`
- **运行**：`python tools/replay_sim.py --dataset dataset/session01 [--grid coord|full|none] [--labels labels.csv]`
- **状态**：活跃。`player.html` 只能播放，**不能实时调参**（那是 tune_live 的活）。

### 3.4 `tools/tune_live.py` — 实时调参工作台（1001 行）★

- **定位**：像调示波器一样 —— 播放真实画面、拖参数、标注线立刻动。
- **结构**：
  - `PARAM_DEFS`（21 个参数）+ `CORE_KEYS`（7 个核心）：每个参数带 label/hint，界面直接解释"调大会怎样"
  - `clamp` / `is_int_param` / `as_number`：类型护栏（整数参数进 `range()`，不能是 float）
  - `Workspace` 类：`frames_for`（按 L_TO_GRAY 缓存展开）、`apply`（写回 ns）、`run`（整段重放）、`compact`、`sensitivity`（单参数扰动排序）、`optimize`（子集快速试算 + 全量验证 + 防退化）、`export_text`（只列与默认不同的参数）
  - `Handler`：本地 HTTP，`/api/init` `/api/recompute` `/api/sensitivity` `/api/optimize` `/api/export` `/api/frame` `/api/curve`
  - `PAGE`：内嵌的单页 HTML+JS，画面叠蓝线（刻线）/橙线（液面）/黄带（容差），时间线可点击跳帧
  - `make_demo` / `selftest` / `main`
- **关键设计**：直接 `import replay_sim`，算法就是 09 的原版，**没有 JS 复刻**，参数能原样搬回板子。
- **运行**：`python tools/tune_live.py --dataset dataset/session01`（自动开浏览器）；`--demo` 合成数据体验；`--selftest` 自测。
- **性能**（420 帧）：单次重算 0.24s、自动优化 1.85s、"该调哪个"约 7s。
- **状态**：**活跃主推**。

### 3.5 测试脚本

| 文件 | 作用 | 运行 |
|---|---|---|
| `offline_selftest.py` | 用合成曲线验 `vision_core`：水平线/凹液面/极性反转/亚像素误差 | `python tools/offline_selftest.py` |
| `test_volumetric.py` | 打桩 sensor/lcd，验 04 与 05 完整状态机一致性（12+ 场景） | `python tools/test_volumetric.py` |
| `test_stream.py` | 打桩 UART，验 06 的 CFG/LOG/PROF/IMG 帧与参数回写 | `python tools/test_stream.py` |

---

## 4. STM32 侧

- **`stm32/README.md`**：最权威的设计说明。工具链（ST-Link SWD，Keil5 五坑）、外设分配定稿、急停/限位的硬件逻辑、烧录验证方法。
- **`stm32/00_flash_test.c`**（76 行）：**唯一完整可编译的代码**。纯寄存器、零库依赖，PA0 每 0.5s 翻转、PC13 同步翻转，用万用表验证程序在跑。
- **注意**：STM32 的控制代码**仍是骨架**，还没写。K210↔STM32 帧协议定义在 `k210/protocol.py`。

---

## 5. 文档与打印件

| 文件 | 作用 |
|---|---|
| `README.md` | 方案演进全记录：§0.1–0.18 视觉迭代、§1–7 硬件/协议/状态机/路线、§8 目录 |
| `assembly.html` | 组装示意，浏览器打开可打印 |
| `wiring.html` | 引脚级接线图，含 47 个线号 N01–N52、急停/限位接法 |
| `bom.html` | 采购详表，勾选框 + 推荐总价，标注"两块 A4988 最容易漏买" |
| `tools/print_target.svg` | A4 打印靶标（容量瓶到货前替代用） |
| `tools/print_meniscus_card.html` | 液面读数卡打印稿（黑白边界 / 稀疏条纹两张） |

---

## 6. 三套串口协议（别混用）

| 协议 | 帧格式 | 谁用 | 配套 PC 工具 |
|---|---|---|---|
| K210↔STM32 | `AA55|LEN|SEQ|CMD|PAYLOAD|CRC16|0D` | `protocol.py`（骨架） | 无 |
| 06 图传 | `AA55|TYPE|LEN2|PAYLOAD|CRC8` | `06_stream_lcd.py` | `vol_monitor.py` |
| 10 录制 | `AA55|TYPE|SEQ2|LEN4|PAYLOAD|CRC8`（CRC 在 payload 后） | `10_record_stream.py` | `record_dataset.py` |

**拿 vol_monitor 去接录制脚本会全乱码** —— 帧头长度字段都不一样。

---

## 7. 版本演进速查（为什么编号到 10）

| 版本 | 解决了什么 | 为什么被取代 |
|---|---|---|
| 00–02 | 摸清固件能力、验收成像、靶标验证 | 任务完成 |
| 03 | LCD 实时对线，实板验证 | 仍在用（手动对线） |
| 04 | 加液体识别（模块化四文件） | IDE 不自动上传依赖，缓存坑 |
| 05 | 单文件化 + 分阶段门控 | 灰度里看不见无色液面 |
| 06 | 加 PC 图传 | 协议被 10 取代（用于调参） |
| 07 | 外接 UART 自检 | 默认零接线，用不到 |
| 08 | 彩色通道探测 | 探测工具，结论已落地 |
| 09 | 刻线走灰度 + 液面走 a 色度 | **当前主推** |
| 10 | 录制原始 JPEG + 曲线 | **当前主推**（录制阶段） |

---

## 8. 常见坑（看一眼省半天）

1. **IDE 点"运行"只发当前脚本** —— import 的本地 `.py` 不会自动上传。这就是 01/04 模块版失败、05 之后全改单文件的原因。
2. **COM 口独占** —— Windows 下一个口只能一个程序开。录制时 IDE 必须断开；`vol_monitor.py` 和 IDE 也不能同时开。
3. **06 的图传一跑 IDE 就断连** —— REPL 串口被脚本接管并改成 460800，是预期行为。
4. **`--seconds 60` 到点自动 STOP** —— 终端那行提示不是让你马上按 Ctrl+C。
5. **不要每帧 `to_grayscale(copy=True)`** —— 每帧多分配约 300KB，K210 堆碎片会 hard fault（无 Traceback 直接死）。09 用 `L×2.4` 线性归一化代替。
6. **液面是阶跃不是峰** —— 用找峰模型会把瓶底反光当液面；09 用梯度/阶跃检测 + ROI 隔离。
7. **`DELTA_SIGN` 靠加水实验定，不靠推理** —— VFLIP 把上下翻过，只有"加水时 delta 是否单调变小"能定方向。当前值 `+1`。
8. **仿真调出的参数最后必须上板加水验收** —— 三带合拢判定在 PC 上用中央带曲线近似，贴线 ±2px 的行为以实板为准。
