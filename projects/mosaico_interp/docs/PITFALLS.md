# 踩坑与决策记录（PITFALLS）

> 只记两类东西：**花了很多时间才查清的现象**，以及**当时看起来对、后来被实测推翻的判断**。
> 代码能解释"怎么做"，这里解释"为什么这么做"和"别再试什么"。
> 每条都带现场证据（日志/数字），没证据的猜测不写进来。

---

## 1. 上行 Opus：编码绝不能跑在音频采集任务里

**现象**：固件加了 Opus 上行后，连续两次 OTA 之后设备进 `recovery`，报
`post-update firmware role must be normal; got 'recovery'`；coredump 里 `mcause=27`
（`ETS_ASSIST_DEBUG_INUM`，即 `CONFIG_ESP_SYSTEM_HW_STACK_GUARD` 硬件栈保护）。

**三条硬教训，任何一条踩中都是白忙一天：**

1. **栈不够是深度问题，不是帧大小问题。**
   反汇编看单帧：`silk_encode_frame_FIX` 1280 B、`silk_Encode` 224 B、
   `opus_encode_native` 240 B——都不大。但整条链 `audio_task → task_stream →
   push_uplink → app_opus_encode → opus_encode → silk_Encode → …` 实测吃掉
   **≈13 KB**（TCB `pxStack=0x2f06c9b4`、`pxEndOfStack=0x2f06f9b0`，崩溃时
   `sp=0x2f06c640`）。所以调 `app_audio` 栈到 12288 仍然崩。

2. **自测必须和真实编码同任务、同栈、同内存。**
   第一版把 bring-up 自测放在 **main 任务**（19 KB 富余）里跑——一路绿灯，然后
   真实采集任务里一帧就打崩。**在错误的栈上测，等于没测**。现在自测在
   `app_opus` 自己的任务里跑，栈不够就干脆不启用 Opus，退回裸 PCM。

3. **大栈必须放 PSRAM。**
   24 KB 栈放内部 RAM 会把 `bsp_audio_init` 挤成 `ESP_ERR_NO_MEM`，症状极具
   迷惑性：**协议通、`caps.opus:true`、链路正常，但上行 0 帧**。改用
   `xTaskCreateWithCaps(..., MALLOC_CAP_SPIRAM)` + `xQueueCreateWithCaps` 之后
   内部 RAM 从 53907 B 回到 71871 B。
   注意 TCB 始终在内部 RAM，只有栈体在 PSRAM。

**护栏**：编码后剩余栈 < 4096 B 直接拒绝启用；运行期连续 20 帧超过 20 ms 预算
则永久退回裸 PCM。**宁可慢 16 倍，不许再变砖。**

**收益**：上行 32 KB/s → 2~3 KB/s（≈16×），25 帧/s，`bad=0 late=0 txstall=0`。

---

## 2. 断句滞回：两个门槛的**方向**曾经是反的

**现象**：用户反馈"说完了要等七八秒才有反应"。日志里 303 个段中约一半是撞
`max_segment_frames` 硬切出来的（175 帧出现 50 次）。

**根因**：原写法把滞回写反了——
- `silent_run == 0`（认为在说话）用了 `start_ratio=2.5` **高门槛**去判静音；
- `silent_run > 0`（认为在静音）用了 `cont_ratio=1.15` **低门槛**去判回语音。

看着像滞回，实际上每次都选在最不该触发的一侧。车间/办公室背景噪声（空调、风扇、
远处机床）恰好在 `noise*1.15 ~ noise*2.5` 之间波动，于是 `silent_run` 在 0/1 之间
乒乓，**永远数不到 25 帧**，段只能一路攒到硬切。

**正确方向**：判静音用低门槛（容易判），判回到说话用高门槛（必须明显高过噪声）。

---

## 3. 交出去就关麦 → 长句只译出前半句

**现象**：长句后半句"凭空消失"，日志里能看到 `muted=59~61`。

**根因**：`flush_segment` 里一提交段就 `gate_hold += 1` 关麦，而 ASR→MT→TTS 还要
跑 2.5 s，这 2.5 s 里用户接着说的话全被丢掉。

