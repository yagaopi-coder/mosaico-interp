# app_network

把设备接到 Wi-Fi，并**保证 lwIP 已经初始化**——这是能调 `socket()` 的前提。

## 职责

- `esp_netif_init()` → 拉起 lwIP 的 `tcpip` 线程和 `tcpip_mbox`
- 默认事件循环、默认 STA 网卡
- 用 NVS 里的凭据（Vibe Mode 写入）连 Wi-Fi，断线自动重连（固定 2 s 退避）
- 对外只暴露一个信号：**有没有 IPv4 地址**

## 明确不做

- 不拨业务连接（那是 `app_transport`）
- 不做 DNS、不做业务重试语义
- 不写 NVS（`WIFI_STORAGE_RAM`，凭据唯一真相在 `app_config`）

## 为什么必须存在

主应用里没有任何东西会初始化 lwIP。Vibe / Recovery 镜像里的 `factory_network`
会打印 `factory_network: factory Wi-Fi connected: SSID=... IP=...`、跑 mDNS、
跑 `vibe_update_check` —— **那些都是恢复镜像那一次启动打的日志**，主应用启动后一条
都没有。少了 `esp_netif_init()`，第一次 `socket()` 会在 lwIP 内部断言：

```
assert failed: tcpip_send_msg_wait_sem  lwip/src/api/tcpip.c:454  (Invalid mbox)
```

复位原因 `ESP_RST_PANIC`(4)，且 panic 正文只走 UART，`iris logs` 抓不到。
详见 `docs/ARCHITECTURE.md` §12。

## 依赖

`esp_wifi` / `esp_netif` / `esp_event` / `esp_timer` / `freertos` / `app_config`

## 最小用法

```c
ESP_ERROR_CHECK(app_network_start());          /* 不阻塞，后台连 */

if (app_network_wait_ip(15000) != ESP_OK) {    /* 等 GOT_IP，可以只等不看 */
    /* 没网：音频仍可本地工作 */
}
if (app_network_ready()) {
    /* 现在调 socket() 才是安全的 */
}
```

## 线程模型

- `app_network_start()` 在 `app_main`（调用者任务）里同步跑完初始化，`esp_wifi_start()`
  一返回就返回，不等 IP。
- 事件回调跑在 **默认事件循环任务** 里，只做三件事：置/清事件位、打节流日志、
  启动一次性重连定时器。
- 重连定时器回调跑在 **esp_timer 任务** 里，只调 `esp_wifi_connect()`。
- `app_network_wait_ip()` 可以在任意任务里阻塞等待。

## 超时与错误契约

| 调用 | 何时返回错误 |
|---|---|
| `app_network_start` | 栈初始化 / 事件注册 / 凭据缺失 / `esp_wifi_start` 失败。已启动过则恒返回 `ESP_OK`（幂等） |
| `app_network_wait_ip` | `ESP_ERR_INVALID_STATE` = 还没 start；`ESP_ERR_TIMEOUT` = 超时仍无 IP |

## 资源归属

全局单例，进程生命周期内不释放。`esp_netif`、`esp_wifi`、事件循环、定时器句柄
都由 lwIP/驱动框架持有，本组件只在栈上暂存凭据并立刻清零。
