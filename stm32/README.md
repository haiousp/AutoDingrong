# STM32F103C8T6 侧设计说明

K210 只提供「测量值 + 建议」，**所有执行裁决与安全保护都在 STM32**。这条不能让：K210 死机、串口断链、画面被遮挡时，STM32 必须能无条件停泵。

> 板卡依据：立创·地阔星 STM32F103C8T6 原理图（嘉立创EDA，2024-06-13）。Type-C 的 D+/D− 直连 PA12/PA11（原生 USB），板上无 CH340；下载走原理图的 `SWD 接口 H1`。

## 0. 工具链与烧录

- **硬件**：ST-Link V2 接原理图 `SWD 接口 H1`（`3V3 / PA13-SWDIO / PA14-SWCLK / GND`，四针无 NRST），板子 Type-C 单独供 5 V。板载 Type-C 是原生 USB（PA11/PA12），按 AN2606 的 F103 中容量 ROM bootloader **只有 USART1、没有 USB DFU**，不能直接烧录。
- **软件**：`STM32CubeProgrammer`（连接验证、烧 hex/bin、Option Bytes）+ `STM32CubeIDE`（写码、编译、下载、调试），均免费。CubeIDE 2.0 起 CubeMX 独立，需另装；`STM32 ST-LINK Utility` 已停更，别用。
- **备用**：外接 USB-TTL 到 `A09/A10` + BOOT0=1、BOOT1=0、复位、8E1，走 CubeProgrammer UART 下载；可省 ST-Link 但无在线调试。
- 首次烧录起始地址 `0x08000000`，烧完 BOOT0 拨回 0 再复位。`PA13/PA14` 已被 SWD 占用，CubeMX 里不要配成 GPIO。详见 `wiring.html`「烧录实操」。

### 0.1 没有板载 LED 怎么验证烧录成功

板子原理图读到 `LED ×2`，多半是电源 / USB 指示灯，**不一定有用户可控 LED**。别靠点灯判断，按可靠性排序：

| 方法 | 怎么做 | 证明什么 | 额外成本 |
|---|---|---|---|
| **① Keil Debug 单步 / 断点**（最推荐） | ST-Link 接 SWD，Keil 点 `Debug`：能停在 `main()`、单步往下走、看变量与 PC 指针变化 | **程序确实在跑**，还能定位卡在哪一行 | 0（ST-Link 已在 BOM） |
| ② 烧录日志 + Verify | Build Output 看 `Erase Done / Programming Done / Verify OK`；或 CubeProgrammer 读回 `0x08000000` 与 hex 比对 | 固件**写进 Flash** 了（不代表跑起来） | 0 |
| **③ GPIO 翻转 + 万用表**（无灯首选） | 烧 `stm32/00_flash_test.c`：PA0 约 0.5 s 翻转；红表笔接 `A00` 排针、黑表笔接 `GND`，直流电压档看 `0 V ↔ 3.3 V` 跳变 | 程序在跑 + 时钟正常 + IO 正常 | 0（万用表是必买件） |
| ④ 外接 LED | `A00` → LED → 100~220 Ω → `GND` | 直观可见 | 几毛钱，电阻包里已有 |
| ⑤ USART1 printf | 外接 USB-TTL 到 `A09/A10`，串口助手看心跳字符串 | 程序在跑 + 串口通 | 需可选 USB-TTL |

> **PC13 若真有用户 LED，是低电平点亮（灌电流）**：写 `0` 亮、写 `1` 灭。很多点灯程序写反，结果误以为「没烧进去」。`00_flash_test.c` 同时翻转 PA0 与 PC13，两种情况都覆盖。该文件是**纯寄存器、零库依赖**，编译不到 1 KB，Keil 新建空工程加个 Startup 就能编。

**Keil5 配置 5 个坑**（立创官方入门手册本身也是用 Keil 教的）：

1. `Debug` → 选 `ST-Link Debugger` → `Settings` → Port 选 **SW**（不是 JTAG），SW Device 应能读出 IDCODE
2. `Utilities` → `Use Target Driver for Flash Programming` → `Flash Download` 勾 **Reset and Run**
3. **`Pack` 页取消 `Enable` 勾选** —— 立创官方手册明确警告，不取消会「烧录完无法自动复位运行」，Keil V5.39 等新版本的高频坑
4. Flash 编程算法选 STM32F10x **Medium Density**（64 KB / 128 KB），别选错容量
5. `BOOT0=0、BOOT1=0`；烧完程序不跑，先量 BOOT0 电平再查代码

**Keil MDK-Lite（免费评估版）**：官方限制 **32 KB 代码 + 数据**，但支持 ST-Link 下载和基本调试（断点、变量观察），做最小自检绰绰有余。后续工程若超 32 KB，可换 **STM32CubeIDE**（完全免费、无代码限制），或降优化等级压缩体积。

