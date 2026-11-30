// SPDX-License-Identifier: Apache-2.0
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"

/* 上行语音编码（Opus / libopus，定点）。
 *
 * 为什么必须做：裸 PCM 上行是 1280 B × 25 帧/s = **32 KB/s**。这个数字把整个
 * 产品卡死在"只能选境内机房"——2026-11-30 实测家用宽带到香港晚高峰只剩
 * 11 KB/s，设备 send 缓冲打满、每帧被 SO_SNDTIMEO(1s) 卡住，实际只发出
 * 8.7 帧/s，三分之二音频根本没上线，表现就是"很卡、回放跟不上、顿挫"。
 *
 * Opus 16 kHz 单声道 24 kbps ≈ 3 KB/s，压十倍以上，跨境和手机热点都能跑。
 *
 * 🔴 架构上的一条硬约束（2026-11-30 用两次 recovery 换来的）：**编码绝不能
 * 跑在音频采集任务里**。coredump 实测 Opus 编码链要吃掉约 13 KB 栈，而
 * app_audio 只有 4 KB——设备连崩两次。所以这里自带一条独立工作线程：
 * 采集任务只把 1280 B 整帧丢进队列（不阻塞），编码和发送全在这条线程里做。
 * 附带好处是编码再慢也伤不到麦克风采集的节拍。
 *
 * 参数选择：
 *   · 16 kHz / 单声道：ASR 本来就是 16k 单声道，再高没意义。
 *   · 40 ms 帧：与既有协议节拍（一帧 40 ms）对齐，中继侧不用改时序假设。
 *   · VOIP 应用模式：为语音优化，比 AUDIO 模式更适合识别前端。
 *   · **DTX 关闭**：DTX 在静音期会发极短的"无音频"包，虽然省带宽，但会让
 *     中继侧的能量判据失去逐帧连续性（VAD 靠每帧 rms 判断说话/静音）。
 *     先把行为做确定，带宽已经够省了。
 */

#define APP_OPUS_SAMPLE_RATE   16000
#define APP_OPUS_CHANNELS      1
#define APP_OPUS_FRAME_MS      40
#define APP_OPUS_FRAME_SAMPLES (APP_OPUS_SAMPLE_RATE / 1000 * APP_OPUS_FRAME_MS)
/** 送进编码器的 PCM 字节数（640 samples × 2 B = 1280 B，与原来一帧一致）。 */
#define APP_OPUS_FRAME_BYTES   (APP_OPUS_FRAME_SAMPLES * 2)
/** 单个 Opus 包的缓冲上限。24 kbps × 40 ms = 120 B，留 4 倍余量。 */
#define APP_OPUS_MAX_PACKET    512

/** 编码线程的出口：把编好的包发出去。返回 0 成功，<0 表示链路已死。 */
typedef int (*app_opus_sink_fn)(const uint8_t *pkt, uint32_t bytes);

/**
 * 建队列、起编码线程、把编码器 bring-up 完（含三帧实测 + 栈水位检查）。
 * 阻塞到 bring-up 出结论为止，所以返回 ESP_OK 时 `caps.opus` 就可以如实上报。
 * 可以重复调用（已初始化时直接返回 ESP_OK）。失败时调用方应回退到裸 PCM。
 */
esp_err_t app_opus_init(void);

/** 注册发送出口。必须在 app_opus_init() 成功、且传输链路建好之后调用。 */
void app_opus_set_sink(app_opus_sink_fn fn);

/**
 * 投一帧原始 PCM 给编码线程。**不阻塞**——队列满就丢掉这一帧并返回 false，
 * 调用方（音频任务）此时可以直接改发裸 PCM，声音不会丢。
 *
 * @param bytes 必须是 APP_OPUS_FRAME_BYTES，不足整帧直接返回 false。
 */
bool app_opus_submit(const uint8_t *pcm, uint32_t bytes);

/** 编码链是否可用。运行时熔断触发后会变 false。 */
bool app_opus_ready(void);

/** 当前配置的码率（bps），仅用于日志。 */
int app_opus_bitrate(void);
