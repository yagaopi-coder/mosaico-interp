# 移植到微雪 ESP32-S3-Touch-AMOLED-2.16 —— 执行方案

> 状态：**方案稿，板未到货，尚未开始移植**
> 编写：Rock／2026-12-01
> 适用：想用 `¥170–195` 的微雪 S3 板替代 `US$59` 的 ESP-Mosaico 套件，跑同一套同传固件

---

## 0. 一句话结论

**可行，而且比预想便宜得多。** 原因是这块微雪板用的是**同一颗屏驱动 IC（CO5300 QSPI 480×480）**，
所以 `components/app_ui/ui/main.json`（298 行全绝对坐标）**一个字都不用改**，字幕体验不退化。

真正要动的只有 **4 个文件、约 60 行**：

| 文件 | 改动 |
|---|---|
| `main/idf_component.yml` | 换 BSP 依赖（`esp-mosaico-bsp` → `waveshare/esp32_s3_touch_amoled_2_16`） |
| `sdkconfig.defaults` | 换 target、PSRAM 参数、关 TE |
| `components/app_display/app_display.c` | `bsp_display_new` 三参数 / 拿 io / touch 签名 / 去 TE 分支 |
| `components/app_audio/app_audio.c` | 6 个宏改名 |

**全项目只有这两个文件 `#include "bsp/..."`**（已核实），`main/` 一行都不碰 BSP。
业务代码 `app_transport` / `app_session` / `app_opus` / `app_network` / `app_config` / `app_ui` **零改动**。

---

## 1. 目标硬件

微雪 **ESP32-S3-Touch-AMOLED-2.16**（SKU 33969，带电池版 33970）

| 项 | 规格 | 和我们现役 S31-Mosaico 比 |
|---|---|---|
| 主控 | ESP32-S3R8，双核 LX7 @240 MHz | S31：双核 RISC-V @320 MHz |
| PSRAM | 8 MB **OPI** 80 MHz | S31：16 MB @250 MHz |
| Flash | 16 MB NOR | S31：16 MB NOR + 128 MB NAND |
| 屏 | 2.16" AMOLED **480×480，CO5300，QSPI** | **同款 IC、同分辨率** ✅ |
| 触摸 | CST9217 / CST9220（I2C，0x5A） | BSP 自带 |
| 音频放 | ES8311 | 同 ES8311 |
| 音频录 | **ES7210**（双数字麦 ADC，TDM） | ES8311 单麦 ⚠️ 差异点 |
| 功放使能 | GPIO46 | GPIO45 |
| PMU | **AXP2101**（不给电 codec 就没声） | 无 PMU ⚠️ 新增 |
| 其它 | QMI8658 IMU / PCF85063 RTC / TF 卡 / AXP2101 电池管理 | 有 IMU/NAND/马达/磁力计/模块口 |

价格：微雪官网/天猫 ¥169–195（含电池约 +¥20），海外 US$29.99。**常备现货**。

---

## 2. 引脚对照表（来源：微雪官方 BSP 头文件，权威）

> 出处：`github.com/waveshareteam/Waveshare-ESP32-components` → `bsp/esp32_s3_touch_amoled_2_16/include/bsp/esp32_s3_touch_amoled_2_16.h`，Apache-2.0。
> 第 3 节引用了它的关键片段，其余以该文件为准。

