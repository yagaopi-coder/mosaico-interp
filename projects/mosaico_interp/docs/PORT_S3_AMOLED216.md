# 移植到微雪 ESP32-S3-Touch-AMOLED-2.16 —— 执行方案（定稿版）

> 状态：**方案定稿，板未到货，尚未开始移植**
> 版本：2026-12-02 重写（基线＝随声译 v1.0 定案版，6 语双向 8 对 / 14 个方向）
> 编写：Rock
> 适用：用 `¥169–195` 的微雪 S3 板替代 `US$59` 的 ESP-Mosaico 套件，跑同一套固件

---

## 0. 一分钟结论

**可行，代码侧只需要动 4 个文件、约 80 行。** 根本原因是这块微雪板和现役板用的是
**同一颗屏驱动 IC（CO5300 QSPI 480×480）**，而且微雪 BSP 把「换麦克风芯片（ES8311→ES7210）」
这件事封装在 BSP 内部，我们调的是同名同签名的 `bsp_audio_codec_microphone_init()`，因此音频
业务代码一行都不用改。

真正的工作量不在写代码，在 **4 个「BSP 接口形状不一样」的坑** + **1 个新增的编译期前置（S3 工具链没装）**。

### 0.1 与 2026-12-01 那版的差异（已按 BSP 源码逐行核对，共 5 处纠正）

| # | 12-01 版的写法 | 实际（源码为准） | 影响 |
|---|---|---|---|
| 1 | `bsp_display_config_t config = BSP_DISPLAY_DEFAULT_CONFIG();` | **微雪的 `bsp_display_config_t` 只有一个字段 `int max_transfer_sz`**，没有默认配置宏 | 直接抄会编不过 |
| 2 | `bsp_touch_new(BSP_LCD_ROTATION_DEFAULT, &touch)` | **签名是 `bsp_touch_new(const bsp_display_cfg_t *, &touch)`**，rotation 在结构体里，且类型是 `esp_lv_adapter_rotation_t` 不是 `bsp_display_rotation_t` | 直接抄会编不过 |
| 3 | `bsp_display_get_panel_io()` | **微雪 BSP 没有这个函数**，io 从 `bsp_display_new(cfg, &panel, &io)` 的第 3 个出参拿 | 直接抄会编不过 |
| 4 | 「PMU AXP2101 不给电 codec 就没声 ⚠️ 新增」 | `esp32_s3_touch_amoled_2_16.c` **全文 0 处** `axp` / `pmu` 引用，BSP 完全不碰 AXP2101 | 这条是猜的，降级为「待台架验证」 |
| 5 | 「ES7210 是 4 通道 TDM，与 mono Philips 冲突 🔴」 | `esp_codec_dev` 的 es7210 驱动**只在选 ≥3 个麦时才切 TDM**（`ENABLE_TDM_MAX_NUM = 3`）；BSP 用 `{.ctrl_if}` 不设 `mic_selected`，默认 `MIC1\|MIC2` 两麦 → **走普通 I2S 2 通道，不是 TDM** | 风险从 🔴 降到 🟡，见 R1 |

5 条里有 3 条是「照抄就编不过」，所以这一版把 §3、§4 全部换成**贴源码原文**，不再凭印象写。

---

## 1. 目标硬件

微雪 **ESP32-S3-Touch-AMOLED-2.16**（SKU 33969，带电池版 33970）

| 项 | 微雪 2.16 | 现役 S31-Mosaico | 差异影响 |
|---|---|---|---|
| 主控 | ESP32-S3R8，双核 LX7 **@240 MHz**（Xtensa） | 双核 RISC-V @320 MHz | ⚠️ Opus 余量变薄，见 R2 |
| PSRAM | 8 MB **OPI（八线）@80 MHz** | 16 MB @250 MHz | ⚠️ PSRAM 带宽约 1/3，Opus 栈在 PSRAM 上更慢 |
| Flash | 16 MB NOR | 16 MB NOR + 128 MB NAND | ✅ 分区表可原样用（末尾用到 15.0 MB） |
| 屏 | 2.16" AMOLED **480×480，CO5300，QSPI** | 同 IC、同分辨率 | ✅ `main.json` 零改动 |
| 触摸 | CST9217（I2C 0x5A，INT=GPIO11，RST=GPIO40） | CST9220 | ⚠️ 驱动组件不同（`waveshare/esp_lcd_touch_cst9217`） |
| 播放 codec | ES8311（I2S 从机，MCLK 来自 ESP） | ES8311 | ✅ 同名函数 |
| 录音 codec | **ES7210**（双数字麦 ADC，0x80，I2S 从机） | ES8311 内置 ADC 单麦 | ⚠️ R1 |
| 功放使能 | GPIO46（`BSP_POWER_AMP_IO`） | GPIO45（`BSP_AUDIO_PA_CTRL`） | ✅ 改宏 |
| PMU | AXP2101（I2C 0x34，BSP **不初始化**） | 无 | ⚠️ R5 |
| 其它 | QMI8658 IMU / PCF85063 RTC / TF / 电池 | IMU/BMM150/马达/NAND | 都不用 |

价格：微雪官网/天猫 ¥169–195，US$29.99。**常备现货。**
采购时注意：**要 16 MB flash 版本**（有些链接卖的是 N8R2/N16R8 混发，问清 R8 八线 PSRAM）。

---

## 2. 引脚对照表（来源：微雪官方 BSP 头文件）

> 出处：`github.com/waveshareteam/Waveshare-ESP32-components` → `bsp/esp32_s3_touch_amoled_2_16/include/bsp/esp32_s3_touch_amoled_2_16.h`，Apache-2.0。
> 本地已缓存全量副本：`Claw/.tmp/wsbsp/wsbsp216/`。

| 信号 | 微雪 2.16 | 现役 S31 板 | 备注 |
|---|---|---|---|
| LCD CS | **GPIO12** | GPIO50 | |
| LCD PCLK（QSPI CLK） | **GPIO38** | GPIO44 | |
| LCD DATA0..3 | **GPIO4 / 5 / 6 / 7** | 36 / 51 / 35 / 9 | |
| LCD RST | **GPIO39** | GPIO42 | |
| LCD TE | **无** | GPIO43 | ⚠️ 必须删掉我们的 TE 分支 |
| LCD 背光 | NC（AMOLED 自发光，亮度走 0x51 命令） | NC | 同一套 |
| 触摸 INT / RST | **GPIO11 / GPIO40** | GPIO6 / NC | GSP 用轮询，INT 不参与 |
| I2C SCL / SDA | **GPIO14 / GPIO15** | GPIO0 / GPIO1 | 触摸 + 双 codec + PMU 共享，400 kHz |
| I2S MCLK | **GPIO42** | GPIO54 | |
| I2S BCLK（SCLK） | **GPIO9** | GPIO37 | |
| I2S LRCK（LCLK） | **GPIO45** | GPIO49 | |
| I2S DOUT（ESP→ES8311） | **GPIO8** | GPIO52 | 播放 |
| I2S DIN（ES7210→ESP） | **GPIO10** | GPIO40 | 录音 |
| 功放 PA | **GPIO46** | GPIO45 | |
| SD | CMD1 / CLK2 / D0 3（1-line SDMMC） | — | 可选，我们不用 |

