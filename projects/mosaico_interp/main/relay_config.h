// SPDX-License-Identifier: Apache-2.0
#pragma once

/* 中继地址。
 *
 * 仓库里只保留占位值：真实的内网地址/主机名不进版本库（CHARTER §4）。
 * 本机调试时在同目录放一个 relay_config.local.h（已被 .gitignore 忽略）：
 *
 *     #define APP_RELAY_HOST "relay.local"
 *     #define APP_RELAY_PORT 8780
 */
#if defined(__has_include)
#  if __has_include("relay_config.local.h")
#    include "relay_config.local.h"
#  endif
#endif

#ifndef APP_RELAY_HOST
#define APP_RELAY_HOST "relay.example.com"
#endif

#ifndef APP_RELAY_PORT
#define APP_RELAY_PORT 8780
#endif

/* 中继口令。中继一旦放在公网上（而不是同网段的机器），8780 就是裸 TCP，
 * 没有口令等于谁扫到都能用你的识别和翻译额度。
 * 仓库里留空：空串 = 不带口令，只适合局域网部署。
 * 真值同样写进 relay_config.local.h（不入库），中继侧用
 * MOSAICO_RELAY_TOKEN 或 --token 配同一串。 */
#ifndef APP_RELAY_TOKEN
#define APP_RELAY_TOKEN ""
#endif
