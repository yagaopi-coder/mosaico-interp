// SPDX-License-Identifier: Apache-2.0
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

/**
 * 把设备接到 Wi-Fi（STA）。
 *
 * 这一层存在的唯一理由：主应用里没有任何东西会替我们初始化 lwIP。Vibe Mode 的
 * factory_network 属于恢复镜像，主应用启动时并不存在，所以在这一层之前调用
 * socket() 会直接踩 lwIP 的 "Invalid mbox" 断言复位（tcpip_init 没跑过）。
 *
 * - 凭据来自 NVS（Vibe Mode 写入的那一份），只在本函数内使用并随即擦除。
 * - 事件订阅在 esp_wifi_start() 之前完成，避免漏掉 STA_START。
 * - 断线自动重连，退避 2 s，不无限堆栈、不阻塞调用者。
 * - 省电模式强制关闭：M1 的 1.5 s 预算里，PS 带来的几百毫秒抖动不能接受。
 *
 * 本函数不阻塞等 IP；需要等 IP 的调用 app_network_wait_ip()。
 * 重复调用是安全的（幂等），返回第一次的结果。
 */
esp_err_t app_network_start(void);

/**
 * 等拿到 IPv4 地址（GOT_IP）。timeout_ms 为 0 表示只看当前状态不等待。
 * 返回 ESP_OK 表示已就绪；ESP_ERR_TIMEOUT 表示超时仍未就绪。
 */
esp_err_t app_network_wait_ip(uint32_t timeout_ms);

/** 当前是否已拿到 IP。 */
bool app_network_ready(void);

/** 复制最近一次拿到的 IPv4 点分十进制文本；未就绪时写 "0.0.0.0"。 */
void app_network_ip_text(char *buf, uint32_t len);

#ifdef __cplusplus
}
#endif