**改法**：**只在真的开始播报（发送线程发第一帧）时才关麦**，不在提交时关。续句
自然成为下一段排队。

---

## 4. 段龄保底：帧数上限不等于时长上限

上行丢帧或设备发得比实时慢时，120 帧可能走上十几秒。用户看到的是"一直在采集、
一直不翻译"，而屏幕毫无异常——最难查的那类 bug。

**改法**：加墙钟保底（`max_segment_s`，现 8 s），到点无条件切。宁可把长句切成
两段，也不允许无限采样。

**附带教训**：`--silence-frames` 既是断句参数又被当时当成"太短不值得识别"的
门槛。有人为了少切长句把它调到 200，结果 19 s 连续说话**切出 0 段**，屏幕永远
"正在采集"而且**一句日志都不打**。现在两者解耦，判"有没有人声"看实际电平。

---

## 5. ASR 领域提示词必须是**术语词表**，不能是通顺句子

**现象**：25 段真实录音实测，**没有人声**的段上模型把提示词原样背出来
（20/25 段吐"这批件的图号件号写在工艺卡上"），而且这些段 `no_speech_prob=0.00`
——提示词把模型带得"确信有语音"，护栏失效。

**结论**：提示词写成术语词表（龙门铣、螺纹孔、进给量…），就算被回声也只是吐几个
术语，不会形成一句谁都没说过的话。

**但提示词不能去掉**：对照实验（edge 合成 8 句，有 ground truth）
挂提示词字错率 **6.8%**，不挂 **30.3%**，且不挂时满屏繁体。

**日语是例外**：纯术语词表对日语不管用（"公差"照样听成"考察"），必须给句子；
但句式必须跟真实会说的话**错开**，否则会被"连续 7 字公共子串"判成背稿丢掉。

---

## 6. TTS 选型：中文 piper / MeloTTS 都被否决，英文 piper 反而很好

| 后端 | 首帧 | 判定 |
|---|---|---|
| edge-tts（edge，出海） | ~930 ms | 中文/日语/粤语唯一可用，质量好 |
| piper `zh_CN-huayan-medium` | ~80 ms | ❌ 把"交货日期"读成"叫货日器"，回灌 ASR 对不上 |
| MeloTTS fp32 | 452 ms | ❌ 螺纹孔→磨损孔、转速→转锁、垫片→银片，回灌 CER 20.1% vs edge 11.1% |
| piper `en_US-lessac-medium` | **246~325 ms** | ✅ 英文很好，回灌 ASR 一字不差 |

**所以按语言选后端，不要一刀切。** 中文改"边合成边下发"（增量解码白捡 400~680 ms），
英文直接本地 piper。

---

## 7. 🔴 中继选型：只测延迟不测吞吐，会选错机房

曾经 A/B 两个机房只比了延迟（腾讯云 ASR 快 350 ms、edge-tts 出海慢、净延迟反升
300~400 ms），于是留在香港。结果香港晚高峰上行只剩 **11 KB/s**（8.7 帧/s），
链路直接崩——因为当时是 32 KB/s 裸 PCM。

**教训**：延迟是舒适度，吞吐是生死线。**必须同时测**。

Opus 上线后上行降到 2~3 KB/s，11 KB/s 反而够用了，机房选择的前提整个变了。

---

## 8. 日志里 `tts=` 不是感知延迟，`first=` 才是

中继统计行同时打两个数，很容易读错：

```
tts=3302 first=930 total=2794 ms audio=4.08s
```

- `tts=` = **整句音频合成完**的时间（还会被上行背压拖慢）
- `first=` = **第一帧 PCM 出来** = 用户真正等的那段
- `total=` = 整段流水线跑完

143 段实测分布（P50 / P90）：

| | ASR | MT | TTS 整句 | TTS 首帧 | total |
|---|---|---|---|---|---|
| P50 | 791 | 670 | 1263 | **930** | 2794 |
| P90 | 1139 | 932 | 1926 | 1397 | 3727 |

**从"说完最后一个字"到"听到译文"** ≈ 断句静音 1000 + ASR 791 + MT 670 + TTS 首帧 930
≈ **3.4 s**。字幕在 2.5 s 就上屏，所以观感比这个数字好。

