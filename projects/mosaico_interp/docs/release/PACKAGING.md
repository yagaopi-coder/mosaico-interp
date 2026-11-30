# 打包发布备忘（维护者）

这份文件**不进发布包**——`mosaico-ideas.json` 只声明了 `docs/release/README.md`，
其它文件不会被 `project package` 收进去。

## 流程

```bash
python projects/mosaico_interp/tools/security/scan_secrets.py .
python mosaico.py project package --project projects/mosaico_interp --output dist/release.zip
python mosaico.py project validate dist/release.zip --json
python mosaico.py project upload dist/release.zip --create --yes --json   # 或 --update <public_id>
```

`--create` 只产生草稿。**六位 idea 号（application code）是审核通过、正式发布时由云端分配的**，
草稿回执里 `app_number` 为 null 属正常。

## 两个必踩的坑

**1. 发出去的固件不能带本机内网地址。**
`main/relay_config.local.h` 是不入库的本地文件，里面的地址会被编进 `ota_0.bin`。
发布前把它**替换成占位内容**（不是删掉，见第 2 条），让构建用上
`relay.example.com`（设备靠 UDP 8781 自动发现找到中继），打完包再还原。

**2. 不要"把文件移走再放回"，也别信退出码。**
移走文件会让 ninja 直接报 `missing and no known rule to make it`（`main.c.obj`
把它登记成输入），构建其实没跑成，但旧的 `.irisfw` 还在原地——用 `*>` 把输出
吞掉时，看到的只是一个"大小没变"的成功。2026-11-30 就这么放过去一版带
`111.111.111.x` 的固件，直到解包 `ota_0.bin` 才发现。

正确做法：备份 → 把 `.h` 的内容改成占位值 → 删掉
`build/esp-idf/main/CMakeFiles/__idf_main.dir/main.c.obj` → `CCACHE_DISABLE=1`
重建 → **解包 `.irisfw` 里的 `ota_0.bin` 用字节搜索复核**：

```python
d = open("ota_0.bin", "rb").read()
assert d.count(b"111.111.111") == 0 and d.count(b"relay.example.com") == 1
```

两个版本的字节数只差 9（占位 2697334 / 带内网地址 2697325），这也是唯一旁证。
仓库里同时留两份产物：`build/mosaico_interp-system-update.irisfw` 是发布版，
`...-update.dev.irisfw` 是带内网地址的开发版。

## Windows 上做不出双语字形

字形生成要 `libraqm`。Windows 上补它要拖 harfbuzz → cairo/glib/icu 一整串依赖，
不值得。当前做法是把打包输入传到一台装了 `libraqm` 的 Linux 机器上跑
`project package`，再把 ZIP 取回来；上传在本机做即可（上传只校验不改包）。
Linux 侧系统 Python 受 PEP 668 保护，用 `python3 -m venv --system-site-packages` 建一个
venv 继承已有的 freetype/Pillow，再补装 `zeroconf`。