| 信号 | 微雪 2.16 | 我们 S31 板 | 备注 |
|---|---|---|---|
| LCD CS | **GPIO12** | GPIO50 | |
| LCD PCLK（QSPI 时钟） | **GPIO38** | GPIO44 | |
| LCD DATA0..3 | **GPIO4 / 5 / 6 / 7** | 36 / 51 / 35 / 9 | |
| LCD RST | **GPIO39** | GPIO42 | |
| LCD TE | **无** | GPIO43 | ⚠️ 微雪没有 TE 脚，必须关掉撕裂同步 |
| LCD 背光 | NC（AMOLED 自发光） | NC | 亮度走 CO5300 命令 |
| 触摸 INT / RST | **GPIO11 / GPIO40** | GPIO6 / NC | |
| I2C SCL / SDA | **GPIO14 / GPIO15** | GPIO0 / GPIO1 | 触摸/PMU/IMU/RTC/双 codec 共享 |
| I2S MCLK | **GPIO42** | GPIO54 | |
| I2S BCLK | **GPIO9** | GPIO37 | |
| I2S LRCK | **GPIO45** | GPIO49 | |
| I2S DOUT（S3→ES8311） | **GPIO8** | GPIO52 | 播放 |
| I2S DIN（ES7210→S3） | **GPIO10** | GPIO40 | 录音 |
| 功放 PA | **GPIO46** | GPIO45 | |
| SD | CMD1 / CLK2 / D0 3（1-line SDMMC） | — | 可选 |

---

## 3. 官方 BSP 关键源码（照抄即可，别自己推）

微雪官方 BSP 的 API 和我们的**高度同构**——这是这次移植便宜的根本原因。

### 3.1 引脚宏

```c
#define BSP_I2C_SCL           (GPIO_NUM_14)
#define BSP_I2C_SDA           (GPIO_NUM_15)
#define BSP_I2S_SCLK          (GPIO_NUM_9)
#define BSP_I2S_MCLK          (GPIO_NUM_42)
#define BSP_I2S_LCLK          (GPIO_NUM_45)
#define BSP_I2S_DOUT          (GPIO_NUM_8)
#define BSP_I2S_DSIN          (GPIO_NUM_10)
#define BSP_POWER_AMP_IO      (GPIO_NUM_46)
#define BSP_LCD_CS            (GPIO_NUM_12)
#define BSP_LCD_PCLK          (GPIO_NUM_38)
#define BSP_LCD_DATA0         (GPIO_NUM_4)
#define BSP_LCD_DATA1         (GPIO_NUM_5)
#define BSP_LCD_DATA2         (GPIO_NUM_6)
#define BSP_LCD_DATA3         (GPIO_NUM_7)
#define BSP_LCD_BACKLIGHT     (GPIO_NUM_NC)
#define BSP_LCD_RST           (GPIO_NUM_39)
#define BSP_LCD_TOUCH_RST     (GPIO_NUM_40)
#define BSP_LCD_TOUCH_INT     (GPIO_NUM_11)
```

### 3.2 双 codec 初始化（ES8311 放 + ES7210 录）

**关键结论：我们的 `app_audio.c` 已经在调用 `bsp_audio_codec_speaker_init()` 和
`bsp_audio_codec_microphone_init()`，而微雪 BSP 提供同名同签名的函数。**
也就是说「换麦克风芯片」这件事我们**一行都不用改**——它在 BSP 内部完成。

```c
/* 微雪 BSP 原文（节选） */
esp_codec_dev_handle_t bsp_audio_codec_speaker_init(void)
{
    ...
    audio_codec_i2c_cfg_t i2c_cfg = {
        .port = BSP_I2C_NUM,
        .addr = ES8311_CODEC_DEFAULT_ADDR,
        .bus_handle = i2c_handle,
    };
    ...
    es8311_codec_cfg_t es8311_cfg = {
        .ctrl_if = i2c_ctrl_if,
        .gpio_if = gpio_if,
        .codec_mode = ESP_CODEC_DEV_WORK_MODE_DAC,
        .pa_pin = BSP_POWER_AMP_IO,      /* ← GPIO46 */
        .pa_reverted = false,
        .master_mode = false,
        .use_mclk = true,
        .digital_mic = false,
        .hw_gain = { .pa_voltage = 5.0, .codec_dac_voltage = 3.3 },
    };
    const audio_codec_if_t *es8311_dev = es8311_codec_new(&es8311_cfg);
    return esp_codec_dev_new(&(esp_codec_dev_cfg_t){
        .dev_type = ESP_CODEC_DEV_TYPE_OUT,
        .codec_if = es8311_dev,
        .data_if = i2s_data_if,
    });
}

esp_codec_dev_handle_t bsp_audio_codec_microphone_init(void)
{
    ...
    audio_codec_i2c_cfg_t i2c_cfg = {
        .port = BSP_I2C_NUM,
        .addr = BSP_ES7210_CODEC_ADDR,   /* ES7210_CODEC_DEFAULT_ADDR = 0x40 */
        .bus_handle = i2c_handle,
    };
    es7210_codec_cfg_t es7210_cfg = { .ctrl_if = i2c_ctrl_if };
    const audio_codec_if_t *es7210_dev = es7210_codec_new(&es7210_cfg);
    return esp_codec_dev_new(&(esp_codec_dev_cfg_t){
        .dev_type = ESP_CODEC_DEV_TYPE_IN,
        .codec_if = es7210_dev,
        .data_if = i2s_data_if,
    });
}
```

