#!/usr/bin/env bash
# Roll back the experimental headed-browser Turnstile login from PR #4.
#
# Default (safe) behaviour:
#   - stops the running check-in service and timer temporarily;
#   - restores /opt/meowvps-checkin/meowvps_checkin.sh byte-for-byte to the
#     pre-experiment main commit (pinned + SHA-256 checked);
#   - removes the browser helper, requirements file, turnstilePatch, .venv;
#   - clears only the script's own login state (Cookies/session account);
#   - keeps /etc/meowvps-checkin.env and the systemd units/config unchanged;
#   - restores the timer's previous enabled/active state.
#
# Optional flags:
#   --purge-system-packages  Also purge top-level packages installed for the
#                            experiment: chromium / google-chrome-stable, xvfb,
#                            python3-venv, python3-pip (and apt auto-removes
#                            now-unused dependencies). Explicit opt-in because
#                            some of these may have existed before this change.
#   --pause-timer            Leave meowvps-checkin.timer stopped and disabled,
#                            so the restored old curl script does not keep
#                            hitting captcha_required every day.
#
# Usage:
#   curl -fsSL <pinned-raw-url>/cleanup-browser-login.sh | sudo bash -s -- --purge-system-packages --pause-timer
# or save it and run: sudo bash cleanup-browser-login.sh [flags]

set -Eeuo pipefail
umask 077

readonly APP_DIR="/opt/meowvps-checkin"
readonly STATE_DIR="/var/lib/meowvps-checkin"
readonly CONFIG_FILE="/etc/meowvps-checkin.env"
readonly SERVICE_UNIT="meowvps-checkin.service"
readonly TIMER_UNIT="meowvps-checkin.timer"
readonly ORIGINAL_COMMIT="a028827c17ed438356f6c11e3b5e219962aec337"
readonly ORIGINAL_URL="https://raw.githubusercontent.com/telly3e/meowvps-checkin/${ORIGINAL_COMMIT}/meowvps_checkin.sh"
# sha256 of git blob main:meowvps_checkin.sh at ORIGINAL_COMMIT (20893 bytes, LF).
readonly ORIGINAL_SHA256="6038ba0b290632aed646a179b9d2e0651cc014730aca22a49677912adea99ffa"

PURGE_SYSTEM_PACKAGES=0
PAUSE_TIMER=0
TEMP_DIR=""
TIMER_WAS_ENABLED=0
TIMER_WAS_ACTIVE=0

log() {
    printf '[meowvps-cleanup] %s\n' "$*"
}

die() {
    printf '[meowvps-cleanup] 错误：%s\n' "$*" >&2
    exit 1
}

usage() {
    sed -n '2,29p' "$0" | sed 's/^# \{0,1\}//'
}

cleanup_temp() {
    if [[ -n "$TEMP_DIR" && -d "$TEMP_DIR" ]]; then
        rm -rf -- "$TEMP_DIR"
    fi
}
trap cleanup_temp EXIT

for arg in "$@"; do
    case "$arg" in
        --purge-system-packages) PURGE_SYSTEM_PACKAGES=1 ;;
        --pause-timer) PAUSE_TIMER=1 ;;
        -h|--help) usage; exit 0 ;;
        *) die "未知参数：$arg（支持 --purge-system-packages、--pause-timer）" ;;
    esac
done

(( EUID == 0 )) || die "请使用 root 或 sudo 运行清理脚本。"
command -v systemctl >/dev/null 2>&1 || die "缺少 systemctl。"
command -v curl >/dev/null 2>&1 || die "缺少 curl。"
command -v sha256sum >/dev/null 2>&1 || die "缺少 sha256sum。"

if [[ ! -d "$APP_DIR" ]]; then
    die "安装目录不存在：$APP_DIR"
fi

# 1. Stop the active retry sleep / helper and prevent the timer firing mid-cleanup.
if systemctl is-enabled --quiet "$TIMER_UNIT" 2>/dev/null; then
    TIMER_WAS_ENABLED=1
fi
if systemctl is-active --quiet "$TIMER_UNIT" 2>/dev/null; then
    TIMER_WAS_ACTIVE=1
fi
log "停止正在运行的签到服务与定时器……"
systemctl stop "$SERVICE_UNIT" 2>/dev/null || true
systemctl stop "$TIMER_UNIT" 2>/dev/null || true

# 2. Fetch the exact original curl-only script before deleting anything.
TEMP_DIR="$(mktemp -d /tmp/meowvps-cleanup.XXXXXX)"
ORIGINAL_TMP="$TEMP_DIR/meowvps_checkin.sh"
log "下载清理前的原始签到脚本（main@${ORIGINAL_COMMIT:0:12}）……"
if ! curl --fail --silent --show-error --location \
    --connect-timeout 15 --max-time 90 \
    --proto '=https' --proto-redir '=https' \
    --user-agent 'meowvps-cleanup/1.0' \
    -o "$ORIGINAL_TMP" "$ORIGINAL_URL"; then
    die "原始签到脚本下载失败；尚未删除任何文件。请检查网络后重试。"
fi
actual_sha="$(sha256sum "$ORIGINAL_TMP" | awk '{print $1}')"
if [[ "$actual_sha" != "$ORIGINAL_SHA256" ]]; then
    die "原始签到脚本校验值不匹配（got $actual_sha）；尚未删除任何文件。"
fi
bash -n "$ORIGINAL_TMP" || die "原始签到脚本语法校验失败；尚未删除任何文件。"