---

## 3. 微雪 BSP 关键源码（照抄，别自己推）

### 3.1 三个结构体（这是 12-01 版错得最狠的地方）

```c
/* bsp/display.h —— 注意：只有 max_transfer_sz，没有 rotation，没有 LVGL 字段 */
typedef struct {
    int max_transfer_sz;    /*!< Maximum transfer size, in bytes. */
} bsp_display_config_t;

typedef enum {
    BSP_DISPLAY_ROTATE_0   = 0,
    BSP_DISPLAY_ROTATE_90  = 1,
    BSP_DISPLAY_ROTATE_180 = 2,
    BSP_DISPLAY_ROTATE_270 = 3,
} bsp_display_rotation_t;

/* bsp/esp32_s3_touch_amoled_2_16.h —— LVGL 用的配置，bsp_touch_new 收的是它 */
typedef struct {
    esp_lv_adapter_config_t          lv_adapter_cfg;
    esp_lv_adapter_rotation_t        rotation;         /* ← 不是 bsp_display_rotation_t */
    esp_lv_adapter_tear_avoid_mode_t tear_avoid_mode;
    struct {
        unsigned int swap_xy;
        unsigned int mirror_x;
        unsigned int mirror_y;
    } touch_flags;
} bsp_display_cfg_t;
```

### 3.2 `bsp_display_new()` —— 三参数，且自己会开屏

```c
esp_err_t bsp_display_new(const bsp_display_config_t *config,
                          esp_lcd_panel_handle_t *ret_panel,
                          esp_lcd_panel_io_handle_t *ret_io)
{
    assert(config != NULL && config->max_transfer_sz > 0);
    const spi_bus_config_t buscfg = CO5300_PANEL_BUS_QSPI_CONFIG(
        BSP_LCD_PCLK, BSP_LCD_DATA0, BSP_LCD_DATA1, BSP_LCD_DATA2, BSP_LCD_DATA3,
        config->max_transfer_sz);
    ESP_ERROR_CHECK(spi_bus_initialize(BSP_LCD_SPI_NUM, &buscfg, SPI_DMA_CH_AUTO));

    esp_lcd_panel_io_spi_config_t io_config = CO5300_PANEL_IO_QSPI_CONFIG(BSP_LCD_CS, NULL, NULL);
    io_config.trans_queue_depth = 3;
    co5300_vendor_config_t vendor_config = {
        .init_cmds = lcd_init_cmds,
        .init_cmds_size = ARRAY_SIZE(lcd_init_cmds),
        .flags = { .use_qspi_interface = 1 },
    };
    ESP_ERROR_CHECK(esp_lcd_new_panel_io_spi((esp_lcd_spi_bus_handle_t)BSP_LCD_SPI_NUM, &io_config, &io_handle));
    const esp_lcd_panel_dev_config_t panel_config = {
        .reset_gpio_num = BSP_LCD_RST,
        .rgb_ele_order = LCD_RGB_ELEMENT_ORDER_RGB,
        .bits_per_pixel = BSP_LCD_BITS_PER_PIXEL,
        .vendor_config = &vendor_config,
    };
    ESP_ERROR_CHECK(esp_lcd_new_panel_co5300(io_handle, &panel_config, &panel_handle));
    esp_lcd_panel_reset(panel_handle);
    esp_lcd_panel_init(panel_handle);
    esp_lcd_panel_disp_on_off(panel_handle, true);   /* ← 已经开屏了 */

    if (ret_panel) { *ret_panel = panel_handle; }
    if (ret_io)    { *ret_io    = io_handle;    }
    return ESP_OK;
}
```

要点：
- 内部用 `ESP_ERROR_CHECK`，**失败直接 abort，不会返回错误码**，所以外层包不包 `ESP_RETURN_ON_ERROR` 都一样。
- `spi_bus_initialize` 在里面，**只能调一次**。
- **它已经把屏开起来了**（`disp_on_off(true)`），但没有设亮度 —— AMOLED 亮度是 CO5300 的 `0x51` 命令，
  必须再调 `bsp_display_brightness_init()`。**漏这一步的现象是「背光为 0，屏全黑」，极易误判成初始化失败。**

### 3.3 CO5300 初始化命令表（含 MADCTL，位置信息在这里）

```c
static const co5300_lcd_init_cmd_t lcd_init_cmds[] = {
    {0x11, (uint8_t[]){0x00}, 0, 600},          // Sleep out
    {0xFE, (uint8_t[]){0x20}, 1, 0},
    {0x19, (uint8_t[]){0x10}, 1, 0},
    {0x1C, (uint8_t[]){0xA0}, 1, 0},
    {0xFE, (uint8_t[]){0x00}, 1, 0},
    {0xC4, (uint8_t[]){0x80}, 1, 0},
    {0x3A, (uint8_t[]){0x55}, 1, 0},            // 16 bit/px = RGB565
    {0x35, (uint8_t[]){0x00}, 1, 0},            // TE off
    {0x53, (uint8_t[]){0x20}, 1, 0},            // 亮度控制（BCTRL）
    {0x51, (uint8_t[]){0xFF}, 1, 0},            // 亮度 255
    {0x63, (uint8_t[]){0xFF}, 1, 0},
    {0x2A, (uint8_t[]){0x00, 0x00, 0x01, 0xDF}, 4, 0},  // 列 0..479
    {0x2B, (uint8_t[]){0x00, 0x00, 0x01, 0xDF}, 4, 0},  // 行 0..479
    {0x36, (uint8_t[]){0xA0}, 1, 0},            // ⚠️ MADCTL = 0xA0 = MY|MV
    {0x29, (uint8_t[]){0x00}, 0, 600},          // Display on
};
```

🔴 **`0x36 = 0xA0` 是这次移植最容易踩的坑**：`MV` 位（行列交换）+ `MY` 位（行倒序）都被置起来了，
说明**这块玻璃是相对控制器原生方向转了 90° 贴的**。我们是 480×480 正方形 + GSP 直接 present、
不经过 LVGL adapter，所以：
- 字形不会拉歪（方屏转 90° 仍是方屏），但**文字方向可能转了 90° 或镜像**；
- 官方之所以在 `bsp_display_start()` 里给触摸配 `swap_xy=1, mirror_y=1`，就是在补偿这个 90°。

