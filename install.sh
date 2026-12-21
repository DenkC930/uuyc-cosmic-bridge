#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${UUYC_COSMIC_BRIDGE_REPO:-https://github.com/DenkC930/uuyc-cosmic-bridge.git}"
INSTALL_DIR="/usr/local/lib/uuyc-cosmic-bridge"
DROPIN_DIR="/etc/systemd/system/uuyc.service.d"
DROPIN_FILE="${DROPIN_DIR}/zz-cosmic-bridge.conf"
UDEV_RULE="/etc/udev/rules.d/70-uuyc-uinput.rules"
MODULES_CONF="/etc/modules-load.d/uuyc-uinput.conf"
USER_UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
USER_UNIT_FILE="${USER_UNIT_DIR}/uuyc-cosmic-bridge.service"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

info()  { printf "${BLUE}[INFO]${NC} %s\n" "$*"; }
ok()    { printf "${GREEN}[ OK ]${NC} %s\n" "$*"; }
warn()  { printf "${YELLOW}[WARN]${NC} %s\n" "$*"; }
error() { printf "${RED}[ERR ]${NC} %s\n" "$*" >&2; }

if [[ "$(id -u)" -eq 0 ]]; then
    error "请以普通桌面用户身份运行 ./install.sh（不要加 sudo），脚本会在需要系统权限的步骤自动调用 sudo。"
    exit 1
fi

# Support both local `./install.sh` and remote `curl ... | bash`
TMP_CLONE=""
TMP_BUILD=""
cleanup() {
    [[ -n "$TMP_CLONE" && -d "$TMP_CLONE" ]] && rm -rf "$TMP_CLONE"
    [[ -n "$TMP_BUILD" && -d "$TMP_BUILD" ]] && rm -rf "$TMP_BUILD"
}
trap cleanup EXIT

SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