> 这套验证与「Type-C 能不能直烧」的 30 秒实测用同一套硬件、互不冲突，到货可以一起做。

## 1. 外设分配（最终定稿 v2，与 wiring.html / bom.html 一致）

商品标注图确认板上有 `TYPE-C 通信与供电`、`下载模式选择`（BOOT 跳线）与 `SWD 下载口`。为不再纠结 Type-C 后面是 CH340 还是原生 USB，**K210 改走 USART2，PA9/PA10 整对让给板载 Type-C**。

| 外设 | STM32 引脚 | 板上丝印 | 用途 | 备注 |
|---|---|---|---|---|
| **USART2** | PA2 (TX) / PA3 (RX) | `A02/A03` | 与 K210 通信，115200 8N1（N41/N42） | 交叉相连、各串 100~220 Ω；开 IDLE 中断 + DMA 收，或 RXNE 中断 + 环形缓冲 |
| USART1 | PA9 / PA10 | `A09/A10` | **空出**，可接外接 USB-TTL 做 printf 调试或串口下载（BOOT0=1、8E1） | 原理图确认板上无 CH340，PA9/PA10 是干净排针；不作 K210 通信 |
| TIM2_CH1 | PA0 | `A00` | Z 轴 STEP（N21） | 硬件定时器出脉冲，不占 CPU |
| GPIO | PA1 | `A01` | Z 轴 DIR（N22） | |
| **TIM3_CH1** | PA6 | `A06` | 泵 STEP（N31） | 由原 PA2 挪来；脉冲数换算加液体积 |
| GPIO | PA7 | `A07` | 泵 DIR（N32） | 短时反转做回吸防悬滴 |
| GPIO | PB12 / PB13 | `B12/B13` | 两块 A4988 的 EN（N23/N33） | **低有效**，上电默认输出高（禁用） |
| EXTI4 / EXTI5 | PA4 / PA5 | `A04/A05` | Z 轴上下限位（N51/N52） | 10 kΩ 上拉 + 100 nF 防抖；触发即停 Z 轴 |
| SWD | PA13 / PA14 | `3V3/DIO/CLK/GND` | ST-Link 下载调试（N45/N46/N48） | 四针无 NRST，需要时从右侧 `RST` 排针引 N47；这两脚不要配成 GPIO |
| IWDG | — | — | 独立看门狗 | 主循环卡死时复位并停泵 |
| TIM4 | — | — | 1 ms 时基 / 超时计时 | 心跳、静置、动作超时 |

A4988：`VMOT` 接 12 V，`VDD` 接 3.3 V/5 V 逻辑，1/16 细分（MS1/2/3 全拉高）。两台驱动电源与 K210 / STM32 逻辑电源分开走线，**单点共地**，电机端并 100 µF 电解 + 0.1 µF 瓷片。

## 2. 运动换算

```
Z 轴：42 步进 1.8°(200 步/转)，1/16 细分 = 3200 微步/转
      T8×2 导程 2 mm -> z_um_per_step = 2000/3200 = 0.625 um/微步
      T8×8 导程 8 mm -> z_um_per_step = 8000/3200 = 2.500 um/微步
      按买回来的导程填 config.py 的 STATE["z_um_per_step"]
      相机移动 2.5 mm -> T8×2 需 4000 微步

泵  ：一体化步进蠕动泵典型 1.5 mL/转（6.4x9.6 mm 管）
      细管泵头（1.6/2.4 mm 管）约 0.3~0.48 mL/转
      1/16 细分下 k_pump ≈ 1.5/3200 = 0.000469 mL/微步（仅估值，务必称重标定）
      k_pump = V_实测 / N_微步   [mL/微步]
      送 target_mL 需微步数 = target_mL / k_pump
      换管 / 换液体 / 改管长都要复标
```

`k_pump` 存在 Flash 参数区（或先用常量），上位机可通过 `CTRL_CAL` 触发标定流程后写回。

## 3. 主状态机（与 K210 对应）

```
上电：EN=1(禁驱动) -> Z轴回零 -> 建立 z_step=0 -> 等 SET_TASK / START
VOLUMETRIC:
  收 CAM_MOVE -> 检查限位与行程上限 -> 走微步 -> 回 Z_POS -> 停稳 200ms
                （K210 自行在停稳后采图做粗扫/精调）
  收 SET_MODE ->  Mode FAST:  泵 150~200 rpm 连续
                  Mode SLOW:  泵 5~20 rpm 或定时点动
                  Mode ONE_DROP: 走固定微步数 -> 反转 2~5 微步回吸 -> 静止
                  Mode STOP:  立即停泵
  每个动作后回 PUMP_STEPS(增量, phase) 供 K210 统计体积
DISPENSE:
  收到 SET_TASK(1, target_mL) 后不依赖 K210：
  steps = target_mL / k_pump -> 快加至 95% -> 慢滴至 100% -> 回吸 -> 上报完成
```