`esp_codec_dev` 里 **已经带 es7210 驱动**（已核实本仓库 `managed_components/espressif__esp_codec_dev/device/es7210/`），无需额外拉组件。

### 3.3 屏初始化

```c
const spi_bus_config_t buscfg = CO5300_PANEL_BUS_QSPI_CONFIG(
    BSP_LCD_PCLK, BSP_LCD_DATA0, BSP_LCD_DATA1, BSP_LCD_DATA2, BSP_LCD_DATA3,
    config->max_transfer_sz);
spi_bus_initialize(BSP_LCD_SPI_NUM, &buscfg, SPI_DMA_CH_AUTO);

esp_lcd_panel_io_spi_config_t io_config = CO5300_PANEL_IO_QSPI_CONFIG(BSP_LCD_CS, NULL, NULL);
io_config.trans_queue_depth = 3;
co5300_vendor_config_t vendor_config = {
    .init_cmds = lcd_init_cmds,
    .init_cmds_size = sizeof(lcd_init_cmds) / sizeof(lcd_init_cmds[0]),
    .flags = { .use_qspi_interface = 1 },
};
esp_lcd_new_panel_io_spi((esp_lcd_spi_bus_handle_t)BSP_LCD_SPI_NUM, &io_config, &io_handle);
esp_lcd_new_panel_co5300(io_handle, &panel_config, &panel_handle);
```

和我们的 `onboard/display.c` 用的是**同一套 `esp_lcd_co5300` + `CO5300_PANEL_BUS_QSPI_CONFIG`**。
差别只在：微雪没有 TE、没有 gap 设置、没有 vendor init 的两套（bootloader handoff）。

---

## 4. API 差异对照（照着这张表改，不要凭猜测）

| 我们的 `bsp/esp_mosaico.h` | 微雪 `bsp/esp32_s3_touch_amoled_2_16.h` | 处理 |
|---|---|---|
| `bsp_display_new(cfg, &panel)` | `bsp_display_new(cfg, &panel, &io)` | 三参数，io 从出参拿 |
| `bsp_display_get_panel_io()` | 无 | 用上面第 3 个出参 |
| `BSP_DISPLAY_DEFAULT_CONFIG()` | 无 | 自己填 `{.max_transfer_sz = 480*480*2/4}` |
| `BSP_LCD_TE` / `BSP_LCD_PIXEL_CLOCK_HZ` / `BSP_LCD_DATA_WIDTH` | 无 | 删掉 TE 分支 |
| `BSP_LCD_ROTATION_DEFAULT` | `BSP_DISPLAY_ROTATE_0` | 改名 |
| `bsp_touch_new(rotation, &touch)` | `bsp_touch_new(const bsp_display_cfg_t *, &touch)` | 参数类型变了，要适配 |
| `BSP_AUDIO_I2S_MCLK` | `BSP_I2S_MCLK` | 改名 |
| `BSP_AUDIO_I2S_SCLK` | `BSP_I2S_SCLK` | 改名 |
| `BSP_AUDIO_I2S_LRCLK` | `BSP_I2S_LCLK` | 改名 |
| `BSP_AUDIO_I2S_SDOUT` | `BSP_I2S_DOUT` | 改名 |
| `BSP_AUDIO_I2S_DSIN` | `BSP_I2S_DSIN` | 同名 ✅ |
| `BSP_AUDIO_PA_CTRL` | `BSP_POWER_AMP_IO` | 改名 |
| `bsp_audio_init(const i2s_std_config_t *)` | 同签名 | **不用改** ✅ |
| `bsp_audio_codec_speaker_init()` | 同签名 | **不用改** ✅ |
| `bsp_audio_codec_microphone_init()` | 同签名（内部换 ES7210） | **不用改** ✅ |
| `bsp_i2c_init()` | 同签名 | 不用改 ✅ |
| `BSP_LCD_H_RES` / `BSP_LCD_V_RES` | 480 / 480 | 不用改 ✅ |