---

## 9. "2 核云主机上 piper 是 1x 实时"——这条结论已过期

`relay_pipeline.py` 里曾写着「这台 2 核机器上 piper 模型**加载 9.5 s**、合成约
**1x 实时**」，于是用 `MOSAICO_TTS_FORCE_EDGE=en` 把英文也压回 edge。

2026-12-01 在**同一台机器**（AMD EPYC 7K83 / 2 vCPU）实测：

| | 旧结论 | 实测 |
|---|---|---|
| 模型加载 | 9.5 s | **831 ms** |
| 合成速度 | 1x 实时 | **9.4~10.4x 实时** |

三句连跑 3 轮稳定。所以那条注释是**旧版 piper** 的数字，早就不成立了。

**教训**：性能结论要写清"什么版本、哪台机器"，否则会像法律一样约束后来的人。

---

## 10. 用合成语音灌中继，测不出端到端延迟

`relay/relay_client_test.py` 打真中继时会失败：

```
drop noise segment 0.32s rms_peak=5702 < 确认线6690
drop segment: 25帧 无过人声
```

因为 TTS 合成出来的语音电平持续偏高，把自适应噪声底顶到 3000+（真机安静环境约 20~70），
于是真人说话的"信噪比"消失了，整段被判成噪声。

**结论**：断句门槛是跟噪声底走的，**测试输入的电平特征必须像真人**（有起伏、
有停顿）。端到端只能真机说话验。

---

## 11. OTA 换 bin 必须带同批的 elf

只换 `build/` 里的 bin、不换 elf，OTA 会报
`firmware binary ELF SHA-256 does not match uploaded ELF`；而更早一次是直接把设备
推进 `recovery`。

**纪律**：`firmware.bin` / `firmware.elf` / `firmware.map` 三件套必须同批。
历史三件套在 `.gateway/state/artifacts/firmware/<elf_sha256>/`，回滚时三件一起拷。

---

## 12. 串口刷机：先别跑 `flash-id`

ROM 下载模式（PID `303A:0020`）下 COM 口可用；跑着 app 时（`303A:4002`）的 COM 口在
Windows 下配不了（`Cannot configure port`）。

`esptool` 的默认 `--after hard-reset` 会把芯片踢出下载模式，所以**千万别先跑
`flash-id`**。写入末尾的 `Cannot configure port OSError22` 是无害的——写入和校验
早就完成了。

只写 app 分区（`0x210000`），不碰 bootloader：bootloader 是 `0x6120 > 0x6000` 的
既有超限问题，动它风险不成比例。

---

## 13. 加语言时两个"看不见的缺字"：字体没 fallback，Noto 也缺波兰文字母

**现象**：中继侧四门语言（法/西/波/韩）全部验证通过、设备侧标签也改好了，
但拿合并前的字体在本地渲染一遍，`déjà arrivée` 里的 `é`、`dotarł już` 里的 `ł`、`ż`
全是**空方框**；韩文整行都是空框。

**两条独立的原因，都只能靠"先渲染一遍"发现**：

1. **GSP 每个控件只有一个 `font`，没有 fallback 列表。**
   `esp-gsp/docs/en/components/label.md` 属性表里 `font` 的类型就是单个 `path`。
   而字幕的「译文」那一行随语言对切换要显示汉字、韩文、带音标的拉丁文——
   一块屏上就一个文本控件。所以**必须合成一颗字体**，不能加第二个文件。
   合成脚本：`tools/fonts/merge_ui_font.py`。

2. **Noto Sans SC 与 Noto Sans KR 的拉丁扩展 A 区都只收了一半。**
   实测两颗字体对 `U+0100–U+017F` 都缺 **98** 个字符，缺的正是
   `ĄąĆćĘęŁłŚśŹźŻż` 这些波兰文/中欧字母（`Óó Ńń` 反而有，因为在拉丁补充区）。
   法文的 `éàç` 在 `U+00A1–U+00FF`，有；**波兰文的 `łżś` 在扩展 A，没有**。
   补法：再吃一颗 `Noto Sans`（就是它们拉丁部分的同一套设计）补 233 个字符。

