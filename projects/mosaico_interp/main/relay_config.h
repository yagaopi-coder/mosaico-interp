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