出现「画面转了 / 头像是镜像」时：**不要改 `main.json`**，先按 R3 的顺序调。

### 3.4 `bsp_touch_new()` —— 签名变了，默认 flags 必须自己给

```c
esp_err_t bsp_touch_new(const bsp_display_cfg_t *cfg, esp_lcd_touch_handle_t *ret_touch)
{
    assert(cfg != NULL);
    BSP_ERROR_CHECK_RETURN_ERR(bsp_i2c_init());        /* I2C 在这里初始化 */

    const esp_lcd_touch_config_t tp_cfg = {
        .x_max = BSP_LCD_H_RES,
        .y_max = BSP_LCD_V_RES,
        .rst_gpio_num = BSP_LCD_TOUCH_RST,             /* GPIO40 */
        .int_gpio_num = BSP_LCD_TOUCH_INT,             /* GPIO11 */
        .levels = { .reset = 0, .interrupt = 0 },
        .flags = {
            .swap_xy  = cfg->touch_flags.swap_xy,
            .mirror_x = cfg->touch_flags.mirror_x,
            .mirror_y = cfg->touch_flags.mirror_y,
        },
    };
    esp_lcd_panel_io_handle_t tp_io_handle = NULL;
    esp_lcd_panel_io_i2c_config_t tp_io_config = ESP_LCD_TOUCH_IO_I2C_CST9217_CONFIG();
    tp_io_config.scl_speed_hz = CONFIG_BSP_I2C_CLK_SPEED_HZ;
    ESP_RETURN_ON_ERROR(esp_lcd_new_panel_io_i2c(i2c_handle, &tp_io_config, &tp_io_handle), TAG, "");
    return esp_lcd_touch_new_i2c_cst9217(tp_io_handle, &tp_cfg, ret_touch);
}
```

要点：**`bsp_touch_new` 只看 `cfg->touch_flags`**，`rotation` / `lv_adapter_cfg` / `tear_avoid_mode`
它一个都不读。所以我们可以塞一个只填了 `touch_flags` 的残缺结构体，不必初始化 LVGL 相关字段。

官方默认（`bsp_display_start()` 里的那组）：**`swap_xy=1, mirror_x=0, mirror_y=1`**。
现役板上我们用的是 `false/false/false` —— **必须改，否则点击坐标全错位。**

### 3.5 音频：三条函数签名完全一致，ES7210 藏在 BSP 里

```c
esp_err_t bsp_audio_init(const i2s_std_config_t *i2s_config);   /* NULL → 默认 22050 duplex mono */
esp_codec_dev_handle_t bsp_audio_codec_speaker_init(void);      /* ES8311, pa_pin = GPIO46 */
esp_codec_dev_handle_t bsp_audio_codec_microphone_init(void);   /* ES7210, 0x80 */
```

关键实现细节（决定我们的调用顺序）：

```c
esp_codec_dev_handle_t bsp_audio_codec_speaker_init(void)
{
    ...
    if (i2s_data_if == NULL)                         /* ← 只在没初始化时才自己起 I2S */
    {
        BSP_ERROR_CHECK_RETURN_NULL(bsp_audio_init(NULL));
    }
    ...
    es8311_codec_cfg_t es8311_cfg = {
        .ctrl_if = i2c_ctrl_if,
        .gpio_if = gpio_if,
        .codec_mode = ESP_CODEC_DEV_WORK_MODE_DAC,
        .pa_pin = BSP_POWER_AMP_IO,                  /* GPIO46 */
        .pa_reverted = false,
        .master_mode = false,                        /* ES8311 是 I2S 从机 */
        .use_mclk = true,
        .digital_mic = false,
        .hw_gain = { .pa_voltage = 5.0, .codec_dac_voltage = 3.3 },
    };
    ...
}

esp_codec_dev_handle_t bsp_audio_codec_microphone_init(void)
{
    ...
    if (i2s_data_if == NULL)
    {
        BSP_ERROR_CHECK_RETURN_NULL(bsp_audio_init(NULL));   /* 同上 */
    }
    ...
    es7210_codec_cfg_t es7210_cfg = { .ctrl_if = i2c_ctrl_if };   /* 其余全 0 */
    ...
}
```

⇒ **我们的 `bsp_audio_init(&i2s_config)` 必须先跑**（现在就是这么写的，`audio_hardware_init()`
第 292 行），否则两个 codec_init 会各自用 22050 Hz 默认参数起一条 I2S，采样率就锁死了。
这一点现役代码已经正确，**移植时不要为了「省事」把三行调换顺序**。

### 3.6 亮度（必须显式调）

```c
esp_err_t bsp_display_brightness_init(void)
{
    bsp_display_brightness_set(100);
    return ESP_OK;
}

esp_err_t bsp_display_brightness_set(int brightness_percent)
{
    if (panel_handle == NULL) { return ESP_ERR_INVALID_STATE; }
    brightness = (uint8_t)(brightness_percent * 255 / 100);
    uint32_t lcd_cmd = 0x51;
    lcd_cmd <<= 8;
    lcd_cmd |= 0x02 << 24;
    uint8_t param = brightness;
    esp_lcd_panel_io_tx_param(io_handle, lcd_cmd, &param, 1);
    return ESP_OK;
}
```

它用的是 BSP 内部 static 的 `panel_handle` / `io_handle`，所以在 `bsp_display_new()` 之后调一定有效。
**顺带白捡一个功能**：以后想在 UI 里加「亮度调节」，直接调 `bsp_display_brightness_set(0..100)` 即可。

### 3.7 Kconfig 里没有 TE 选项

微雪 BSP 的 `Kconfig` 全文只有：`BSP_ERROR_CHECK`、`BSP_I2C_NUM/FAST_MODE/CLK_SPEED_HZ`、
`BSP_SPIFFS_*`、`BSP_SD_*`、`BSP_LCD_DPI_BUFFER_NUMS`、`BSP_I2S_NUM`。
**没有 `BSP_CO5300_ENABLE_TE`** ⇒ `sdkconfig.defaults` 里那几行必须删，C 代码里 `#if` 整块删。

---

## 4. API 差异对照（照表改，不要猜）

