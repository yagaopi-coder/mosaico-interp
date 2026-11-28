# tools/fonts

屏幕上的中文从哪来。

## 为什么中文字体要单独处理

ESP-GSP 是**提前编译**框架：`gspc` 在构建期把字形烘成 8 位反锯齿位图，烘焙范围由场景里
`font_charset` / `font_charset_file` 决定，**不是运行时查表**。字号 n 的一个汉字约占 n² 字节：

| 字号 | 单个汉字 | 2048 汉字 | 3755 汉字（GB2312 一级） |
|---:|---:|---:|---:|
| 16 px | 256 B | 512 KB | 939 KB |
| 18 px | 324 B | 648 KB | 1.19 MB |
| 22 px | 484 B | 968 KB | 1.78 MB |

`ui_apps` 分区只有 **1 MiB**（`partitions.csv` 不可改，OTA 契约的一部分），场景本身还要占几十 KB。
所以「全字库」放不下，必须选一个够用的子集。

## 取舍

- **2048 个汉字 + ASCII + 中文标点**，18 px：字体资源约 **780 KB**，整个场景 766 KiB，
  分区里留 263 KB 余量，覆盖现代汉语连续文本约 **98.7%**（按字权重加权）。
- 这 2048 个字 = **字频前 1798** + **车间领域词表 250 字**。
  - 字频不能让 `wordfreq` 直接给单字词排序：「午」几乎不作为独立词出现，频次全藏在
    「上午/下午」里，第一版就是这么漏掉的，屏上直接空白。所以要**把词频摊到每个字**上再排。
  - 光有通用字频也不够：「铣」「螺」「镗」在通用语料里排名很靠后，可车间天天说
    「龙门铣」「螺纹孔」。所以 `gen_zh_subset.py` 里带一份 `DOMAIN_WORDS`，
    领域字优先占位，从字频末位等量替换——**总字数不变，体积不变**。
    加词就是加字，改完重跑即可。
- 2048 字之外的字在屏上是**空白**：生僻字、人名、部分专业缩写都会缺。这是 AOT 方案的
  硬限制，不是 bug。真要全覆盖只能上运行时 FreeType + 完整字体（整份字体进 PSRAM），
  留到后面的里程碑，别在这里硬塞。

## 实测过的坑

| 现象 | 原因 |
|---|---|
| 屏上某个常用字是空框 | 该字不在字符集里。**先查字符集，再怀疑渲染**：`python -c "…'午' in charset…"` |
| 中文句子显不全 | 不是字体问题，是 label 只有一行、宽 384 px ≈ 21 个汉字（见 `app_ui/README.md`） |
| 改了字符集但屏上没变 | 只改了 `zh_charset.txt` 没重裁子集字体 / 没重编固件 |

## 产物

| 文件 | 作用 |
|---|---|
| `components/app_ui/ui/fonts/zh_charset.txt` | UTF-8 字符语料，场景里用 `font_charset_file` 引用 |
| `components/app_ui/ui/fonts/NotoSansSC-Regular.subset.ttf` | 只有上述字符的静态子集字体，场景里用 `font` 引用 |

**两者必须由同一次运行生成。** 字符集里有而字体里没有 → `gspc` 报缺字形；反过来只会白占体积。
所以不要手工改 `zh_charset.txt`。

## 重新生成

需要一个完整的 Noto Sans SC（SIL OFL 1.1）。仓库里**不放**完整字体（可变字体 17 MB），
自己下载一份，比如 Google Fonts 的 `NotoSansSC[wght].ttf` 或系统里的
`C:/Windows/Fonts/NotoSansSC-VF.ttf`：

```bash
pip install wordfreq fonttools
python tools/fonts/gen_zh_subset.py --source /path/to/NotoSansSC-VF.ttf
```

改 `--hanzi` 可以调字数（会同步改两个产物）。改完必须重新编译并**检查分区占用**：

```bash
gspc build components/app_ui/ui/main.json -o /tmp/uibuild --platform-soc esp32s31 --psram
# 看 font_bytes：加上别的东西必须 < 1048576
```

## 许可

`NotoSansSC-Regular.subset.ttf` 是 Noto Sans SC 的子集，遵循 **SIL Open Font License 1.1**，
许可证原文见同目录 `OFL.txt`。子集字体属于 OFL 允许的修改与再分发形式，保留原名称与许可证即可。
