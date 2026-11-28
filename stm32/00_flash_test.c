/*
 * 最小烧录 / 运行自检 —— 不依赖任何固件库，不需要板载 LED
 * ================================================================
 * 现象：PA0（板上 A00 排针）约每 0.5 s 翻转一次。
 *       万用表直流电压档：红表笔接 A00、黑表笔接 GND，
 *       读数应在 0 V 与 3.3 V 之间来回跳。
 *       若板上有 PC13 用户 LED，它也会同步闪烁（低电平点亮）。
 *
 * 用途：容量瓶 / 机构 / 上位机都还没到时，先证明
 *       ① 固件确实写进 Flash   ② 程序确实在跑   ③ 时钟与 IO 正常。
 *
 * Keil 用法：
 *   1) 新建工程，芯片选 STM32F103C8；勾选添加 Startup File
 *      （startup_stm32f10x_md.s）。若用 Manage Run-Time Environment，
 *      勾 Device -> Startup，会自动带上 system_stm32f10x.c。
 *   2) 把本文件加入工程，编译下载（MDK-Lite 32 KB 限制远够，本程序 < 1 KB）。
 *   3) Debug 选 ST-Link / SW，Flash Download 勾 Reset and Run，
 *      Pack 页取消 Enable，BOOT0 = 0。
 *
 * 若链接报 "undefined symbol SystemInit"，把文件末尾那段
 * SystemInit 兜底函数取消注释即可（工程已带 system_stm32f10x.c 时不要启用）。
 *
 * 寄存器地址来自 STM32F103 参考手册（RM0008）：
 *   RCC_APB2ENR 0x40021018   bit2=IOPAEN  bit4=IOPCEN
 *   GPIOA_CRL   0x40010800   PA0  -> bit3:0
 *   GPIOA_ODR   0x4001080C
 *   GPIOC_CRH   0x40011004   PC13 -> bit23:20
 *   GPIOC_ODR   0x4001100C
 */

#define RCC_APB2ENR (*(volatile unsigned int *)0x40021018)
#define GPIOA_CRL   (*(volatile unsigned int *)0x40010800)
#define GPIOA_ODR   (*(volatile unsigned int *)0x4001080C)
#define GPIOC_CRH   (*(volatile unsigned int *)0x40011004)
#define GPIOC_ODR   (*(volatile unsigned int *)0x4001100C)

/* 粗略延时：默认 HSI 8 MHz，不配置系统时钟也能跑，只求能看出翻转 */
static void delay(volatile unsigned int t)
{
    while (t--) {
        volatile unsigned int i;
        for (i = 0; i < 8000; i++) {
            /* volatile 防止被编译器优化掉 */
        }
    }
}

int main(void)
{
    /* 1) 开 GPIOA / GPIOC 的 APB2 时钟 */
    RCC_APB2ENR |= (1u << 2) | (1u << 4);

    /* 2) PA0 -> 通用推挽输出 2 MHz（CNF=00, MODE=10 -> 0x2） */
    GPIOA_CRL &= ~(0xFu << 0);
    GPIOA_CRL |=  (0x2u << 0);

    /* 3) PC13 -> 通用推挽输出 2 MHz（若有板载用户 LED） */
    GPIOC_CRH &= ~(0xFu << 20);
    GPIOC_CRH |=  (0x2u << 20);

    /* 4) 初始输出高：PA0 = 3.3 V，PC13 LED 灭 */
    GPIOA_ODR |= (1u << 0);
    GPIOC_ODR |= (1u << 13);

    for (;;) {
        GPIOA_ODR ^= (1u << 0);    /* 万用表看这一脚 */
        GPIOC_ODR ^= (1u << 13);   /* 若有 LED，低电平时亮 */
        delay(250);
    }
}

/* 仅当链接报 undefined symbol SystemInit 时取消注释：
void SystemInit(void)
{
}
*/