| 现役 `bsp/esp_mosaico.h` + `bsp/display.h` | 微雪 `bsp/esp32_s3_touch_amoled_2_16.h` + `bsp/display.h` | 处理 |
|---|---|---|
| `#include "bsp/esp_mosaico.h"` | `#include "bsp/esp32_s3_touch_amoled_2_16.h"` | 换头（微雪**没有** `bsp/esp-bsp.h`） |
| `bsp_touch_new` 声明在 `bsp/display.h` | 声明在 `bsp/touch.h` | 多 include 一个头 |
| `bsp_display_new(cfg, &panel)` | `bsp_display_new(cfg, &panel, &io)` | 三参数 |
| `bsp_display_get_panel_io()` | 无 | 用第 3 个出参 |
| `BSP_DISPLAY_DEFAULT_CONFIG()` | 无 | 手写 `{.max_transfer_sz = 480*480*2}` |
| `bsp_display_config_t.rotation` | 无此字段 | 删 |
| `BSP_LCD_TE` / `BSP_LCD_PIXEL_CLOCK_HZ` / `BSP_LCD_DATA_WIDTH` | 无 | 删掉整个 TE 分支 |
| `BSP_LCD_ROTATION_DEFAULT`（=`BSP_DISPLAY_ROTATE_0`） | `BSP_DISPLAY_ROTATE_0` | 改名（但我们根本不传 rotation） |
| `bsp_touch_new(bsp_display_rotation_t, &touch)` | `bsp_touch_new(const bsp_display_cfg_t *, &touch)` | 重建一个 `bsp_display_cfg_t` 只填 `touch_flags` |
| `BSP_TOUCH_BASE_SWAP_XY/MIRROR_X/MIRROR_Y` = false/false/false | 官方默认 **1/0/1** | 🔴 必须显式给 |
| `bsp_display_brightness_init()` 需不需要 | **需要**（我们不调 `bsp_display_start`） | 新增一行 |
| `BSP_AUDIO_I2S_MCLK` | `BSP_I2S_MCLK` | 改名 |
| `BSP_AUDIO_I2S_SCLK` | `BSP_I2S_SCLK` | 改名 |
| `BSP_AUDIO_I2S_LRCLK` | `BSP_I2S_LCLK` | 改名 |
| `BSP_AUDIO_I2S_SDOUT` | `BSP_I2S_DOUT` | 改名 |
| `BSP_AUDIO_I2S_DSIN` | `BSP_I2S_DSIN` | **同名** ✅ |
| `BSP_AUDIO_PA_CTRL` | `BSP_POWER_AMP_IO` | 改名（4 处） |
| `bsp_audio_init(const i2s_std_config_t *)` | 同签名 | ✅ 不改 |
| `bsp_audio_codec_speaker_init()` | 同签名 | ✅ 不改 |
| `bsp_audio_codec_microphone_init()` | 同签名（内部换 ES7210） | ✅ 不改 |
| `bsp_i2c_init()` | 同签名（`bsp_touch_new` 内部会调） | ✅ 不改 |
| `BSP_LCD_H_RES` / `BSP_LCD_V_RES` | 480 / 480 | ✅ 不改 |

---

## 5. 逐文件改动清单

### 5.1 `main/idf_component.yml`

删掉现役 BSP，换成微雪。**注意两者的 `bsp/*.h` 不能共存**（都定义 `bsp_display_new` 等）。

```yaml
# 删
#   esp-mosaico-bsp:
#     version: "*"
#     override_path: "../../../submodule/esp-mosaico-bsp/components/esp-mosaico-bsp"
# 加
  waveshare/esp32_s3_touch_amoled_2_16: "^2.0.1"
```

依赖兼容性（已核对）：
- 微雪 BSP 依赖 `esp_lcd_co5300: "*"`，我们 `managed_components` 里已有 **2.2.0**，
  且 `co5300_lcd_init_cmd_t` / `CO5300_PANEL_BUS_QSPI_CONFIG` / `.use_qspi_interface` 全部存在 ⇒ 复用成功。
- 微雪 BSP 依赖 `waveshare/esp_lcd_touch_cst9217`（我们有的是 `espressif/esp_lcd_touch_cst9220`，
  **不是同一个组件**）⇒ 会新拉一个。
- 微雪 BSP 依赖 `espressif/esp_lvgl_adapter: ~0.6`，我们已钉 `==0.6.2` ✅
- 微雪 BSP 依赖 `lvgl/lvgl: >=8,<10`，我们已钉 `==9.5.0` ✅
- 微雪 BSP 要求 `idf: >=5.5`，我们是 6.2 master ✅

**如果以后要保留双板（推荐，见 §9）**，用 component manager 的 `rules`。
⚠️ **2026-12-02 勘误**：本节初版把 `rules:` 写成了 `version:` 的同级标量兄弟，那是**非法 YAML**
（标量后面不能再挂 key），照抄会解析失败。正确写法是把 `version` 也降成子键：

```yaml
  esp-mosaico-bsp:
    version: "*"
    override_path: "../../../submodule/esp-mosaico-bsp/components/esp-mosaico-bsp"
    rules:
      - if: "target == esp32s31"
  waveshare/esp32_s3_touch_amoled_2_16:
    version: "^2.0.1"
    rules:
      - if: "target == esp32s3"
```

⚠️ **但阶段一（现在）根本不要写 `rules`**，两个理由：
1. 现在只跑 S3，双板是 §9 的阶段二才做的事，提前上 conditional dependency 只会多一个失败点；
2. `esp32s31` 是 Espressif 的**非标准 target**，component manager 的 `target` 变量认不认它**没验证过**。
   认不出时 `rules` 会静默不匹配 → 依赖直接消失 → 现象是"明明写了却编不过"，比不用更难查。

⇒ 阶段一就是**删掉 `esp-mosaico-bsp`、加一行微雪 BSP** 的一刀切。等 S3 跑通、真要双板了再上 `rules`。

### 5.2 构建配置：**不要动 `sdkconfig.defaults`，新建一个 S3 专用文件**

关键发现：本项目 `CMakeLists.txt` 里写死了
`set(SDKCONFIG_DEFAULTS "sdkconfig.defaults;sdkconfig.application.defaults")`，
而**这一版 ESP-IDF 并不会自动加载 `sdkconfig.defaults.<target>`**
（`tools/cmake/project.cmake` 里只按 `SDKCONFIG_DEFAULTS` 列表逐个加载，没有 target 后缀逻辑）。

所以最干净的做法的**零改动**：

新建 `sdkconfig.s3.defaults`：

