# unidrop

**在 Linux 上用一个设备列表收发多种互传协议。**

Linux 上不缺协议实现，缺的是一个把它们放在一起、共用同一份设备列表和同一套发送界面的东西：

| 协议 | Linux 上已有的部分 | unidrop 做什么 |
|---|---|---|
| AirDrop（AWDL） | [OWL](https://github.com/seemoo-lab/owl) 已经能用 nl80211 打开监听模式、切信道、注入帧 | 只做 mDNS 发现和把文件交给 OWL 的链路，**不碰网卡** |
| 安卓互传联盟（MTA v3） | 无 | 补协议：BLE GATT 换 P2P 凭据、Wi-Fi Direct 建链、WSS 传输 |
| LocalSend v2 | 无 | 补协议：组播发现 + HTTPS 传输 |
| 华为分享 | 已有独立实现（Huawei Cast） | 预留适配位 |

## 为什么不是把 nekodrop 移植过来

nekodrop 在 Windows 上必须自己接管网卡（UMDF 代理 + 用户态驱动），因为 Windows 的无线栈说不出 AWDL。
Linux 不需要这一步：内核的 mac80211 已经允许任意收发帧和换信道，OWL 就是这么做的。
所以这里**不做驱动、不做权限层、不做 BLE 广播**——那些是系统组件的事，重写一遍只会多一套要维护的东西。

这个项目只做上层：协议缺什么补什么，再给它们一个共同的路由层（一份设备表、一套转发规则）。

## 状态

诚实地说明哪些跑过、哪些只是写好了：

| 部分 | 状态 | 验证到哪一步 |
|---|---|---|
| LocalSend v2 | ✅ **可用** | 两个实例、真实 TLS、100 KB 文件字节一致；拒绝路径返回 403 且不落盘 |
| MTA v3 协议核心 | ✅ 已测 | 帧格式、ECDH+AES、GATT 载荷、收发对话（含跨端完整会话） |
| MTA v3 的 BLE 侧 | ⚠️ 未实机 | BlueZ D-Bus 绑定写好了，本机适配器能探测到，但没有跑过完整握手 |
| MTA v3 的 Wi-Fi Direct | ⚠️ 未实机 | `wpa_cli` 绑定写好了，本机 Wi-Fi 断开、`wpa_supplicant` 未连，无法验证 |
| AirDrop（经 OWL） | 🚧 未实现 | OWL 那侧是现成的，mDNS + 8771 的 AirDrop 服务层还没写 |
| 路由层 | ✅ 已测 | 跨协议合并设备、按协议取地址、规则中转 |
| 分发 | ✅ **可用** | tar.gz / 7z / 自解压包 / `install.sh` 都解包实跑过 |

**MTA 没有端到端跑通过**：它需要一块能开 Wi-Fi Direct 的网卡和一个开着一加互传的手机，
这台机器上前者被 `wpa_supplicant` 的状态挡住了。协议层是完整的，接入层需要真机验证。

## 安装

三种方式，都不需要 root（除了可选的系统级安装）：

```sh
# 1. 便携包，解压即用
tar xf unidrop-*.tar.gz && ./unidrop/bin/unidrop doctor

# 2. AppImage
./unidrop-*.AppImage doctor

# 3. 源码
./packaging/install.sh --user
```

## 用法

```sh
unidrop doctor          # 这台机器支持哪些协议，缺什么、为什么
unidrop discover        # 列出附近设备（所有已启用协议）
unidrop send FILE...    # 选设备发送
unidrop receive         # 接收（前台）
```

## 依赖

运行时只要 Python 3.10+ 和标准库；按协议启用额外的系统组件：

- LocalSend：无额外依赖（HTTPS 用标准库）
- MTA v3：BlueZ（BLE）、wpa_supplicant（Wi-Fi Direct）
- AirDrop：OWL 二进制

`unidrop doctor` 会逐项说明缺什么。

## 许可

GPL-2.0-only