---

## 5. 逐文件改动清单

### 5.1 `main/idf_component.yml`

```yaml
# 删掉
#   esp-mosaico-bsp:
#     version: "*"
#     override_path: "../../../submodule/esp-mosaico-bsp/components/esp-mosaico-bsp"
# 改成
  waveshare/esp32_s3_touch_amoled_2_16: "^2.0.1"
```

⚠️ **两者不能共存**：都提供 `bsp/` 头文件和同名 `bsp_*` 函数，会重复定义。

⚠️ 微雪 BSP 自带 `lvgl/lvgl: >=8,<10` 依赖，我们已钉 `==9.5.0`，兼容。
`esp_lvgl_adapter ~0.6` 与我们的 `==0.6.2` 兼容。

### 5.2 `sdkconfig.defaults`

```diff
-CONFIG_IDF_TARGET="esp32s31"
+CONFIG_IDF_TARGET="esp32s3"
 CONFIG_IDF_EXPERIMENTAL_FEATURES=y
 CONFIG_COMPILER_OPTIMIZATION_PERF=y

-CONFIG_SPIRAM_SPEED_250M=y
+CONFIG_SPIRAM_MODE_OCT=y
+CONFIG_SPIRAM_SPEED_80M=y
+CONFIG_SPIRAM_FETCH_INSTRUCTIONS=y
+CONFIG_SPIRAM_RODATA=y
 CONFIG_SPIRAM_XIP_FROM_PSRAM=y
 CONFIG_SPIRAM_MEMTEST=n
```

**移除**：所有 `CONFIG_BSP_CO5300_ENABLE_TE*`（微雪 BSP 的 Kconfig 里没有这个选项）。
**注意**：`CONFIG_ESP_IRIS_TRANSPORT_USB` —— S3 只有 USB Full-Speed，Iris 的 USB 通道
在 S3 上未验证。建议先 `=n`，只保留 TCP 通道（`CONFIG_ESP_IRIS_TRANSPORT_TCP=y` 已有）。

### 5.3 `components/app_display/app_display.c`

```diff
-#include "bsp/esp_mosaico.h"
+#include "bsp/esp-bsp.h"
```