```
# 微雪 ESP32-S3-Touch-AMOLED-2.16 专用覆盖项
CONFIG_IDF_TARGET="esp32s3"

# ESP32-S3R8 = 8 MB 八线(OPI) PSRAM @80 MHz（S31 那行 250M 在 S3 上不存在，会被忽略）
CONFIG_SPIRAM_MODE_OCT=y
CONFIG_SPIRAM_SPEED_80M=y

# S3 只有 USB Full-Speed，Iris 的 USB 通道在 S3 上未验证 → 先关，只留 TCP
# CONFIG_ESP_IRIS_TRANSPORT_USB is not set
CONFIG_ESP_IRIS_TRANSPORT_TCP=y
```

编译时把它插进列表：

```powershell
idf.py -B build_s3 -D IDF_TARGET=esp32s3 `
  -D SDKCONFIG_DEFAULTS="sdkconfig.defaults;sdkconfig.s3.defaults;sdkconfig.application.defaults" `
  build
```

**为什么 `-D` 能压过 `CMakeLists.txt` 里那句 `set()`（2026-12-02 逐行核实）**

Jack 提过这个疑问，是有道理的坑，但这里安全，因为那句 `set()` 是**带守卫**的：

```cmake
# projects/mosaico_interp/CMakeLists.txt:7-12
if(NOT SDKCONFIG)
    set(SDKCONFIG "${CMAKE_BINARY_DIR}/sdkconfig")
endif()
if(NOT SDKCONFIG_DEFAULTS)                      # ← 守卫
    set(SDKCONFIG_DEFAULTS "sdkconfig.defaults;sdkconfig.application.defaults")
endif()
```

`-D NAME=V` 建的是 **cache 变量**，在执行 CMakeLists 时已经存在 ⇒ `if(NOT SDKCONFIG_DEFAULTS)` 为假
⇒ 那句 `set()` **根本不执行** ⇒ 到了 `project()` 里，`tools/cmake/project.cmake:828` 的
`if(SDKCONFIG_DEFAULTS)` 读到的就是我们传的值。

> 如果哪天有人把守卫去掉（改成无条件的 `set()`），CMake 的普通变量会**遮蔽** cache 变量，
> 于是 `-D` 静默失效 —— 现象正是"配了却没生效"。所以这条**必须运行时验一次**，不能只靠推理。

🔴 **G0 第一件事就是验这个**（Jack 提的验证方法，正确且成本极低）：

```powershell
# reconfigure 之后回查真正生效的配置，而不是看 sdkconfig.s3.defaults 写没写对
findstr /C:"CONFIG_IDF_TARGET " build_s3\config\sdkconfig.h
# 期望：#define CONFIG_IDF_TARGET "esp32s3"
findstr /C:"CONFIG_SPIRAM_MODE_OCT" build_s3\config\sdkconfig.h
# 期望：#define CONFIG_SPIRAM_MODE_OCT 1
```

看不到这两行就说明 S3 的 defaults 没被加载，**停下来查，别接着编**。

🔴 **cmd 里的分号陷阱**：`;` 在 cmd 中是命令分隔符，`-D SDKCONFIG_DEFAULTS=a;b` 不加引号会被截断成
`a` 加一条 `b` 命令。**必须整体加引号**（PowerShell 同样建议加，避免 `;` 被当语句分隔）。

好处：**S31 的日常构建一个字节都不变**，随时可以切回去；两个 `build/` 目录互不干扰。
（12-01 版建议「原地改 `sdkconfig.defaults` + `rm -rf build`」，那样一做，S31 就编不了，
要同时维护两块板会成为地狱。）

### 5.3 `components/app_display/app_display.c`（整文件替换）

```c
// SPDX-License-Identifier: Apache-2.0

#include "app_display.h"

#include "bsp/esp32_s3_touch_amoled_2_16.h"   /* 引脚宏 + bsp_display_cfg_t */
#include "bsp/touch.h"                        /* bsp_touch_new 在这里声明 */
#include "esp_check.h"
#include "esp_log.h"
#include "sdkconfig.h"

static const char *TAG = "gsp_board";

static esp_err_t board_display_init(esp_display_present_target_config_t *out_target)
{
    ESP_RETURN_ON_FALSE(out_target != NULL, ESP_ERR_INVALID_ARG, TAG,
                        "present target is null");

    /* 微雪 bsp_display_config_t 只有一个字段；内部用 ESP_ERROR_CHECK，失败会直接 abort */
    const bsp_display_config_t config = {
        .max_transfer_sz = BSP_LCD_H_RES * BSP_LCD_V_RES * 2,
    };
    esp_lcd_panel_handle_t panel = NULL;
    esp_lcd_panel_io_handle_t io = NULL;
    ESP_RETURN_ON_ERROR(bsp_display_new(&config, &panel, &io), TAG,
                        "initialize CO5300");
    ESP_RETURN_ON_FALSE(panel != NULL && io != NULL, ESP_ERR_INVALID_STATE, TAG,
                        "panel/io missing");

    /* 我们不走 bsp_display_start()，AMOLED 的 0x51 亮度必须自己点，否则屏全黑 */
    ESP_RETURN_ON_ERROR(bsp_display_brightness_init(), TAG, "brightness init");

    *out_target = (esp_display_present_target_config_t) {
        .hw = {
            .panel = panel,
            .io = io,
            .panel_type = ESP_DISPLAY_PRESENT_PANEL_IO,
            .input_pixel_format = ESP_DISPLAY_PRESENT_PIXEL_FORMAT_RGB565,
            .rotation = ESP_DISPLAY_PRESENT_ROTATE_0,
            .swap_bytes = true,
            /* 微雪 2.16 没有 TE 引脚，te_enabled 保持 false */
        },
        .fb = {
            .mode = ESP_DISPLAY_PRESENT_MODE_AUTO,
        },
    };
    ESP_LOGI(TAG, "GSP present target %dx%d RGB565 TE=off (waveshare 2.16)",
             BSP_LCD_H_RES, BSP_LCD_V_RES);
    return ESP_OK;
}

static esp_err_t board_touch_init(esp_lcd_touch_handle_t *out_touch)
{
    ESP_RETURN_ON_FALSE(out_touch != NULL, ESP_ERR_INVALID_ARG, TAG,
                        "touch output is null");

    /* bsp_touch_new 只读 cfg->touch_flags，其余字段不读，所以只填这一项。
     * 1/0/1 是微雪官方 bsp_display_start() 的默认值 —— 对应 CO5300 init 里
     * MADCTL=0xA0（MY|MV，玻璃转了 90°）的补偿；现役板是 0/0/0，务必别抄错。 */
    bsp_display_cfg_t cfg = { 0 };
    cfg.touch_flags.swap_xy  = 1;
    cfg.touch_flags.mirror_x = 0;
    cfg.touch_flags.mirror_y = 1;

    const esp_err_t err = bsp_touch_new(&cfg, out_touch);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "touch unavailable (%s); continuing without it",
                 esp_err_to_name(err));
        *out_touch = NULL;
        return ESP_OK;
    }
    return ESP_OK;
}

esp_err_t app_display_init(esp_gsp_esp_lcd_config_t *out_config)
{
    ESP_RETURN_ON_FALSE(out_config != NULL, ESP_ERR_INVALID_ARG, TAG, "output is null");
    esp_gsp_esp_lcd_config_t config = ESP_GSP_ESP_LCD_CONFIG_INIT();
    /* CO5300 QSPI requires both the X origin and width in multiples of 4 pixels.
     * GSP defaults to no expansion; the BSP rounder only covers LVGL. */
    config.render_alignment = (esp_display_present_render_alignment_t) {
        .x_pixels = 4,
        .width_pixels = 4,
    };
    ESP_RETURN_ON_ERROR(board_display_init(&config.display), TAG, "display initialization");
    ESP_RETURN_ON_ERROR(board_touch_init(&config.touch), TAG, "touch initialization");
    /* 明确用轮询，不用 AUTO。
     * 2026-12-02 实机：AUTO 下屏上所有点击都没反应。这块 BSP 的触摸没有引出
     * INT 线给 GSP 用，AUTO 很可能是按"有中断"去配的，于是永远等不到唤醒。
     * 轮询模式是 M1 时代手工读触摸用的同一套 esp_lcd_touch_read_data()，
     * 那条路当时是通的，所以这里直接钉死轮询。 */
    config.touch_input_mode = ESP_GSP_TOUCH_INPUT_POLLING;
    *out_config = config;
    return ESP_OK;
}
```

