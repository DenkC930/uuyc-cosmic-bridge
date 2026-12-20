#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="/usr/local/lib/uuyc-cosmic-bridge"
DROPIN_FILE="/etc/systemd/system/uuyc.service.d/zz-cosmic-bridge.conf"
UDEV_RULE="/etc/udev/rules.d/70-uuyc-uinput.rules"
MODULES_CONF="/etc/modules-load.d/uuyc-uinput.conf"
USER_UNIT_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/uuyc-cosmic-bridge.service"

BLUE='\033[0;34m'
GREEN='\033[0;32m'
RED='\033[0;31m'
NC='\033[0m'

info()  { printf "${BLUE}[INFO]${NC} %s\n" "$*"; }
ok()    { printf "${GREEN}[ OK ]${NC} %s\n" "$*"; }
error() { printf "${RED}[ERR ]${NC} %s\n" "$*" >&2; }

if [[ "$(id -u)" -eq 0 ]]; then
    error "请以普通桌面用户身份运行 ./uninstall.sh（不要加 sudo）。"
    exit 1
fi

info "正在停止并禁用用户态服务 uuyc-cosmic-bridge.service..."
systemctl --user disable --now uuyc-cosmic-bridge.service 2>/dev/null || true
rm -f "$USER_UNIT_FILE"
rm -f "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/wayland-uuyc"
systemctl --user daemon-reload

info "正在清理系统安装文件与 systemd drop-in（需要 sudo 权限）..."
sudo rm -f "$DROPIN_FILE" "$UDEV_RULE" "$MODULES_CONF"
sudo rm -rf "$INSTALL_DIR"
sudo udevadm control --reload-rules 2>/dev/null || true
sudo systemctl daemon-reload

if systemctl list-unit-files uuyc.service --no-legend 2>/dev/null | grep -q '^uuyc\.service'; then
    info "正在重启 uuyc.service 恢复默认环境..."
    sudo systemctl restart uuyc.service || true
fi

ok "uuyc-cosmic-bridge 已完全卸载。"
