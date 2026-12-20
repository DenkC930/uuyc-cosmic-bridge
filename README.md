# uuyc-cosmic-bridge

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Desktop: COSMIC Wayland](https://img.shields.io/badge/Desktop-COSMIC%20Wayland-48b9c7.svg)](https://system76.com/cosmic)
[![Capture: PipeWire DMA-BUF](https://img.shields.io/badge/Capture-PipeWire%20DMA--BUF-brightgreen.svg)]()
[![Mode: Unattended](https://img.shields.io/badge/Mode-Unattended%20%E6%97%A0%E4%BA%BA%E5%80%BC%E5%AE%88-orange.svg)]()

**让 网易 UU 远程（`uuyc`）在 Pop!\_OS / COSMIC (Wayland) 桌面下直接作为无人值守被控端流畅运行。**

*A lightweight GNOME Mutter → COSMIC Wayland D-Bus & PipeWire compatibility bridge for NetEase UU Remote (`uuyc`), enabling zero-copy DMA-BUF screen capture, unattended access without share dialogs, and full fractional-scaling support on Pop!\_OS / COSMIC — without switching to X11 or rebooting.*

---

## 为什么需要它？

网易 UU 远程官方 Linux 被控端（`uuyc_server`）在 Wayland 下**硬编码依赖 GNOME Mutter 私有 D-Bus 接口**（`org.gnome.Mutter.{DisplayConfig,ScreenCast,RemoteDesktop}`），因此在 **Pop!\_OS + COSMIC (Wayland)** 上直接远程连接会依次遇到三个致命问题：

1. **报错 `-1: native capture target is unavailable`**：COSMIC 使用自研合成器 `cosmic-comp` 与标准 `xdg-desktop-portal-cosmic`，不提供 `org.gnome.Mutter.*` 接口，且 `uuyc_server` 会通过 `SO_PEERCRED` 校验 Wayland socket 与 D-Bus 拥有者 PID 一致。
2. **开启分数缩放（如 125% / 150%）后依然报错 `native capture target is unavailable`**：`uuyc_server` 内部会将 `Stream.Parameters["size"]` 乘以 `DisplayConfig` 的 `scale` 后与显示器物理分辨率严格比对（`unsupported_target_geometry`），导致分数缩放下几何校验必然失败。
3. **连上后永久卡在「正在传输画面」**：COSMIC 的 `cosmic-screencast` PipeWire 节点输出固定帧率（如 `framerate = 60/1`），而 `uuyc_server` 请求固定 `framerate = 0/1`，PipeWire SPA 格式求交返回空集（`no more output formats`）并陷入死循环。

**`uuyc-cosmic-bridge` 在不修改官方 `uuyc` 二进制文件、不切换 X11、不重启桌面的前提下，一次性彻底解决上述全部问题。**

---

## 核心特性

- **零入侵**：不改动 `/opt/uuyc` 任何官方文件，随时可通过 `./uninstall.sh` 一键干净卸载。
- **免弹窗无人值守**：通过 `org.freedesktop.impl.portal.desktop.cosmic` 的 `("COSMIC", 1, ...)` `restore_data` 静默拉起 PipeWire 视频流，远程连入**无需在电脑端手动点「共享屏幕」**。
- **零拷贝 DMA-BUF 硬件直连**：仅在 PipeWire 协商阶段放宽固定 `framerate = 0/1` 约束，保留原生 `BGRA` DMA-BUF 链路，2K/60Hz+ 流畅低延迟、CPU 占用极低。
- **完美兼容分数缩放**：本地 COSMIC 可继续保持 125% / 150% / 175% 缩放，手机/电脑端远控画质保持原生分辨率且绝对坐标点击 1:1 精准无偏移。
- **开机自启 & 零 sudo 运行**：桥接服务作为普通用户 systemd 服务随桌面自动启动，通过 udev `uaccess` 规则直接读写 `/dev/uinput` 注入键鼠事件。
- **安全兼容现有 drop-in**：`install.sh` 会自动检测 `/etc/systemd/system/uuyc.service.d/` 中已有的 `LD_PRELOAD` 配置（如官方包自带的 `deepin-lightdm-xauth.conf`）并链式拼接，不会互相覆盖。

---

## 快速安装

### 前置条件
1. 已安装并登录 **网易 UU 远程 Linux 版**（官网：[uuyc.163.com](https://uuyc.163.com)）。
2. 运行在 **COSMIC Wayland** 桌面环境（如 Pop!\_OS 24.04 / 26.04 LTS，具备 `cosmic-randr` 与 `xdg-desktop-portal-cosmic`）。

### 方式一：克隆后安装（推荐）

```bash
git clone https://github.com/DenkC930/uuyc-cosmic-bridge.git
cd uuyc-cosmic-bridge
./install.sh
```

### 方式二：一行命令安装

```bash
curl -fsSL https://raw.githubusercontent.com/DenkC930/uuyc-cosmic-bridge/main/install.sh | bash
```

> **注意**：请以**普通桌面用户**身份直接运行 `./install.sh`（**不要**使用 `sudo ./install.sh`），脚本仅在安装系统配置和重启 `uuyc.service` 时自动请求 `sudo`。

安装完成并看到自检全部 `[ OK ]` 后，**无需重启电脑**，直接用手机或电脑端网易 UU 远程连接本机即可！

---

## 工作原理

```mermaid
flowchart LR
    Phone["📱 手机 / 远控端"] <--> UUYC["uuyc_server\n(LD_PRELOAD: pw_format_shim.so)"]
    UUYC -- "1. SO_PEERCRED 校验\nWAYLAND_DISPLAY=wayland-uuyc" --> Bridge["uuyc-cosmic-bridge\n(mutter_cosmic_bridge.py)"]
    UUYC -- "2. org.gnome.Mutter.*\nDisplayConfig / ScreenCast / RemoteDesktop" --> Bridge
    Bridge -- "cosmic-randr list --kdl\n(scale=1.0 规避分数缩放误差)" --> RandR["COSMIC 显示拓扑"]
    Bridge -- "COSMIC v1 restore_data\n静默无弹窗拉流" --> Portal["xdg-desktop-portal-cosmic"]
    Portal -- "PipeWire node_id\nBGRA DMA-BUF @ 60Hz" --> PW["PipeWire"]
    PW -- "pw_format_shim 去除固定 0/1 帧率\n零拷贝 DMA-BUF 直连" --> UUYC
    Bridge -- "虚拟键盘 + 绝对/相对鼠标" --> UInput["/dev/uinput → cosmic-comp"]
```

核心由 4 个极简组件组成：
1. **[bridge/mutter_cosmic_bridge.py](bridge/mutter_cosmic_bridge.py)**：用户态 D-Bus 桥接服务，实现 `org.gnome.Mutter.{DisplayConfig,ScreenCast,RemoteDesktop}`，调用 `cosmic-randr` 获取物理分辨率并通过 `xdg-desktop-portal-cosmic` 静默创建 PipeWire 视频流；同时监听 `$XDG_RUNTIME_DIR/wayland-uuyc` 通过 `SO_PEERCRED` 校验。
2. **[bridge/uinput_device.py](bridge/uinput_device.py)**：纯 Python `/dev/uinput` 控制器，创建虚拟键盘与绝对/相对指针，支持点击、拖拽、滚轮、快捷键及连入自动唤醒首帧。
3. **[bridge/wayland_env_shim.c](bridge/wayland_env_shim.c)**：通过 systemd drop-in 仅作用于 `uuyc.service`，在 `uuyc_service` `execve` 启动 `uuyc_server` 时注入 `WAYLAND_DISPLAY=wayland-uuyc` 与 `LD_PRELOAD=.../pw_format_shim.so`，对系统其余进程零影响。
4. **[bridge/pw_format_shim.c](bridge/pw_format_shim.c)**：拦截 `uuyc_server` 的 `pw_stream_connect` / `pw_stream_update_params`（同时覆盖 PLT 与 `dlopen`+`dlsym` 路径），从 `SPA_PARAM_EnumFormat` POD 中移除固定的 `SPA_FORMAT_VIDEO_framerate = 0/1` 属性，使其与 COSMIC 固定帧率（60/120/144/180Hz）直接协商出 DMA-BUF 流。

---

## 已测试环境

| 项目 | 版本 / 配置 |
| --- | --- |
| 操作系统 | Pop!\_OS 26.04 LTS (Ubuntu 26.04 base) |
| 桌面环境 | COSMIC Desktop (Wayland, `cosmic-comp`) |
| Portal | `xdg-desktop-portal-cosmic` 1.12.x |
| PipeWire | 1.6.x |
| 网易 UU 远程 | `uuyc` 4.50.0.7156-1 |
| 显示器测试 | 2560×1440 @ 60Hz，150% 分数缩放，AMD GPU DMA-BUF |

---

## 常见问题排查

### 查看桥接实时日志
```bash
journalctl --user -u uuyc-cosmic-bridge.service -f
```
正常连接时应能看到：
```text
[uuyc-cosmic-bridge] RemoteDesktop session created: /org/gnome/Mutter/RemoteDesktop/Session/u1
[uuyc-cosmic-bridge] ScreenCast.RecordMonitor: connector='DP-3' props={'cursor-mode': 2}
[uuyc-cosmic-bridge] PipeWire stream ready: node_id=... (2560x1440, connector=DP-3)
[uuyc-cosmic-bridge] First NotifyPointerMotionAbsolute: ...
```

### 能看到画面但键鼠无法操作
检查当前用户是否有 `/dev/uinput` 读写权限（应能看到 `user:<你的用户名>:rw-`）：
```bash
getfacl /dev/uinput
```
如无权限，重新触发 udev 并重启桥接服务：
```bash
sudo udevadm control --reload-rules && sudo udevadm trigger /dev/uinput
systemctl --user restart uuyc-cosmic-bridge.service
```

### CapsLock / NumLock 不同步、卡在大写或按一下就失效
本桥接已实现 `CapsLockState` / `NumLockState` D-Bus 属性（通过虚拟键盘 `EV_LED` 与 `/sys/class/leds` 同步），`uuyc_server` 可以正常下发锁定键切换。

但如果被控端同时运行 **`fcitx5`**（或其他通过 `zwp_virtual_keyboard_v1` 更新 keymap 的输入法），可能会遇到 **`cosmic-comp` 的已知上游 Bug（[`pop-os/cosmic-comp#3176`](https://github.com/pop-os/cosmic-comp/issues/3176) / `Smithay#2221`）**：
- `cosmic-comp` 在重建虚拟键盘 XKB 状态时未保留锁定修饰键（CapsLock / NumLock），导致：
  - 切换输入法后 CapsLock 被强制重置为小写；
  - CapsLock 变为大写后可能反弹卡住（`1 → 0 → 1`）；
  - NumLock 开启后输入一个数字即被清零失效。
- **临时规避**：
  - 使用 `Shift + 字母` 输入大写、主键盘上方数字键输入数字；
  - 或在无需中文输入时临时退出 `fcitx5`（`pkill fcitx5`，恢复时运行 `fcitx5 -d`）；
  - **根治**：升级包含 `cosmic-comp#3176` 修复的 `cosmic-comp` 版本。

### 更新网易 UU 远程（`uuyc`）之后失效
如果官方包更新覆盖了 systemd drop-in，重新执行一次 `./install.sh` 即可恢复。

### 开启 PipeWire 垫片调试输出
如需确认 `pw_format_shim.so` 是否生效，可在 `uuyc` 服务中临时设置环境变量 `UUYC_PW_SHIM_DEBUG=1` 查看 stderr 输出，或用 `pw-mon` 观察 `cosmic-screencast` 与 `uuyc_server` 的链接状态。

---

## 卸载

```bash
./uninstall.sh
```
脚本会自动停止并移除用户服务、删除 `/usr/local/lib/uuyc-cosmic-bridge`、清理 systemd drop-in 与 udev 规则，并重启 `uuyc.service` 恢复默认状态。

---

## 致谢

- 架构设计与 `/dev/uinput` 驱动思路源自 [Doveforever/uuyc-hyprland-bridge](https://github.com/Doveforever/uuyc-hyprland-bridge)（MIT License），在此基础上针对 COSMIC Wayland（`cosmic-randr` KDL、`xdg-desktop-portal-cosmic` v1 `restore_data`、分数缩放几何校验、PipeWire 帧率 SPA POD 垫片）进行了完整适配。

## License

[MIT License](LICENSE)