`render_alignment = {4,4}` **保留**：CO5300 QSPI 对 X 起点和宽度有 4 像素对齐要求，跟板子无关，是 IC 特性。

### 5.4 `components/app_audio/app_audio.c`（3 处替换 + 1 处改名）

```diff
-#include "bsp/esp_mosaico.h"
+#include "bsp/esp32_s3_touch_amoled_2_16.h"
```

```diff
         .gpio_cfg = {
-            .mclk = BSP_AUDIO_I2S_MCLK,
-            .bclk = BSP_AUDIO_I2S_SCLK,
-            .ws = BSP_AUDIO_I2S_LRCLK,
-            .dout = BSP_AUDIO_I2S_SDOUT,
-            .din = BSP_AUDIO_I2S_DSIN,
+            .mclk = BSP_I2S_MCLK,
+            .bclk = BSP_I2S_SCLK,
+            .ws   = BSP_I2S_LCLK,
+            .dout = BSP_I2S_DOUT,
+            .din  = BSP_I2S_DSIN,
         },
```

```diff
-    ESP_LOGI(TAG, "pa level after codec open: %d", gpio_get_level(BSP_AUDIO_PA_CTRL));
-    gpio_set_direction(BSP_AUDIO_PA_CTRL, GPIO_MODE_OUTPUT);
-    gpio_set_level(BSP_AUDIO_PA_CTRL, 1);
-    ESP_LOGI(TAG, "pa level forced: %d", gpio_get_level(BSP_AUDIO_PA_CTRL));
+    ESP_LOGI(TAG, "pa level after codec open: %d", gpio_get_level(BSP_POWER_AMP_IO));
+    gpio_set_direction(BSP_POWER_AMP_IO, GPIO_MODE_OUTPUT);
+    gpio_set_level(BSP_POWER_AMP_IO, 1);
+    ESP_LOGI(TAG, "pa level forced: %d", gpio_get_level(BSP_POWER_AMP_IO));
```

`log_codec_state()` 里（第 425–426 行）的 `BSP_AUDIO_PA_CTRL` 同样改名。
共 **1 个 include + 5 个宏 + 4 处 PA**。

⚠️ **`channels` 保持 2**（`app_audio.h` 的默认值）。注释里写的是「ES8311 从机按立体声帧解析」，
在微雪板上还有第二个理由：ES7210 默认选 MIC1|MIC2 两路 → 普通 I2S 双声道，正好对齐。

### 5.5 `partitions.csv` —— 不用改

现在 `main_app 4 MB @0x210000` + `ui_apps 9 MB @0x600000`，末尾到 0xF00000 = 15.0 MB < 16 MB ✅
注意：微雪 BSP 的 `bsp_spiffs_mount()` 需要 label 为 `storage` 的分区，**我们不调它就不用建**。

### 5.6 其它文件：一个字都不改

`app_ui/ui/main.json`（480×480 绝对坐标，同款屏）、`app_transport`、`app_session`、`app_opus`、
`app_network`、`app_config`、`app_ui/*.c`、`relay/` 服务端 —— **全部零改动**。
全项目只有 `app_display.c` / `app_audio.c` 两个文件 `#include "bsp/..."`（已 `grep` 确认）。

---

## 6. 风险清单（按严重程度，含已验证结论）

### 🟡 R1：ES7210 的通道形态 —— **已查源码，风险大幅下降**

12-01 版判断为 🔴「4 通道 TDM 与 mono Philips 冲突」，实际不是：

```c
/* esp_codec_dev/device/es7210/es7210.c */
#define ENABLE_TDM_MAX_NUM 3
static bool es7210_is_tdm_mode(...) { return (mic_num >= ENABLE_TDM_MAX_NUM); }
...
codec->mic_select = (es7210_input_mics_t) codec_cfg->mic_selected;
if (codec->mic_select == 0) {
    codec->mic_select = ES7210_INPUT_MIC1 | ES7210_INPUT_MIC2;   /* 默认两麦 */
}
```

微雪 BSP 传的是 `{.ctrl_if = i2c_ctrl_if}` ⇒ `mic_selected = 0` ⇒ 默认两麦 ⇒ **不进 TDM**，
走普通 I2S，且 `es7210_config_fmt(codec, ES_I2S_NORMAL)` 写死 I2S 格式。**与我们的 stereo 配置天然对齐。**

剩下的真实风险只有两个，都很轻：

1. **左右声道哪一路是哪颗麦**。ES7210 是双数字麦，MIC1/MIC2 通常落在 L/R 两声道。
   现有下行混音逻辑在「读 I2S → 下混 → 入队」，若只取到静音那一路，表现为「录到全是 0」。
   → 处理：先 `esp_codec_dev_read` 双声道各打一眼峰值，选大的那路（或直接平均）。
2. **增益/供电**：数字麦靠 ES7210 的 `MIC12_POWER_REG4B` 供电，BSP 打开时已写 0xff。
   若录到极低电平，先 `esp_codec_dev_set_in_gain()` 往上加，别急着改硬件。