```c
/* board_display_init 改成： */
static esp_err_t board_display_init(esp_display_present_target_config_t *out_target)
{
    const bsp_display_config_t config = {
        .max_transfer_sz = BSP_LCD_H_RES * BSP_LCD_V_RES * 2 / 4,
    };
    esp_lcd_panel_handle_t panel = NULL;
    esp_lcd_panel_io_handle_t io = NULL;
    ESP_RETURN_ON_ERROR(bsp_display_new(&config, &panel, &io), TAG, "init CO5300");
    ESP_RETURN_ON_FALSE(panel && io, ESP_ERR_INVALID_STATE, TAG, "panel/io missing");

    *out_target = (esp_display_present_target_config_t){
        .hw = {
            .panel = panel,
            .io = io,
            .panel_type = ESP_DISPLAY_PRESENT_PANEL_IO,
            .input_pixel_format = ESP_DISPLAY_PRESENT_PIXEL_FORMAT_RGB565,
            .rotation = ESP_DISPLAY_PRESENT_ROTATE_0,
            .swap_bytes = true,
            /* te_enabled 保持 false —— 微雪 2.16 没有 TE 引脚 */
        },
        .fb = { .mode = ESP_DISPLAY_PRESENT_MODE_AUTO },
    };
    ESP_LOGI(TAG, "GSP present target %dx%d RGB565 TE=off", BSP_LCD_H_RES, BSP_LCD_V_RES);
    return ESP_OK;
}

/* board_touch_init 改成： */
static esp_err_t board_touch_init(esp_lcd_touch_handle_t *out_touch)
{
    bsp_display_cfg_t cfg = { .touch_flags = { .swap_xy = 0, .mirror_x = 0, .mirror_y = 0 } };
    const esp_err_t err = bsp_touch_new(&cfg, out_touch);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "touch unavailable (%s); continuing without it", esp_err_to_name(err));
        *out_touch = NULL;
    }
    return ESP_OK;
}
```

`app_display_init()` 里的 `render_alignment = {4, 4}` **保留**——CO5300 QSPI 对 X 起点和
宽度有 4 像素对齐要求，这条和板子无关，是 IC 特性。

### 5.4 `components/app_audio/app_audio.c`

```diff
-#include "bsp/esp_mosaico.h"
+#include "bsp/esp-bsp.h"
```

```diff
         .gpio_cfg = {
-            .mclk = BSP_AUDIO_I2S_MCLK,
-            .bclk = BSP_AUDIO_I2S_SCLK,
-            .ws   = BSP_AUDIO_I2S_LRCLK,
-            .dout = BSP_AUDIO_I2S_SDOUT,
-            .din  = BSP_AUDIO_I2S_DSIN,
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
```

`log_codec_state()` 里的 `BSP_AUDIO_PA_CTRL` 同样改名。

### 5.5 `partitions.csv`

**不用改。** 现在 `main_app 4 MB @0x210000` + `ui_apps 9 MB @0x600000`，末尾 0xF00000 = 15.0 MB，
16 MB flash 够。注意微雪 BSP 的 `bsp_spiffs_mount()` 需要一个 `storage` 分区——
我们不用它，只要不调用就行。

---

## 6. 三个已知风险 + 退路（按严重程度）

### 🔴 R1：ES7210 的 I2S 通道数与我们的 slot 配置冲突

现在 `app_audio.c` 是：
```c
.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(bits, channels==2 ? STEREO : MONO)
```
而 ES7210 是 **4 通道 TDM ADC**，按 Philips 单声道/立体声时序取数据未必对得上。

**这不是代码 bug，是硬件形态差异。** 处理顺序：

1. 先按现状试 `mono`。若录到全是 0 或全是噪声 → 进第 2 步。
2. 改 `I2S_SLOT_MODE_STEREO`，读双声道后取左声道（`app_audio` 已有下混逻辑，见
   "读 I2S → 下混 → 入队"，改的是取哪一路）。
3. 仍不对 → 换 `i2s_tdm` 模式，ES7210 按 4 slot 出，取 slot0。
   MCLK 必须是 `256×16000 = 4.096 MHz`（正是 ES7210 表里 `{4096000, 16000, ...}` 那一行），
   我们的 `I2S_MCLK_MULTIPLE_256` 天然满足。

**这一步不通过就别往下走**，因为后面所有验证都依赖能录到人声。

### 🟡 R2：CPU 余量（Opus 编码）