if [[ -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/bridge/mutter_cosmic_bridge.py" ]]; then
    SRC_DIR="$SCRIPT_DIR"
else
    info "未检测到本地源码目录，正在从 GitHub 克隆仓库..."
    if ! command -v git >/dev/null 2>&1; then
        error "缺少 git，请先安装 git 或手动克隆仓库后运行 ./install.sh"
        exit 1
    fi
    TMP_CLONE="$(mktemp -d)"
    git clone --depth 1 "$REPO_URL" "$TMP_CLONE"
    SRC_DIR="$TMP_CLONE"
fi

# 1. Check COSMIC environment
if ! command -v cosmic-randr >/dev/null 2>&1; then
    warn "未找到 cosmic-randr。本工具面向 COSMIC Wayland 桌面环境（如 Pop!_OS 24.04/26.04）。"
fi

if [[ "${XDG_CURRENT_DESKTOP:-}" != *COSMIC* && "${XDG_SESSION_TYPE:-}" != "wayland" ]]; then
    warn "当前会话环境: XDG_SESSION_TYPE=${XDG_SESSION_TYPE:-unknown}, XDG_CURRENT_DESKTOP=${XDG_CURRENT_DESKTOP:-unknown}"
fi

# 2. Check / install build & runtime dependencies
MISSING_APT=()
if ! command -v gcc >/dev/null 2>&1; then
    MISSING_APT+=(gcc libc6-dev)
fi
if ! command -v python3 >/dev/null 2>&1; then
    MISSING_APT+=(python3)
fi
if ! python3 -c 'import gi; gi.require_version("Gio","2.0"); gi.require_version("GLib","2.0"); from gi.repository import Gio, GLib' >/dev/null 2>&1; then
    MISSING_APT+=(python3-gi gir1.2-glib-2.0)
fi

if [[ ${#MISSING_APT[@]} -gt 0 ]]; then
    info "检测到缺少依赖: ${MISSING_APT[*]}"
    if command -v apt-get >/dev/null 2>&1; then
        info "正在通过 apt-get 安装依赖..."
        sudo apt-get update
        sudo apt-get install -y "${MISSING_APT[@]}"
    elif command -v pacman >/dev/null 2>&1; then
        error "请先安装依赖: sudo pacman -S --needed base-devel python python-gobject"
        exit 1
    elif command -v dnf >/dev/null 2>&1; then
        error "请先安装依赖: sudo dnf install gcc python3 python3-gobject"
        exit 1
    else
        error "请手动安装 gcc、python3 与 PyGObject (gi) 后重试。"
        exit 1
    fi
fi
ok "编译与运行依赖检查通过"

# 3. Compile LD_PRELOAD shims locally
TMP_BUILD="$(mktemp -d)"
info "正在编译 wayland_env_shim.so 与 pw_format_shim.so..."
gcc -shared -fPIC -O2 -Wall -Wextra \
    -DPW_SHIM_PATH="\"${INSTALL_DIR}/pw_format_shim.so\"" \
    "${SRC_DIR}/bridge/wayland_env_shim.c" \
    -o "${TMP_BUILD}/wayland_env_shim.so" -ldl
gcc -shared -fPIC -O2 -Wall -Wextra \
    "${SRC_DIR}/bridge/pw_format_shim.c" \
    -o "${TMP_BUILD}/pw_format_shim.so" -ldl
ok "垫片编译完成"

# 4. Collect any existing LD_PRELOAD entries from other uuyc.service.d drop-ins
#    (e.g. deepin-lightdm-xauth.conf shipped by some uuyc packages) so we chain rather than break them.
EXTRA_PRELOADS=()
if [[ -d "$DROPIN_DIR" ]]; then
    while IFS= read -r conf_file; do
        [[ "$(basename "$conf_file")" == "zz-cosmic-bridge.conf" ]] && continue
        while IFS= read -r line; do
            val="${line#*LD_PRELOAD=}"
            val="${val%\"}"
            val="${val#\"}"
            val="${val%\'}"
            val="${val#\'}"
            IFS=':' read -ra parts <<< "$val"
            for p in "${parts[@]}"; do
                [[ -z "$p" || "$p" == "${INSTALL_DIR}/wayland_env_shim.so" ]] && continue
                if [[ -f "$p" ]]; then
                    EXTRA_PRELOADS+=("$p")
                fi
            done
        done < <(grep -E '^[[:space:]]*Environment=.*LD_PRELOAD=' "$conf_file" 2>/dev/null || true)
    done < <(find "$DROPIN_DIR" -maxdepth 1 -type f -name '*.conf' 2>/dev/null | sort)
fi

PRELOAD_CHAIN="${INSTALL_DIR}/wayland_env_shim.so"
for extra in "${EXTRA_PRELOADS[@]}"; do
    if [[ ":${PRELOAD_CHAIN}:" != *":${extra}:"* ]]; then
        PRELOAD_CHAIN="${PRELOAD_CHAIN}:${extra}"
    fi
done

# 5. Install system files (bridge, udev rule, modules-load, systemd drop-in)
info "正在安装桥接文件与系统配置（需要 sudo 权限）..."
sudo install -d -m 755 "$INSTALL_DIR" "$DROPIN_DIR"
sudo install -m 755 "${SRC_DIR}/bridge/mutter_cosmic_bridge.py" "${INSTALL_DIR}/mutter_cosmic_bridge.py"
sudo install -m 644 "${SRC_DIR}/bridge/uinput_device.py"        "${INSTALL_DIR}/uinput_device.py"
sudo install -m 644 "${SRC_DIR}/bridge/wayland_env_shim.c"      "${INSTALL_DIR}/wayland_env_shim.c"
sudo install -m 755 "${TMP_BUILD}/wayland_env_shim.so"          "${INSTALL_DIR}/wayland_env_shim.so"
sudo install -m 644 "${SRC_DIR}/bridge/pw_format_shim.c"        "${INSTALL_DIR}/pw_format_shim.c"
sudo install -m 755 "${TMP_BUILD}/pw_format_shim.so"            "${INSTALL_DIR}/pw_format_shim.so"

sudo install -m 644 "${SRC_DIR}/packaging/70-uuyc-uinput.rules" "$UDEV_RULE"
sudo install -m 644 "${SRC_DIR}/packaging/uuyc-uinput.conf"     "$MODULES_CONF"

sudo tee "$DROPIN_FILE" >/dev/null <<EOF
[Service]
Environment="LD_PRELOAD=${PRELOAD_CHAIN}"
EOF
sudo chmod 644 "$DROPIN_FILE"

sudo modprobe uinput 2>/dev/null || true
sudo udevadm control --reload-rules
sudo udevadm trigger /dev/uinput 2>/dev/null || true
sudo systemctl daemon-reload
ok "系统文件、udev 规则与 uuyc.service drop-in 安装完成"

# 6. Install & start user bridge service
info "正在配置并启动用户态服务 uuyc-cosmic-bridge.service..."
mkdir -p "$USER_UNIT_DIR"
install -m 644 "${SRC_DIR}/packaging/uuyc-cosmic-bridge.service" "$USER_UNIT_FILE"
systemctl --user daemon-reload
systemctl --user enable uuyc-cosmic-bridge.service
systemctl --user restart uuyc-cosmic-bridge.service
sleep 1

# 7. Restart uuyc.service if installed
UUYC_INSTALLED=0
if systemctl list-unit-files uuyc.service --no-legend 2>/dev/null | grep -q '^uuyc\.service'; then
    UUYC_INSTALLED=1
    info "检测到 uuyc.service，正在重启网易 UU 远程后台服务..."
    sudo systemctl restart uuyc.service
    sleep 2
else
    warn "未检测到 uuyc.service。请先从 https://uuyc.163.com 安装网易 UU 远程 Linux 版，然后执行：sudo systemctl restart uuyc.service"
fi

# 8. Post-install verification
echo ""
info "正在执行安装自检..."
PASS=1

if systemctl --user is-active --quiet uuyc-cosmic-bridge.service; then
    ok "uuyc-cosmic-bridge.service: active"
else
    error "uuyc-cosmic-bridge.service 未运行，请查看: journalctl --user -u uuyc-cosmic-bridge.service -n 30"
    PASS=0
fi

if [[ -S "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/wayland-uuyc" ]]; then
    ok "Wayland 身份校验 socket 就绪: ${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/wayland-uuyc"
else
    error "未找到 wayland-uuyc socket"
    PASS=0
fi

if [[ -w /dev/uinput ]]; then
    ok "/dev/uinput 当前用户可写（键鼠注入就绪）"
else
    warn "/dev/uinput 当前不可写，请检查: getfacl /dev/uinput"
fi

if busctl --user list 2>/dev/null | grep -q 'org\.gnome\.Mutter\.ScreenCast'; then
    ok "D-Bus 接口已注册: org.gnome.Mutter.{DisplayConfig,RemoteDesktop,ScreenCast}"
else
    warn "未在用户 D-Bus 上检测到 org.gnome.Mutter.ScreenCast"
    PASS=0
fi

if [[ "$UUYC_INSTALLED" -eq 1 ]]; then
    if systemctl is-active --quiet uuyc.service; then
        ok "uuyc.service: active"
        SERVER_PID="$(pgrep -x uuyc_server | head -n 1 || true)"
        if [[ -n "$SERVER_PID" ]]; then
            SERVER_ENV="$(sudo sh -c "tr '\0' '\n' < /proc/${SERVER_PID}/environ" 2>/dev/null || true)"
            if grep -q '^WAYLAND_DISPLAY=wayland-uuyc$' <<< "$SERVER_ENV"; then
                ok "uuyc_server WAYLAND_DISPLAY=wayland-uuyc 已生效 (PID=${SERVER_PID})"
            else
                warn "未在 uuyc_server 环境中检测到 WAYLAND_DISPLAY=wayland-uuyc (PID=${SERVER_PID})"
                PASS=0
            fi
            if grep -q 'pw_format_shim\.so' <<< "$SERVER_ENV"; then
                ok "uuyc_server pw_format_shim.so 已注入 (PID=${SERVER_PID})"
            else
                warn "未在 uuyc_server 环境中检测到 pw_format_shim.so (PID=${SERVER_PID})"
                PASS=0
            fi
        fi
    else
        error "uuyc.service 未运行"
        PASS=0
    fi
fi

echo ""
if [[ "$PASS" -eq 1 ]]; then
    ok "安装全部完成！现在可以直接打开网易 UU 远程并用手机/电脑连接本机（无需切 X11、无需重启、免弹窗）。"
else
    warn "安装已完成，但部分自检项未通过，请查看上面的提示或运行："
    echo "  journalctl --user -u uuyc-cosmic-bridge.service -n 50 --no-pager"
fi