# 3. Restore the pre-experiment script atomically-enough (same owner/mode as installer).
install -o root -g root -m 0755 "$ORIGINAL_TMP" "$APP_DIR/meowvps_checkin.sh"
log "已恢复原始纯 curl 签到脚本（SHA-256 $ORIGINAL_SHA256）。"

# 4. Remove every file/directory introduced by the Turnstile PR.
for path in \
    "$APP_DIR/meowvps_browser_login.py" \
    "$APP_DIR/requirements-browser.txt" \
    "$APP_DIR/turnstilePatch" \
    "$APP_DIR/.venv" \
    "$APP_DIR/__pycache__"; do
    if [[ -e "$path" || -L "$path" ]]; then
        rm -rf -- "$path"
        log "已删除：$path"
    fi
done

# 5. Remove only this script's own ephemeral login state. Configuration is kept.
for session_file in "$STATE_DIR/cookies.txt" "$STATE_DIR/session-account"; do
    if [[ -e "$session_file" || -L "$session_file" ]]; then
        rm -f -- "$session_file"
        log "已清除会话状态：$session_file"
    fi
done
log "保留配置：$CONFIG_FILE；systemd 单元文件未改动。"

# 6. Optional, explicit system-package cleanup.
purge_system_packages() {
    local packages=()
    local pkg
    local pkg_status

    log "正在检查实验期间可能新装的顶层系统包（显式 --purge-system-packages）……"
    if command -v dpkg-query >/dev/null 2>&1 && command -v apt-get >/dev/null 2>&1; then
        for pkg in chromium chromium-browser google-chrome-stable xvfb python3-venv python3-pip; do
            pkg_status="$(dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null || true)"
            if [[ "$pkg_status" == "install ok installed" ]]; then
                packages+=("$pkg")
            fi
        done
        if (( ${#packages[@]} == 0 )); then
            log "未发现上述已安装的系统包，跳过。"
            return 0
        fi
        log "apt 将移除：${packages[*]}（并自动移除不再需要的依赖）"
        DEBIAN_FRONTEND=noninteractive apt-get purge -y --auto-remove "${packages[@]}" \
            || die "部分系统包清理失败，请查看上面的 apt 输出。"
    elif command -v rpm >/dev/null 2>&1 && command -v dnf >/dev/null 2>&1; then
        for pkg in chromium google-chrome-stable xorg-x11-server-Xvfb python3-pip; do
            if rpm -q "$pkg" >/dev/null 2>&1; then packages+=("$pkg"); fi
        done
        if (( ${#packages[@]} == 0 )); then
            log "未发现上述已安装的系统包，跳过。"
            return 0
        fi
        log "dnf 将移除：${packages[*]}"
        dnf remove -y "${packages[@]}" || die "dnf 包清理失败。"
    elif command -v apk >/dev/null 2>&1; then
        for pkg in chromium xvfb py3-pip; do
            if apk info -e "$pkg" >/dev/null 2>&1; then packages+=("$pkg"); fi
        done
        if (( ${#packages[@]} == 0 )); then
            log "未发现上述已安装的系统包，跳过。"
            return 0
        fi
        log "apk 将移除：${packages[*]}"
        apk del "${packages[@]}" || die "apk 包清理失败。"
    else
        log "警告：未识别的包管理器；请手动移除 chromium/google-chrome、Xvfb、python3-venv/pip。"
    fi
}

if (( PURGE_SYSTEM_PACKAGES == 1 )); then
    purge_system_packages
else
    log "未传 --purge-system-packages：保留系统包 chromium/Xvfb/Python venv 等。"
fi

# 7. Restore or pause the original timer.
systemctl reset-failed "$SERVICE_UNIT" 2>/dev/null || true
if (( PAUSE_TIMER == 1 )); then
    systemctl disable --now "$TIMER_UNIT" >/dev/null 2>&1 || true
    log "定时器已保持停止并禁用（--pause-timer）。原脚本暂不会再自动请求登录。"
else
    if (( TIMER_WAS_ENABLED == 1 )); then
        systemctl enable "$TIMER_UNIT" >/dev/null 2>&1 || log "警告：无法恢复 timer 的 enabled 状态。"
    fi
    if (( TIMER_WAS_ACTIVE == 1 )); then
        systemctl start "$TIMER_UNIT" >/dev/null 2>&1 || log "警告：无法恢复 timer 的运行状态。"
    fi
    log "已恢复定时器清理前状态（enabled=$TIMER_WAS_ENABLED active=$TIMER_WAS_ACTIVE）。"
fi

# 8. Final verification.
installed_sha="$(sha256sum "$APP_DIR/meowvps_checkin.sh" | awk '{print $1}')"
[[ "$installed_sha" == "$ORIGINAL_SHA256" ]] || die "恢复后的脚本校验失败：$installed_sha"
for path in "$APP_DIR/meowvps_browser_login.py" "$APP_DIR/requirements-browser.txt" "$APP_DIR/turnstilePatch" "$APP_DIR/.venv"; do
    [[ ! -e "$path" && ! -L "$path" ]] || die "残留未清理：$path"
done

printf '\n'
log "清理完成。"
printf '已恢复：%s/meowvps_checkin.sh（原始纯 curl 版本）\n' "$APP_DIR"
printf '已保留：%s（配置未改）\n' "$CONFIG_FILE"
printf '已移除：浏览器登录 helper、turnstilePatch、Python venv、requirements-browser.txt、旧会话文件\n'
if (( PURGE_SYSTEM_PACKAGES == 0 )); then
    printf '系统包未移除；需要彻底清理可重跑并加 --purge-system-packages\n'
fi
printf '查看服务状态：systemctl status %s --no-pager\n' "$SERVICE_UNIT"