**为什么之前会误判"法/西/波不用动字库"**：那次核对的是 `DejaVuSans.ttf`
（UI 小标签和数字用的那颗），它确实波兰文 18/18 全覆盖。但**字幕那一行用的是
NotoSansSC 子集**，两颗字体不是一回事。查字库覆盖必须查**实际被引用的那颗**。

**纪律**：加语言后先在本地用 PIL 把真句子渲成 PNG 看一眼，再去编译。
烘字模一次几分钟、刷机又要按 BOOT 键，肉眼确认是最便宜的一道闸。

---

## 14. `APP_SESSION_PAIRS_MAX` 太小会静默截断语言对

`app_session.h` 里 `APP_SESSION_PAIRS_MAX` 原为 **4**，中继 `langs.py` 加到 8 个语言对后，
超出部分在 `parse_hello()` 里被 `while (... && n < APP_SESSION_PAIRS_MAX)` 直接丢掉：
**不报错、不告警，屏上就是切不到后四个**，日志里也看不出异常。
这种"上限比数据小"的截断是最难查的一类，因为它表现得像一个 UI bug。

现在改成 10（8 个在用 + 2 个余量），并在头文件里写明"加语言时两边一起改"。

---

## 15. UI 首帧任何一个 setter 失败，整块屏冻结（2026-12-02 事故）

**症状**（用户视角，三条同时出现，看起来像三个独立 bug）：

- 右上角永远显示「连接中」，链路明明已经通了
- 说话有反应、中继日志里 `seg #N zh->en ... -> '...'` 成功，但**屏上永远没有译文**
- 点语言抽屉里的选项，中继日志有 `pair -> zh:fr`，**屏上胶囊一个字都不变**

**根因**：`app_ui_create()` 里有这么一段——

```c
paint(state, &initial);                  /* 首帧 */
esp_gsp_err_t err = state->last_error;   /* 首帧任一 setter 失败都写进这里 */
if (err != ESP_GSP_OK) { free(state); return err; }   /* ← 整个 UI 报废 */
```

而 `main.c` 拿到错误直接 `return`。于是**渲染定时器从来没被创建**，屏幕永远停在
`main.json` 烤进去的静态首帧：`conn_text` 初始文本是「连接中」、字幕初始是空、
胶囊初始是「中文/英语」。三个"症状"其实是同一件事。

**纪律**：

1. 首帧的单个 setter 失败**不能**当致命错误。只记错误码给诊断页，定时器照常起。
   一个控件写不进去，不该让整块屏陪葬。
2. `esp_gsp_component_set_color_rgb888()` 对 `container` 未必成立——文档要求
   "canonical color property or a legacy color binding"，而 `container` 的
   `bg_color` 不一定是。**改色要探一次，失败就永久停手**，别每 100 ms 白试。
3. 静态首帧的文字会骗人。凡是运行时会变的文案，**初始值要设成中性且不自相矛盾**
   （例：状态灯初始灰 + 「未连接」，别设绿 + 「连接中」），这样即使刷新挂了，
   用户看到的也不会是假信息。

---

## 16. 刷机不用按 BOOT 了：软复位的"假失败"（2026-12-02）

```bash
esptool -c esp32s31 -p COM4 --before default-reset --after no-reset chip-id
```

**这条命令会报 `PermissionError(13, '设备不识别此命令')` 并以退出码 1 结束，
但它已经把芯片复位进 ROM 下载模式了。** 随后设备以 `PID_303A:0020` / COM6 出现。

配套两条，缺一就失败：

- **复位后要马上刷**（约 1.2 s 内）。等太久内置 bootloader 会超时启动应用，
  端口又变回 `PID_4002` 的 COM4/COM5，刷不了。
- 🔴 **但"马上"不等于"立刻"**：COM6 的 PnP 节点比复位慢半拍，脚本里紧接着
  调用会报 `Could not open COM6 … 系统找不到指定的文件`。这不是没复位成功。
  正确做法是**轮询等 COM 号出现**（≤10 s，150 ms 一次），等端口不算"查设备状态"，
  不会把芯片踢回应用模式。判据要写 `Name -match 'COM\d+'`——刚出现的 PnP
  节点 `Name` 可能是空的，只按 `DeviceID` 匹配会拿到空字符串。