S31 是 320 MHz RISC-V，S3 只有 240 MHz LX7。而 Opus 编码链我们实测要吃 **~13 KB 栈**，
且栈必须放 PSRAM（放内部 RAM 会把 `bsp_audio_init` 挤成 `ESP_ERR_NO_MEM`）。
S3 的 PSRAM 是 OPI 80 MHz，比 S31 的 250 MHz 慢——**栈在 PSRAM 意味着更慢的局部变量访问**。

**退路（按顺序试）**：
1. `OPUS_SET_COMPLEXITY` 1 → 0
2. 帧长 40 ms → 60 ms（降低每秒编码次数）
3. 码率 24 kbps → 16 kbps
4. 都不行 → 上行退回裸 PCM 32 KB/s（我们保留了这个开关，`caps.opus=false` 即可）

**实测办法**：沿用现有的「连续 20 帧超 20 ms 就永久退回 PCM」护栏日志，
在 S3 上跑 10 分钟真人对话，看有没有触发。

### 🟡 R3：ESP-Iris / mosaico.py 在 S3 上的可用性

我们所有设备操作走 `python mosaico.py iris system-update`，**不走 `idf.py flash`**。
但 Iris 的 USB 通道是为 S31（USB High-Speed）写的，S3 只有 Full-Speed。

**处理**：第一次烧写**例外允许 `idf.py -p <COM> flash`**，理由是：
- S3 上 Iris USB 未验证，`mosaico.py recover` 大概率无效
- 这一步只用于点亮屏 / 验证音频，不发布

跑通以后如果要做 OTA，再单独评估 Iris TCP 通道（`CONFIG_ESP_IRIS_TRANSPORT_TCP=y` 已开）。
**在 `AGENTS.md` 里要写明这个例外和理由**，否则后面的人会以为规则被破坏。

---

## 7. 分阶段验证闸门（每关不过就停，不要跳）

| 闸门 | 做什么 | 通过标准 | 预估 |
|---|---|---|---|
| **G0 编译** | 只改 `idf_component.yml` + `sdkconfig.defaults`，不碰 C 代码，`idf.py -D IDF_TARGET=esp32s3 reconfigure && build` | 能 link 出 `mosaico_interp.bin`；重点确认 `esp_mosaico_gsp_iris` / `esp_mosaico_app_recovery` / `esp-gsp(esp32s3)` / `libopus` 都能编过 | 0.5 d |
| **G1 点屏** | 改完 `app_display.c`，烧写 | 480×480 出画面，无花屏/无偏移；GSP present 无报错 | 0.5 d |
| **G2 出声** | 改完 `app_audio.c` 宏，播一段中继 TTS | 喇叭有正常语音，`first=` 与 S31 版同量级 | 0.5 d |
| **G3 录音** | 解 R1 | 录到清晰人声；本地回环能听清 | 0.5–1 d |
| **G4 端到端** | 走中继（`tools/set_relay.py` 选一个预设） | 中⇄英、中⇄日四向都通；连续 10 分钟不出现 Opus 退化护栏 | 1 d |

合计 **3–4 个工作日**。G0 是最关键的可行性闸门——如果 Iris/GSP 组件在 S3 上编不过，
整条路线要重新评估（退路：砍掉 Iris，日志走 UART，OTA 走 `idf.py`）。

---

## 8. 编译与烧写命令

```sh
# 0) 环境（Windows，非 MSYS shell；IDF 拒绝 MSYS）
#    IDF 路径：Claw\esp-idf-mosaico  @7b9cc1ac
#    工具链 venv：C:\espm

# 1) 切 target（会重建 build/）
cd esp-mosaico-vibe/projects/mosaico_interp
rm -rf build sdkconfig          # 换 target 必须清，否则残留 esp32s31 配置

# 2) 解析依赖 + 生成 sdkconfig
idf.py -D IDF_TARGET=esp32s3 reconfigure

# 3) 编译
idf.py build

# 4) 烧写（首次允许直接 idf.py，理由见 R3）
idf.py -p COM<n> -b 921600 flash
```