## 4. 安全保护（必须实现，优先级从高到低）

1. **限位中断**：任一限位触发 → 立即停 Z 轴 STEP，置故障标志，拒绝后续 `CAM_MOVE`。
2. **通信看门狗**：超过 500 ms 未收到任何 `MEAS` 或 `HEARTBEAT` → 立即 `EN=1` 停泵、停 Z 轴，并发 `ERROR(ERR_LINK)` 给上位机。**不能等 K210 说停。**
3. **超调保护**：`SET_MODE` 收到 FAST/SLOW 时，若 K210 上报的 Δ 已是负值或 conf < 阈值，忽略该建议直接停泵。
4. **动作超时**：单次定容总时长上限（如 5 min）、单次单滴等待上限（如 3 s）、粗扫总步数上限，超时进 ERROR。
5. **硬限位之外的软限位**：`z_step` 超出 `[0, Z_MAX]` 拒绝执行。
6. **上电/复位默认态**：泵使能禁用、Z 轴不动，必须收到明确的 `CTRL_START` 才动作。
7. IWDG 喂狗放在主循环，任何 while 阻塞都要有超时退出。

## 5. 帧解析（注意字节对齐）

```c
typedef struct __attribute__((packed)) {
    uint8_t  head[2];   /* 0xAA 0x55 */
    uint8_t  len;       /* = 2 + payload_len */
    uint8_t  seq;
    uint8_t  cmd;
    uint8_t  payload[];
    /* 随后 uint16_t crc16 (小端), uint8_t tail = 0x0D */
} Frame_t;
```

务必用 `__attribute__((packed))` 或手工逐字节移位解析，默认结构体对齐会错位。CRC16-CCITT（poly 0x1021，init 0xFFFF，覆盖 `head..payload`）与 `k210/protocol.py` 完全一致；收到帧后回 `ACK(seq, cmd_echo)`，K210 事件帧 200 ms 没收到 ACK 会重发最多 3 次。

`MEAS` payload 小端：`<BBhhhhh>` = state, conf, Δ×100(mm), y_line, y_m, V×100(mL)。

## 6. 标定流程（教学级，用 0.01 g 电子秤）

1. 泵管路充满水、滴嘴排净气泡，杯置于秤上去皮。
2. 令泵连续走 `N = 50000` 微步（约 15~20 mL，按 k_pump 粗估值定），记录质量 `m` 克。
3. `k_pump = m / N`（水取 1.00 g/mL），写入 Flash。
4. 定容模式下同时让 K210 记录液面像素位移 `Δp`，`k_vis = m / Δp`（mL/px），通过 `CTRL_CAL` 下发。
5. 重复 3 次取平均；换硅胶管、换液体粘度、改变滴嘴高度后**必须重标**。
6. 验收：定量送 20.00 mL，秤测误差 < ±0.5 mL；定容 100 mL 重复 5 次，偏差 < ±0.5 mL。

## 7. 上电自检清单

- [ ] 12 V / 5 V / 3.3 V 电压正常，共地可靠
- [ ] 两台 A4988 的 EN 默认为禁用，电流限制电位器调到匹配电机（避免烧步进）
- [ ] Z 轴上电回零成功，两个限位开关都能触发停机
- [ ] 串口自发自收通过，K210 `00_check_board.py` 输出已存档
- [ ] K210 能出稳定灰度图、行曲线能看到刻线与弯月面两个峰
- [ ] 称重标定完成并写入 `k_pump` / `k_vis`
- [ ] 拔掉 K210 串口线，验证 STM32 在 500 ms 内自动停泵

## 8. 与 K210 代码的对应关系

| K210 | STM32 |
|---|---|
| `CAM_MOVE(dir, steps)` `<Bi` | 执行 Z 轴微步（steps 为 int32 微步，回最优位置时可超 65535），回 `Z_POS` |
| `SET_MODE(mode)` | 裁决后驱动泵，回 `PUMP_STEPS(增量, phase)` |
| `MEAS / HEARTBEAT` | 刷新通信看门狗 |
| `DONE / ERROR` | 停泵、上报上位机、恢复 IDLE |
| `SET_TASK / CTRL / ACK` | 由 STM32 / 上位机发出 |

代码骨架见 `k210/main.py`；本侧暂不生成完整 CubeMX 工程，先按上述状态机在现有工程模板里实现，联调阶段再补异常分支。
