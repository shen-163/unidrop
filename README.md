# unidrop

**在 Linux 上用一个设备列表收发多种互传协议。**

Linux 上不缺协议实现，缺的是一个把它们放在一起、共用同一份设备列表和同一套发送界面的东西：

| 协议 | Linux 上已有的实现 | unidrop 做什么 |
|---|---|---|
| AirDrop（AWDL） | [owly](https://github.com/t4t5/owly)：`awdl0`、BLE 唤醒广播、mDNS、8770/8771 plist 握手全是它的 | 驱动它的 JSON CLI，把设备接进统一列表 |
| 安卓互传联盟（MTA v3） | [cattysend](https://github.com/Tinnci/cattysend)：BlueZ 握手 + NetworkManager 建 P2P 组 | 目前**取代**它：cattysend 的 CLI 和守护进程说不通话（见下），所以协议先在本项目里实现 |
| 华为分享 | [huawai-share-cast-linux](https://github.com/linanw/huawai-share-cast-linux)：纯局域网 UDP，不需要 P2P | 预留适配位（`Engine` 接口已核对过） |
| LocalSend v2 | 没有无头实现（官方是 Flutter GUI） | 本项目实现：组播发现 + HTTPS 传输 |

每个协议到底归谁、为什么这么分，写在 [docs/BACKENDS.md](docs/BACKENDS.md)。
一句话：**需要 `CAP_NET_ADMIN`、监听接口、P2P 组或 BLE 广播的，都不属于这个项目。**

### 关于 cattysend

它是 Linux 上最接近 MTA v3 的实现，本该是这层的后端。但现在驱动不了：

* `cattysend-daemon` 在 `$XDG_RUNTIME_DIR/cattysend.sock` 上跑的是 **gRPC**（tonic）；
* `cattysend-cli` 在同一个 socket 上说的是 **换行分隔 JSON**，而且 `Cargo.toml` 里没有任何 gRPC 依赖。

两半各自都通，中间不通。要接它只能链接 `cattysend-core`（Rust）或者自己实现 unix socket 上的 gRPC，两条路都和要求"免安装、免编译"的定位冲突。所以 MTA 暂时留在这里的纯 Python 实现；等那边 IPC 修好，这一层可以换后端而不动路由。

## 为什么不是把 nekodrop 移植过来

nekodrop 在 Windows 上必须自己接管网卡（UMDF 代理 + 用户态驱动），因为 Windows 的无线栈说不出 AWDL。
Linux 不需要这一步：内核的 mac80211 已经允许任意收发帧和换信道，[owly](https://github.com/t4t5/owly)（以及它的前身 OWL）就是这么做的。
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
| AirDrop（经 owly） | ✅ 适配层已测 | 用假 `owly` 跑通发现/来件/接受/拒绝/发送/收尾，含蓝牙唤醒与租约释放顺序 |
| AirDrop 真机 | ⚠️ 未实机 | 本机没装 owly（需要 Rust 1.88 编译），也没跑过真实 iPhone |
| 路由层 | ✅ 已测 | 跨协议合并设备、按协议取地址、规则中转 |
| 分发 | ✅ **可用** | tar.gz / 7z / 自解压包 / `install.sh` 都解包实跑过 |

**MTA 没有端到端跑通过**：它需要一块能开 Wi-Fi Direct 的网卡和一个开着一加互传的手机，
这台机器上前者被 `wpa_supplicant` 的状态挡住了。协议层是完整的，接入层需要真机验证。

**AirDrop 只有适配层验证过**：`owly` 不在本机（编译它要 Rust 1.88），
所以发现、来件、接受、发送这些路径是对着一个按 owly 文档实现的假二进制测的。
真机上还缺一步：装 owly、`owly radio up` 拿到租约。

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
unidrop doctor          # 这四种协议各自能不能跑，缺什么、为什么
unidrop discover        # 列出附近设备（所有已启用协议）
unidrop send FILE...    # 选设备发送
unidrop receive         # 接收（前台）
```

## 依赖

运行时只要 Python 3.10+ 和标准库；按协议启用额外的系统组件：

- LocalSend：无额外依赖（HTTPS 用标准库）
- AirDrop：`owly` 二进制（它自己管网卡和权限，见 [docs/BACKENDS.md](docs/BACKENDS.md)）
- MTA v3：BlueZ（BLE）、wpa_supplicant（Wi-Fi Direct）
- 华为分享：暂未接入

`unidrop doctor` 会逐项说明缺什么。

## 许可

GPL-2.0-only
