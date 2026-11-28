"""
07_uart_check.py - UART1 外接模块接线自检（单文件、零本地依赖）

⚠️ 只在 06_stream_lcd.py 设了 STREAM_PORT="uart1" 时才需要本脚本。
   默认 STREAM_PORT="onboard" 复用板载 Type-C，**零接线，直接跳过本脚本**。

用途：接了外接 USB-TTL 模块后，先确认三件事：
  1) PIN_TX / PIN_RX 这两个物理 IO 号在你这块亚博板上对不对
  2) 外接 USB-TTL 模块的 TX/RX 有没有交叉接反
  3) 921600 波特率能不能稳定收发

接线：USB-TTL 的 TX -> 板 PIN_RX，RX -> 板 PIN_TX，GND 共地。
      USB-TTL 用 3.3 V TTL 电平，不要接 5 V 到 K210 的 IO。
      板载 CH340（COM9）保持给 CanMV IDE 用，不要动。

步骤：
  1) 把本文件用 IDE 点运行，串口终端应打印 [uart] init OK
  2) 电脑上打开 vol_monitor.py 或任意串口助手，选 USB-TTL 的那个 COM 口、
     波特率 921600，应每 0.5 s 收到一行 PING n=...
  3) 从电脑发一行文字（带回车），板子会回显 ECHO: ...
  4) 三项都通 -> 把 06_stream_lcd.py 里的 PIN_TX/PIN_RX/UART_BAUD
     改成本文件里验证过的值，再运行 06

若收不到：换波特率 115200 试；检查 TX/RX 是否交叉、GND 是否共地；
         换一对 IO 号（不同 K210 板的引出脚不一样）。
"""
import time
from machine import UART
from fpioa_manager import fm

# ---- 与 06_stream_lcd.py 保持一致 ----
PIN_TX = 7
PIN_RX = 6
UART_BAUD = 921600

print("==== UART1 图传接线自检 ====")
try:
    fm.register(PIN_TX, fm.fpioa.UART1_TX, force=True)
    fm.register(PIN_RX, fm.fpioa.UART1_RX, force=True)
    print("[uart] pin TX=%d RX=%d registered" % (PIN_TX, PIN_RX))
except Exception as e:
    print("[uart] fm.register failed -> %s" % e)
    raise

uart = None
tries = (
    lambda: UART(UART.UART1, UART_BAUD, 8, 0, 0,
                 timeout=10, read_buf_len=4096),
    lambda: UART(UART.UART1, UART_BAUD, 8, None, 1,
                 timeout=10, read_buf_len=4096),
    lambda: UART(UART.UART1, UART_BAUD,
                 timeout=10, read_buf_len=4096),
    lambda: UART(UART.UART1, UART_BAUD),
)
for f in tries:
    try:
        uart = f()
        break
    except Exception as e:
        print("[uart] ctor try failed -> %s" % e)
if uart is None:
    print("[uart] all constructor forms failed")
    raise RuntimeError("UART init failed")

print("[uart] init OK baud=%d" % UART_BAUD)
print("[uart] PC should now see PING lines; send a line to get ECHO back")

n = 0
while True:
    n += 1
    try:
        uart.write("PING n=%d baud=%d\n" % (n, UART_BAUD))
    except Exception as e:
        print("[uart] write failed -> %s" % e)
    try:
        data = uart.read()
    except Exception:
        data = None
    if data:
        try:
            uart.write("ECHO: " + data.decode().strip() + "\n")
        except Exception:
            uart.write("ECHO: <binary>\n")
        print("[uart] got %r" % data)
    time.sleep_ms(500)