**退路**（真出问题才用）：把 `mic_selected` 显式设成 4 麦 → 进 TDM → 改 `i2s_tdm` 模式取 slot0。
MCLK 需 256×16000 = 4.096 MHz，我们的 `I2S_MCLK_MULTIPLE_256` 天然满足。

### 🟡 R2：CPU/PSRAM 余量（Opus 编码）

S31 是 320 MHz RISC-V，S3 是 240 MHz LX7；PSRAM 从 250 MHz 掉到 80 MHz（八线）。
而 Opus 编码实测吃 ~13 KB 栈，且**栈必须放 PSRAM**（放内部 RAM 会把 `bsp_audio_init` 挤成
`ESP_ERR_NO_MEM`，症状是「协议通、`caps.opus:true`、上行 0 帧」——PITFALLS §19）。

**退路（按顺序试，每步都实测再进下一步）**：
1. `OPUS_SET_COMPLEXITY` 1 → 0
2. 帧长 40 ms → 60 ms
3. 码率 24 kbps → 16 kbps
4. 都不行 → 上行退回裸 PCM 32 KB/s（`caps.opus=false`，现成开关）

**判定方法**：沿用现有「连续 20 帧超 20 ms 就永久退回 PCM」护栏，在 S3 上跑 10 分钟真人对话，
看 `up=` 帧数是否跟得上、`bad=` 是否恒 0、有没有触发退化日志。

### 🟡 R3：`MADCTL = 0xA0` 带来的画面方向

见 §3.3。**排查顺序**（一次只改一项，改完拍照对比）：

1. GSP target 的 `.rotation`：`ROTATE_0` → `ROTATE_90`/`270`/`180`（方屏，四选一）
2. 若只有镜像（字是反的）：`esp_lcd_panel_mirror(panel, true/false, true/false)`
3. 若行列互换：`esp_lcd_panel_swap_xy(panel, true)`
4. 触摸跟着一起翻：`touch_flags` 的 `swap_xy/mirror_x/mirror_y` 三种组合里挑一个对的

**不要动 `main.json`** —— 那是版面，不是方向。

### 🟡 R4：ESP-Iris 在 S3 上的可用性（最大的工期风险）

我们所有设备操作（装机、看日志、OTA）都走 `python mosaico.py iris ...`，不走 `idf.py flash`。
Iris 的 USB 通道是为 S31（USB High-Speed + TinyUSB）写的，S3 只有 Full-Speed。

**已核实的有利事实**：`esp_mosaico_gsp_iris` / `esp_mosaico_app_recovery` / `mosaico_idf_project.cmake`
里**没有任何 `esp32s31` / `riscv` / `xtensa` 的硬编码**，理论上可编。
**未核实**：USB 枚举与吞吐能不能撑住日志/镜像传输。

**处理**：
- G0 阶段就打开 `CONFIG_ESP_IRIS_TRANSPORT_USB=n` + `TCP=y`，先保证能编过；
- 首次烧写**例外允许 `idf.py -p COM<n> flash`**（S3 上 `mosaico.py recover` 大概率无效）；
- 这条例外要写进 `AGENTS.md`，否则后面的人会以为规则被破；
- 若 G0 发现 Iris 组件在 S3 上根本编不过，退路是「日志走 UART 控制台 + OTA 走 `idf.py`」，
  但那要改 `main.c` 的日志与 OTA 路径 —— **这是整个移植唯一可能撞墙的地方，所以放第一天验证**。

### 🟢 R5：AXP2101 是否需要显式上电

`esp32_s3_touch_amoled_2_16.c` 全文 **0 处** `axp`/`pmu` 引用 ⇒ BSP 假定 PMU 上电默认轨已够用
（屏幕 + codec 都是默认常开轨）。12-01 版「不给电 codec 就没声」是推测，**没有源码支撑**。

**若真出现「屏黑且亮度命令无效」或「喇叭无声但 PA 已拉高」**：加一个 AXP2101 初始化
（I2C 0x34，开 ALDO1/2/3、DLDO1、BLDO），参考已缓存示例 `Claw/.tmp/wsbsp/wsbsp216/port_axp2101.cpp`。
**不要提前写**，避免自找麻烦。

### 🟢 R6：编译期前置（可以现在就干）

- 🔴 **S3 的 Xtensa 工具链没装**。`C:\espm\tools\` 下只有 `riscv32-esp-elf`（S31 用），
  没有 `xtensa-esp-elf`。G0 第一步就是装它：`idf_tools.py install --targets=esp32s3`。
- ✅ **网络已复测通**（2026-12-02）：`components.espressif.com` → 200（能拉到
  `waveshare/esp_lcd_touch_cst9217` 2.0.0 元数据），`dl.espressif.com` → 302（可下载工具链）。
  12-01 记的「403」现在不复现。仍保留离线兜底：`Claw/.tmp/wsbsp/wsbsp216/` 里有微雪 BSP 全量源码，
  Apache-2.0，可直接当本地组件拷进 `components/`。
- ✅ `esp-gsp 1.5.1` 的 `prebuilt/` 下有 **`esp32s3`** 目录（还有 s31/c3/c5/c6/p4）⇒ GSP 编译器可用。

---

## 7. 分阶段验证闸门（每关不过就停，不要跳）

| 闸门 | 做什么 | 通过标准 | 预估 |
|---|---|---|---|
| **G0 编译** | 装 xtensa 工具链；只加 `sdkconfig.s3.defaults` + 换 `idf_component.yml`，**不碰 C 代码** | `mosaico_interp.bin` 能 link；`esp-gsp(esp32s3)` / `esp_mosaico_gsp_iris` / `esp_mosaico_app_recovery` / `libopus` 全过；Iris 关 USB 后无报错 | 0.5 d |
| **G1 点屏** | 改完 `app_display.c`，烧写 | 480×480 出画面、无花屏/无偏移；**方向正确**；点击位置对得上 | 0.5–1 d |
| **G2 出声** | 改完 `app_audio.c` 宏，播一段中继 TTS | 喇叭有正常语音；`first=` 与 S31 版同量级（≈1.0 s） | 0.5 d |
| **G3 录音** | 验证 R1 | 双声道各打峰值，至少一路是清晰人声；`caps.opus` 上行帧数正常 | 0.5–1 d |
| **G4 端到端** | 走中继（`tools/set_relay.py` 选预设） | 中⇄英 / 中⇄日 / 中⇄韩 / 中⇄法西波 全通；连续 10 min 无 Opus 退化、无重启、无爆音 | 1 d |
| **G5 长稳** | 挂外实测半天 | 30 min 连续对话 + 反复插拔 USB 不崩；亮度/温度正常 | 0.5 d |

合计 **3.5–4.5 个工作日**（不含等板）。G0 是唯一的可行性闸门：Iris 若编不过，整条路线要重新评估。

---

## 8. 编译与烧写命令

🔴 **只能在 Windows 原生 shell（cmd / PowerShell）里跑，IDF 拒绝 MSYS/Git Bash**
（报 `ERROR: MSys/Mingw is not supported`）。这是本项目的老坑，见 PITFALLS。

```powershell
# 0) 环境
$env:IDF_TOOLS_PATH = "C:\espm"
$env:IDF_PATH       = "C:\Users\38228\WorkBuddy\Claw\esp-idf-mosaico"
$py = "C:\espm\python_env\idf6.2_py3.11_env\Scripts\python.exe"

