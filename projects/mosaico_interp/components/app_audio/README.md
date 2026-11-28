# app_audio

麦克风 → 喇叭回环（M0），并对外提供采样率、每帧字节、累计帧数、读错/丢段次数与峰值电平。
只依赖 BSP 音频接口与 `esp_codec_dev`，不引用显示、GSP 或 `main`。

```c
app_audio_handle_t audio = NULL;
app_audio_create(NULL, &audio);   /* NULL = 默认 16 kHz/16 bit/立体声/20 ms/半双工 */
app_audio_start(audio);           /* 初始化 I2S+ES8311 并起回环任务 */
app_audio_stats_t stats;
app_audio_read_stats(audio, &stats);
```

## 三个必须守住的顺序

1. **采样率只能在第一次 `bsp_audio_init()` 时锁定。** `bsp_audio_init()` 是幂等的：
   `s_data_if` 非空就直接返回，第二个调用方传进来的 `i2s_config` 会被**静默忽略**。
   因此本组件先 `bsp_audio_init(&i2s_config)` 再创建 codec 设备；其它组件不要抢在
   前面用默认 48 kHz 调它，否则实际采样率与协议不符。
2. **codec 设备必须在 I2S 通道建立之后创建。** `bsp_audio_codec_*_init()` 内部复用
   `s_data_if`，顺序反了会拿到空数据接口。
3. **先建麦克风、再建喇叭。** `es8311_codec_new()` 有引用计数，`open_cnt == 1` 才执行
   `es8311_open()`；第二个实例只打印 `reusing (open_count=2)` 并跳过整个上电序列。
   反过来创建会得到"寄存器全对但没声"。

## 配置与校验

- `sample_rate_hz` 8000..48000；`bits_per_sample` 目前仅 16；`channels` 1 或 2；
  `frame_ms` 10..100；`chunk_bytes` 为 0 时按格式推导，非 0 必须等于推导值。
- 推导值上限 `APP_AUDIO_MAX_CHUNK_BYTES`(4096)，超了 `app_audio_create` 直接拒绝。
- 默认 `in_gain_db=18`、`out_volume=88`（≈ -2.5 dB）、`playback_gain=6.0`（带软膝限幅）。
  **`out_volume` 不是百分比**：40 约等于 -26.5 dB，具体对照表见 `../docs/ARCHITECTURE.md` §11.3。
- 需要更响时优先加 `playback_gain`，不要拧 `out_volume`（88 以上每一点是好几 dB）。

## 半双工（默认形态）

同腔无 AEC 的连续回环物理上会自激（实测 `zcr≈4%`、`rms≈18600`、`peak≈22500` 稳定十几秒），
所以默认 `half_duplex = true`：录 `capture_ms` → 整段播 → 再录。

- **代价**：播放那段时间说的话录不到，连续说话超过段长必掉后半段。属形态约束，不是缺陷。
- 每轮固定开销 = 播放时长 + `AUDIO_PLAYBACK_SETTLE_MS`(60 ms) + `AUDIO_FLUSH_CHUNKS`(2 帧)，
  排空帧数按 DMA 深度算，不要凭感觉放大（放大会主动丢掉用户刚说的话）。
- `half_duplex = false` 仅用于台架调试，会啸叫。

## 线程与内存

- 回环任务 `app_audio`，栈 4096 B，**优先级 12**：BSP 的 DMA 只有 90 ms（16 kHz），
  被 UI/WiFi 抢占就是丢帧，这个优先级不能降。
- **采集内环禁止 `ESP_LOGI`**：一行 UART 约 4 ms，等于拿 DMA 余量换日志。
  统计日志节流在 `AUDIO_LOG_FRAMES`（5 秒一次）。
- 读失败退避 10 ms，不死循环打满 CPU。
- 半双工缓冲优先 PSRAM（2000 ms ≈ 128 KB，拿不到就退化连续回环）。
- 统计写入用 `xSemaphoreTake(lock, 0)` 非阻塞，拿不到就跳过本次电平更新，绝不让音频
  任务等 UI。
- `app_audio_read_stats` 允许任意任务调用，20 ms 取锁超时，返回 `ESP_ERR_TIMEOUT`。
- `app_audio_destroy` 先置 `stop_requested`，最多等 1 s，再兜底 `vTaskDelete`；可重复调用。

## 自检手段

- `stats.dropouts`：每轮采集实测耗时比 `capture_ms` 快 150 ms 以上即累加，说明读得比实时快、
  中间必有缺口（DMA 溢出）。**正常应恒为 0**。
- `stats.mode`：1 = 采集中、2 = 回放中，供 UI 区分"电平条静止"是回放还是故障。
- 排障开关：`self_test_tone`（开机 400 ms 440 Hz，分离喇叭故障）、
  `adc_probe`（逐项测 ADC 峰值并 dump 寄存器）。出货形态都为 `false`。

## 已知限制

- `channels` 必须给 2：实测麦克风数据是 L=R 重复的双声道帧，做单声道下行直接取每对之一。
- 没有 AEC：全双工下音量与增益同时拉高会啸叫，属预期；v2 走中继侧 AEC。
