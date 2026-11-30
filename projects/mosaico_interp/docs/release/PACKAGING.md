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
发布前把它移走，让构建退回到 `relay_config.h` 里的 `relay.example.com` 占位值
（设备靠 UDP 8781 自动发现找到中继），打完包再放回去重建。

**2. ccache 会复用旧对象。**
第 1 步里把 `relay_config.local.h` 移走再放回，文件 mtime 和大小都没变，
ccache 直接命中旧对象——固件里还是旧地址，但字节数对不上才能发现。
所以这一步必须 `CCACHE_DISABLE=1` 重建，并复核
`b"111.111.111" in ota_0.bin` 的结果。

## Windows 上做不出双语字形

字形生成要 `libraqm`。Windows 上补它要拖 harfbuzz → cairo/glib/icu 一整串依赖，
不值得。当前做法是把打包输入传到一台装了 `libraqm` 的 Linux 机器上跑
`project package`，再把 ZIP 取回来；上传在本机做即可（上传只校验不改包）。
Linux 侧系统 Python 受 PEP 668 保护，用 `python3 -m venv --system-site-packages` 建一个
venv 继承已有的 freetype/Pillow，再补装 `zeroconf`。