# 1) 只装一次：S3 的 Xtensa 工具链（riscv32 那套对 S3 无效）
& $py "$env:IDF_PATH\tools\idf_tools.py" install --targets=esp32s3

# 2) 进工程
cd C:\Users\38228\WorkBuddy\Claw\esp-mosaico-vibe\projects\mosaico_interp

# 3) 配置 + 编译（独立 build_s3，绝不动 S31 的 build/）
idf.py -B build_s3 -D IDF_TARGET=esp32s3 `
  -D SDKCONFIG_DEFAULTS="sdkconfig.defaults;sdkconfig.s3.defaults;sdkconfig.application.defaults" `
  reconfigure
idf.py -B build_s3 build

# 4) 烧写（首次允许直接用 idf.py，理由见 R4）
idf.py -B build_s3 -p COM<n> -b 921600 flash
```

> ⚠️ 日常更新仍走 `mosaico.py iris system-update`，不要养成 `idf.py flash` 的习惯——那会绕过
> 兼容性校验（ELF SHA-256 / OTA 回滚）。这里的例外只限 S3 移植期。

**烧写前确认分区表进设备**：`partitions.csv` 未变，但 `ui_apps 9 MB` 分区必须刷进去，
否则 CJK 字库找不到、字幕退化成方块。

> 提示：S3 的 UART 烧写口通常同时是 USB-Serial-JTAG（`303A:1001`）。若 `idf.py` 找不到串口，
> 试 `esptool -c esp32s3 -p COM<n> chip-id` 确认连通；S3 的 ROM 下载模式是**按住 BOOT 再插线**。

---

## 9. 双平台长期共存（建议：先单体，后抽象）

**阶段一（就是本方案）**：一次性替换，先把 S3 跑通。理由：现在抽接口，等于拿还没验证的
S3 行为去定义抽象，大概率抽错；而 S31 是现役出货基线，不能拿来当试验田。

**阶段二（G4 全绿之后，可选）**：抽一个 `components/board_hal/`，把两块板的差异收敛到一处：

```
components/board_hal/
  include/board_hal.h      // board_display_init(), board_touch_init(), board_audio_pins 宏
  board_hal_s31.c
  board_hal_s3.c
  CMakeLists.txt           // 按 CONFIG_IDF_TARGET 选源文件
```

收益：
- `app_display.c` / `app_audio.c` 变成真正的平台无关代码（回到「业务代码零改动」的理想状态）；
- 新增第三块板（比如 S3 无触摸版、P4 版）只加一个 `board_hal_xxx.c`；
- 代价：多一层间接，加约 150 行。

**不建议**用 `#if CONFIG_IDF_TARGET_XXX` 撒在业务代码里 —— 半年后没人敢改。

---

## 10. 不要动的东西（改了就是白干）

| 路径 | 原因 |
|---|---|
| `components/app_ui/ui/main.json` | 480×480 绝对坐标，同款屏，**不用改**（方向问题走 R3） |
| `components/app_transport/` | 帧协议 v1（`magic 0x4D / ver 1 / type 0x01..0x11`），与硬件无关 |
| `components/app_session/` | 会话状态机 + pair 表，与硬件无关 |
| `components/app_opus/` | Opus 封装，S3 同样支持 `xTaskCreateWithCaps(MALLOC_CAP_SPIRAM)` |
| `components/app_network/` | WiFi/重连，与硬件无关 |
| `relay/` 服务端 | 中继不知道对面是 S31 还是 S3 |
| `sdkconfig.defaults` / `build/` | S31 的基线，动了就回不去 |

---

## 11. 参考资源

| 内容 | 地址 |
|---|---|
| 官方文档（完整引脚表） | https://docs.waveshare.net/ESP32-S3-Touch-AMOLED-2.16/ |
| 官方 BSP 源码（Apache-2.0） | `github.com/waveshareteam/Waveshare-ESP32-components` → `bsp/esp32_s3_touch_amoled_2_16/` |
| 官方示例工程 | `github.com/waveshareteam/ESP32-S3-Touch-AMOLED-2.16`（含 ES7210/ES8311/AXP2101/LVGL demo） |
| 社区移植参考 | `github.com/mediacutlet/pocket-tank` → `docs/board-amoled-2.16.md`（含实测电池/触摸 errata） |
| 社区移植参考 | `github.com/Ig0tU/mWisp` → `docs/hardware/waveshare_esp32_s3_touch_amoled_2_16.md`（各芯片 I2C 地址） |
| 本地缓存（2026-12-01 抓取） | `Claw/.tmp/wsbsp/wsbsp216/`：引脚头、`.c`、`idf_component.yml`、`display.h`、`Kconfig`、`CMakeLists.txt`、`es7210.cpp`、`port_axp2101.cpp`、`LICENSE.txt` |
| 本仓库踩坑记录 | [`PITFALLS.md`](PITFALLS.md)（§16 烧写 / §18 GSP bind / §19 Opus 栈） |

**网络兜底**：`raw.githubusercontent.com` 在本机不通，取单文件要用
`api.github.com/repos/waveshareteam/Waveshare-ESP32-components/contents/<path>?ref=master`
配 `Accept: application/vnd.github.raw`。

---

## 12. 验收定义

给老板看的标准：

- [ ] 一块 ¥190 的微雪板，烧我们的固件，**8 对语言 / 14 个方向全部可用**
- [ ] 字幕三行正常显示，中日韩英法西波兰语都不出现方块（`ui_apps` 字库完整）
- [ ] 端到端延迟 `first=` 与 S31 版差距 ≤ 300 ms
- [ ] 连续 30 分钟真人对话：无 Opus 降级、无重启、无爆音、无花屏
- [ ] 触摸点击位置准确（四个角都能点中）
- [ ] 一块板从「刚拆封」到「能双向同传」的操作步骤，写成一页纸（含烧写命令）

**这六条全绿才算完成，缺一条都不算。**
