// SPDX-License-Identifier: Apache-2.0
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

/** 目标采样率：链路按 16 kHz 设计，中继侧模型都吃这个率。 */
#define APP_AUDIO_RATE_16K        16000
/** 一帧 40 ms，与协议 AUDIO_UP 的载荷对齐（16k/16bit/单声道 = 1280 B）。 */
#define APP_AUDIO_FRAME_MS        40
/** 单帧字节上限，用于静态缓冲尺寸校验。 */
#define APP_AUDIO_MAX_CHUNK_BYTES 4096
/** 单次下行播放帧上限：16 kHz/16 bit/单声道 40 ms = 1280 B。 */
#define APP_AUDIO_MAX_PLAY_BYTES  1280

/** 采集/播放参数；chunk_bytes 为 0 时按 frame_ms 与格式推导。 */
typedef struct {
    uint32_t sample_rate_hz;   /**< 8000..48000 */
    uint8_t  bits_per_sample;  /**< 目前仅支持 16 */
    uint8_t  channels;         /**< 默认 2：ES8311 从机按立体声帧解析，单槽位会错帧 */
    uint32_t frame_ms;         /**< 10..100 */
    uint32_t chunk_bytes;      /**< 0 = 自动；否则必须是整帧字节数 */
    float    in_gain_db;       /**< 麦克风 PGA 0..42 dB */
    int      out_volume;       /**< 0..100，注意 ES8311 映射：40 ≈ -26 dB，需给足 */
    float    playback_gain;    /**< 回环数字增益，1.0 = 原样；带限幅 */
    bool     half_duplex;      /**< true = 录 capture_ms 再整段播放，避免同腔自激 */
    uint32_t capture_ms;       /**< 半双工录制时长，1000..4000；注册上行后不使用 */
    uint32_t uplink_frame_ms;  /**< 上行帧时长，必须是 frame_ms 的整数倍，默认 40 */
    bool     self_test_tone;   /**< 启动时先放 400 ms 440 Hz 音，用于分离喇叭故障 */
    bool     adc_probe;        /**< 启动时逐项测量 ADC 峰值并打日志，定位话筒故障 */
} app_audio_config_t;

/** 运行统计快照（值拷贝，不含指针）。 */
typedef struct {
    bool     running;          /**< 回环任务在跑 */
    uint32_t sample_rate_hz;   /**< 实际生效的采样率 */
    uint32_t block_bytes;      /**< 每块字节数（一帧 PCM 载荷） */
    uint8_t  channels;         /**< 实际生效的声道数 */
    uint8_t  mode;             /**< 1 = 正在采集，2 = 正在回放，0 = 空闲 */
    uint32_t frames;           /**< 已处理帧数 */
    uint32_t bytes;            /**< 已搬运字节数 */
    uint32_t read_errors;      /**< 读失败累计 */
    uint32_t dropouts;         /**< 采集跑快于实时的轮次（DMA 溢出，必有丢帧） */
    uint32_t play_drops;       /**< 下行播放队列满而丢弃的帧数 */
    uint16_t peak;             /**< 最近一帧绝对峰值（0..32767） */
    uint8_t  level_pct;        /**< 峰值按 dBFS(-60..0) 折算成 0..100，供电平条使用 */
    int      init_error;       /**< 初始化失败时的错误码，0 表示正常 */
} app_audio_stats_t;

/** 不透明句柄；线程与生命周期契约见 ../README.md。 */
typedef struct app_audio *app_audio_handle_t;

/** 填 16 kHz / 16 bit / 立体声 / 40 ms 的默认配置。out 必须非 NULL。 */
void app_audio_config_default(app_audio_config_t *out);

/** 创建实例并分配缓冲，不启动硬件。cfg==NULL 时用默认配置。
 * 成功时 *out 持有实例，调用方负责 app_audio_destroy()。 */
esp_err_t app_audio_create(const app_audio_config_t *cfg, app_audio_handle_t *out);

/** 初始化 I2S/codec 并启动回环任务；重复调用返回 ESP_OK。
 * 必须在 BSP 显示/其它 codec 使用者初始化之前或之后均可，但只允许一次锁定采样率。 */
esp_err_t app_audio_start(app_audio_handle_t h);

/** 读统计快照，可从任意任务调用（内部加锁，临界区极小）。 */
esp_err_t app_audio_read_stats(app_audio_handle_t h, app_audio_stats_t *out);

/** 上行 PCM 回调：交付 16 kHz/16 bit/单声道、每帧 uplink_frame_ms。
 * 在音频任务上下文执行，实现方必须立即返回（投队列），禁止做 IO 或阻塞。 */
typedef void (*app_audio_uplink_fn)(void *ctx, const uint8_t *pcm, uint32_t bytes);

/** 注册上行回调；注册后音频任务改走"流式采集 + 下行播放"，不再本地回环。
 * 必须在 app_audio_start() 之前调用。 */
esp_err_t app_audio_set_uplink(app_audio_handle_t h, app_audio_uplink_fn fn, void *ctx);

/** 送入一帧下行 PCM（16 kHz/16 bit/单声道，≤ APP_AUDIO_MAX_PLAY_BYTES）播放。
 * 可从任意任务调用，内部 0 超时入队；队列满则丢弃并计入 play_drops。 */
esp_err_t app_audio_write_playback(app_audio_handle_t h, const uint8_t *pcm, uint32_t bytes);

/** 停止任务、关闭 codec 并释放实例；*h 置 NULL。可重复调用。 */
esp_err_t app_audio_destroy(app_audio_handle_t *h);

#ifdef __cplusplus
}
#endif