- 刷下载模式的 COM6 时必须加 **`--before no-reset`**。默认的 `default-reset`
  会对刚进下载模式的芯片再拉一次 DTR/RTS，把它踢回应用模式。
- 结尾的 `Cannot configure port … OSError(22)` 是 `--after hard-reset` 把端口
  自己弄没了造成的，**退出码 1 不必管**，此时 `Hash of data verified` 已经打过了。

```bash
# 完整两步
esptool -c esp32s31 -p COM4 --before default-reset --after no-reset chip-id   # 报错是对的
esptool -c esp32s31 -p COM6 -b 460800 --before no-reset --after hard-reset \
        write-flash --flash-mode dio --flash-freq 80m \
        0x210000 build/mosaico_interp.bin 0x600000 build/ui_apps.bin
```

---

## 17. GSP：有 `bind` 才生成 `<name>_set_text()`

给控件加 `name` 只生成 `..._get_info()`；**要生成 `..._set_text()` 必须同时给
`bind`**。少了这行，C 侧调用会报
`implicit declaration of function 'xxx_set_text'; did you mean 'xxx_get_info'?`

（`..._set_text()` 这个 veneer 是按 `name` 生成的，`bind` 叫什么无所谓；
但 **label / button / container 对 bind 的歧义程度不一样，见下一条**。）

---

## 18. GSP：button / container 只写 `bind` 是**歧义的**，必须给 `bind_target`

label 只有 text 一个动态家族，写 `"bind":"status"` 就够了。button 同时有
`bg_color`（dynamic）和 `text`（dynamic），container 也有 `bg_color` 和 `text`——
**gspc 猜不出你要绑哪一个，就干脆一个都不生成**。

后果极其隐蔽：生成的头里**没有** `GSP_OBJ_<NAME>_TEXT` / `_COLOR`，
于是 `esp_gsp_component_set_text(gsp, GSP_OBJ_KEY_<NAME>, …)` 和
`esp_gsp_component_set_color_rgb888(…)` **每帧返回非 OK，且不打任何日志**。
如果 C 侧又是"成功才更新缓存"的写法，就成了**永久重试、永久失败、屏上一动不动**。

2026-12-02 实机两个症状都是这一条：

| 症状 | 控件 | 缺的东西 |
|---|---|---|
| 语言方向按钮一直显示场景里烤进去的「中英」，切中法不变 | `chip_src` (button) | `bind` + `bind_target:"text"` |
| 「已连接」旁边永远是灰点 | `conn_dot` (container) | `bind` + `bind_target:"color"` |

正确写法（照抄官方 examples/scenarios 里的 button）：

```json
{ "type": "button", "name": "chip_src",
  "bind": "chip_src_text", "bind_target": "text" }   // ← 生成 GSP_OBJ_CHIP_SRC_TEXT

{ "type": "container", "name": "conn_dot",
  "bind": "conn_dot_color", "bind_target": "color" } // ← 生成 GSP_OBJ_CONN_DOT_COLOR
```

生成之后 C 侧优先用 typed veneer（编译期就能发现少了 bind）：

```c
gsp_interp_chip_src_set_text(state->ui, pair_lbl);        // 不要再用 esp_gsp_component_set_text
gsp_interp_conn_dot_set_color_rgb888(state->ui, 0x3DDC97); // 不要再用 ..._set_color_rgb888
```

**验收方法**：`grep GSP_OBJ_<NAME>_TEXT build/esp-idf/app_ui/gsp_gen_bundle/scene0/interp_objects.h`
—— grep 不到就是没生成，别去猜运行期为什么不动。

**自检提示**：这类失败是静默的，所以每个 `set_*` 的 else 分支都该
`ESP_LOGW` 一次（并在 main.c 里 `esp_log_level_set("<component>", ESP_LOG_WARN)`，
因为本工程把 `*` 设成了 `ESP_LOG_NONE`）。开机第一帧一定会走一次
setter（内部哨兵值与真实值不同），所以"日志里没有这条 W"本身就是
"setter 成功了"的证据——2026-12-02 就是这么在没有触摸屏操作的情况下
验证修复的。