> ⚠️ 不要用 `idf.py flash` 做**日常**更新——那会绕过兼容性校验。这里的例外只限首次移植验证，
> 且必须在 PR 说明里写清。

**烧写前确认分区表进了设备**：`partitions.csv` 未变，但 `ui_apps 9 MB` 分区**必须**刷进去，
否则 CJK 字库找不到、字幕会退化成方块。

---

## 9. 不要动的东西（改了就是白干）

| 路径 | 原因 |
|---|---|
| `components/app_ui/ui/main.json` | 480×480 绝对坐标，同款屏，**不用改** |
| `components/app_transport/` | 帧协议 v1，与硬件无关 |
| `components/app_session/` | 会话状态机，与硬件无关 |
| `components/app_opus/` | Opus 封装，S3 同样支持 `xTaskCreateWithCaps(MALLOC_CAP_SPIRAM)` |
| `components/app_network/` | WiFi/重连，与硬件无关 |
| `relay/` 服务端 | 中继不知道设备是 S31 还是 S3 |
| 协议常量 | `magic 0x4D / ver 1 / type 0x01..0x11` |

---

## 10. 参考资源

| 内容 | 地址 |
|---|---|
| 官方文档（含完整引脚表） | https://docs.waveshare.net/ESP32-S3-Touch-AMOLED-2.16/ |
| 官方 BSP 源码（Apache-2.0） | `github.com/waveshareteam/Waveshare-ESP32-components` → `bsp/esp32_s3_touch_amoled_2_16/` |
| 官方示例工程 | `github.com/waveshareteam/ESP32-S3-Touch-AMOLED-2.16`（2225 个文件，含 ES7210/ES8311/AXP2101/LVGL demo） |
| 社区移植参考 1 | `github.com/mediacutlet/pocket-tank` → `docs/board-amoled-2.16.md`（含实测电池、触摸、面板 errata） |
| 社区移植参考 2 | `github.com/Ig0tU/mWisp` → `docs/hardware/waveshare_esp32_s3_touch_amoled_2_16.md`（含各芯片 I2C 地址） |
| 本仓库踩坑记录 | [`PITFALLS.md`](PITFALLS.md)（Opus 栈 / PSRAM / 烧写 12 条） |

**注意网络**：`components-file.espressif.com` 在本机返回 **403**，所以
`idf.py` 拉微雪 BSP 可能失败。三条绕路：
1. **本机已缓存**：`Claw\.tmp\wsbsp\wsbsp216\` 里有 2026-12-01 抓下来的官方 BSP 全部源文件
   （引脚头、`.c`、`idf_component.yml`、`display.h`、Kconfig、CMakeLists、LICENSE），
   直接拷到 `components/esp32_s3_touch_amoled_2_16/` 当本地组件即可，Apache-2.0 允许；
   同目录还有 `es7210.cpp`（ES7210 寄存器配置示例）、`port_axp2101.cpp`、`LICENSE.txt`。
2. 从 GitHub 仓库重新拷：`github.com/waveshareteam/Waveshare-ESP32-components` → `bsp/esp32_s3_touch_amoled_2_16/`；
   注意 `raw.githubusercontent.com` 在本机不通，要用 `api.github.com/repos/.../contents/<path>?ref=master`
   配 `Accept: application/vnd.github.raw` 才能取到。
3. 换网络（家用宽带/手机热点）再用组件管理器。

---

## 11. 验收定义

移植成功的标准（给用户看的）：

- [ ] 一块 ¥190 的微雪板，烧我们的固件，中⇄英、中⇄日四向都能用
- [ ] 字幕三行正常显示，中文不出现方块
- [ ] 端到端延迟 `first=` 与 S31 版差距 ≤ 300 ms
- [ ] 连续 30 分钟真人对话，无 Opus 降级、无重启、无爆音
- [ ] 屏幕观感不劣于现役设备（同款屏，应该一致）

**这四条全绿才算完成，缺一条都不算。**
