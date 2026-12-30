# MeowVPS 自动签到

这是一个 MeowVPS 每日签到脚本。会话校验、签到、重试和 Telegram 通知仍由 `bash`、`curl` 和 `jq` 完成，并通过 systemd timer 定时运行。脚本会持久化自己的登录 Cookie，在会话仍然有效时完全跳过登录，避免每天创建新的后台会话，也不会启动浏览器。Telegram Bot 通知是可选项。

登录接口新增 Cloudflare Turnstile 后，失效会话的重新登录改为真实有头 Chromium 完成：浏览器打开账户页、自动点击 Turnstile 验证框、由站点自己的 JavaScript 提交登录，再把 `meowvps.com` 的 Cookie 交给原来的 `curl` 流程。重新登录需要 Python 和浏览器，但每天复用 Cookie 时不需要启动它们。

## Turnstile 自动登录

站点当前在 `/account/` 登录按钮里执行 `turnstile.execute()`，并把令牌作为登录 JSON 的 `captcha` 字段提交到 `/auth/login/local`；缺失令牌时接口直接返回 `403 {"error":"captcha_required"}`。这是 Cloudflare 在浏览器里生成的单次令牌，**旧的纯 `curl` 登录无法再靠改 User-Agent 或请求头通过**。

现在的登录流程：

1. 先和以前一样用已保存的 Cookie 调用 `/auth/me`。会话有效就继续用 `curl` 签到，不启动浏览器。
2. 只有 Cookie 不存在、已失效或账号切换导致需要重新登录时，才启动 `/opt/meowvps-checkin/.venv/bin/python` 运行 `meowvps_browser_login.py`。helper 为本轮浏览器在临时 profile 下创建独立的可写 `HOME`、`XDG_CONFIG_HOME`、`XDG_CACHE_HOME`、`XDG_RUNTIME_DIR` 等目录，并关闭/重定向 crashpad；这避免 systemd 服务用户 home 为 `/nonexistent`、`ProtectHome=yes` 时 Chromium 出现 `chrome_crashpad_handler: --database is required` 并以 SIGTRAP 退出。
3. 有头 Chromium 打开实际账户页；helper 等登录表单出现后真实输入用户名、密码并点击登录，触发站点原生的 Turnstile。
4. 自动识别并点击 Turnstile 交互框。内置的 `turnstilePatch` Manifest V3 扩展只作用于 `challenges.cloudflare.com`，修正 CDP 鼠标事件的 `screenX/screenY`，降低被识别为自动点击的概率。
5. 站点自己的 `fetch()` 提交 `{username,password,captcha}`。helper 观察 `/auth/login/local` 的响应；成功且是 2xx 后，只导出属于 `meowvps.com` 及其子域的 Cookie，原子写入 `0600` 的 Netscape Cookie Jar。
6. 原脚本随即用该 Cookie 调 `/auth/me` 二次确认，再复用原逻辑签到、更新余额和发送 Telegram 通知。

首次安装或更新时需要多装以下系统包和 Python 包；在 Debian 12 / Ubuntu 上重新执行一键安装即可，已有配置、定时器和生命周期内仍有效的 Cookie 都会保留：

- 系统：Python 3（含 `venv`）、`Xvfb`、Google Chrome 或 Chromium。VPS 没有显示器时 helper 会在私有 `/tmp` 下自动启动 Xvfb，浏览器仍以有头模式运行；没有桌面、纯 headless Chrome 不作为支持路径。
- Python：虚拟环境位于 `/opt/meowvps-checkin/.venv`，只安装固定的 `DrissionPage==4.1.1.4` 及其依赖，不向系统 Python 全局安装包。
- 系统源的 `chromium` 不可用且架构是 `x86_64` 时，apt 安装器会回退下载并安装 Google Chrome 官方 `.deb`。也可用 `MEOWVPS_CHROME_PATH=/绝对路径/chrome` 显式指定浏览器。

可选配置项（写在 `/etc/meowvps-checkin.env`）：

```bash
MEOWVPS_LOGIN_MODE=browser      # 默认；需要重新登录时用真实浏览器过 Turnstile
# MEOWVPS_LOGIN_MODE=curl       # 保留的旧登录实现；当前仍会被 captcha_required 拒绝，仅作调试/兼容
MEOWVPS_BROWSER_TIMEOUT=150     # 每次重新登录等待 Turnstile/登录响应的总秒数，范围 30–600
MEOWVPS_CHROME_PATH=/绝对路径/chrome   # 可选；系统自动检测不到浏览器时指定
```

注意：

- 浏览器登录与 `curl` 签到使用同一台 VPS 的网络出口。`MEOWVPS_IP_VERSION` 只控制 `curl`；Chromium 自己选择 IPv4/IPv6。若 WARP 的 IPv6 不稳定导致浏览器加载失败，先在系统层恢复 IPv4 出口或为浏览器配置可用网络。
- Turnstile 是服务端风控，没有“百分百通过”的固定 token。helper 会自动识别并点击交互式复选框；验证失败、超时、登录接口 429/5xx 会被标记为可重试。机房/被标记 IP 仍可能收到图片验证或直接拒绝，这类情况需要更换出口或稍后再试；helper 会明确报错，不会伪造 token，也不会跨会话缓存复用。
- 调试重新登录时看 `journalctl -u meowvps-checkin.service -n 120 --no-pager`，会看到 `[meowvps-browser-login]` 的进度日志，包括 Python/DrissionPage/Chromium 版本；Chromium 启动失败时还会打印主进程退出码与 Chrome stderr 末尾；凭据、Cookie 值和 Turnstile token 不会写入日志。
- Turnstile 点击逻辑与浏览器扩展改编自 MIT 许可的 [Sophomoresty/turnstile-bypass](https://github.com/Sophomoresty/turnstile-bypass)，固定提交与许可全文见 `THIRD_PARTY_NOTICES.md`、`LICENSES-turnstile-bypass-MIT.txt`。

## 一键安装 / 更新

目标机器需要使用 systemd（例如 Debian 12、Ubuntu Server）。在目标 VPS 上执行：

```bash
curl -fsSL https://raw.githubusercontent.com/telly3e/meowvps-checkin/main/install.sh | sudo bash
```

首次安装时，安装器会从当前终端读取 MeowVPS 用户名和密码，并询问是否配置 Telegram Bot 通知。账号信息会写入 `/etc/meowvps-checkin.env`，文件权限为 `0600`；其中的凭据是 base64 编码，不是加密，因此不要降低文件权限或把它提交到 Git。

安装器会自动安装缺少的 `curl`、`jq`、`coreutils`、`util-linux`、Python venv、`Xvfb`、Chrome/Chromium 等依赖，创建无登录权限的 `meowvps-checkin` 系统用户，并启用每日 09:00（`Asia/Shanghai`）运行的 timer。会话状态保存在 `/var/lib/meowvps-checkin/`，重新运行安装器更新脚本时会保留该目录。更新会重新安装/校正虚拟环境中的 Python 依赖。

更新时会保留之前的配置，无需重新配置

## 常用操作

```bash
# 立即执行一次签到
sudo systemctl start meowvps-checkin.service

# 查看下一次运行时间
sudo systemctl list-timers --all meowvps-checkin.timer

# 查看运行日志
sudo journalctl -u meowvps-checkin.service -n 100 --no-pager

# 修改账号或通知配置后检查并手动执行
sudoedit /etc/meowvps-checkin.env
sudo systemctl start meowvps-checkin.service

# 强制删除脚本自己的登录会话，下次运行时重新登录
sudo rm -f -- /var/lib/meowvps-checkin/cookies.txt /var/lib/meowvps-checkin/session-account
sudo systemctl start meowvps-checkin.service
```

重新执行同一条一键安装命令会更新脚本和 systemd 单元，并保留已有配置、定时器时间与会话状态。首次安装或需要重新录入配置时，可在有终端的环境中这样运行安装器：

```bash
curl -fsSL https://raw.githubusercontent.com/telly3e/meowvps-checkin/main/install.sh | sudo env MEOWVPS_RECONFIGURE=1 bash
```

默认定时器为 `09:00:00 Asia/Shanghai`。安装时可以通过下面的方式覆盖时间；如果已有安装，安装器默认保留现有 timer 的时间。

```bash
curl -fsSL https://raw.githubusercontent.com/telly3e/meowvps-checkin/main/install.sh \
  | sudo env MEOWVPS_CHECKIN_TIME=23:30:00 MEOWVPS_TIMEZONE=Asia/Shanghai bash
```

## 网络出口（IPv4 / IPv6）

脚本默认强制使用 IPv4 访问 MeowVPS 和 Telegram（`curl --ipv4`），避免 VPS 上的 WARP 等 IPv6 出口不稳定时请求超时。如需改回其他行为，在 `/etc/meowvps-checkin.env` 中加入：

```bash
MEOWVPS_IP_VERSION=auto   # 4（默认）、6 或 auto（由 curl 自动选择）
```

## 失败重试

- 遇到网络超时、HTTP 5xx 或 429 这类临时错误时，脚本会每隔 600 秒重新完整执行一次签到，最多重试 3 次；用户名或密码错误等非临时错误不会重试。只有最终结果才会推送 Telegram，重试期间不会重复通知。
- 浏览器登录阶段的 Turnstile 超时/未通过、页面网络加载失败、登录接口 429/5xx 也按临时失败处理（helper 退出码 21/23），会走同一套重试；用户名或密码错误（退出码 22）立即失败不重试。每次重试会重新启动一个干净的临时浏览器配置，不复用旧 token。
- Telegram 推送只在请求确定没有发出（DNS、连接或 TLS 阶段失败）时重试，每隔 10 秒、最多 3 次，避免收到重复消息。
- 重试期间服务保持运行并持有运行锁，此时手动执行会提示“已有一个签到任务正在运行”。

可在 `/etc/meowvps-checkin.env` 中调整：

```bash
MEOWVPS_RETRY_COUNT=3     # 最多重试次数，0 表示不重试
MEOWVPS_RETRY_DELAY=600   # 每次重试前等待的秒数
```

## 卸载命令
```bash
sudo systemctl disable --now meowvps-checkin.timer
sudo systemctl stop meowvps-checkin.service 2>/dev/null || true

sudo rm -f /etc/systemd/system/meowvps-checkin.service
sudo rm -f /etc/systemd/system/meowvps-checkin.timer

sudo systemctl daemon-reload
sudo systemctl reset-failed

sudo rm -rf /opt/meowvps-checkin
sudo rm -rf /var/lib/meowvps-checkin
sudo rm -f /etc/meowvps-checkin.env

sudo userdel meowvps-checkin 2>/dev/null || true
sudo groupdel meowvps-checkin 2>/dev/null || true
```

## 文件说明

- `install.sh`：一键安装入口，适合通过 `curl | sudo bash` 执行。
- `meowvps_checkin.sh`：签到主逻辑；会话有效时完全走原来的 `curl` 路径，只有重新登录时调用浏览器 helper。
- `meowvps_browser_login.py`：有头 Chromium 登录、Turnstile 自动点击、登录响应观察与 Cookie 导出。
- `requirements-browser.txt`：Python 浏览器依赖锁定文件（`DrissionPage==4.1.1.4`）。
- `turnstilePatch/`：只匹配 Cloudflare 挑战域的 MV3 扩展；修正 CDP 点击的 `screenX/screenY`。
- `tests/test_browser_login.py`：不联网、不需要浏览器的离线单元测试；覆盖 Cookie 过滤/格式/权限、错误分类和状态机。
- `meowvps-checkin.service`：systemd oneshot 服务。
- `meowvps-checkin.timer`：每日定时器。

## 安全说明

- 仓库不包含用户名、密码、Telegram Bot Token、Chat ID 或 Telegram 用户账号 session 文件。
- 脚本自己的会话 Cookie 保存在 `/var/lib/meowvps-checkin/cookies.txt`，目录权限为 `0700`，文件权限为 `0600`；浏览器 helper 用同目录临时文件加 `fsync` 后原子替换，并拒绝符号链接。它等同于短期登录凭证，不要复制、打印或加入备份同步。
- 浏览器 helper 从子进程环境读取已解码的用户名/密码，不接受凭据作为命令行参数、不写日志；每次重登录使用独立的临时 Chromium profile，结束后删除。入口固定为配置的 HTTPS 站点，扩展脚本只注入 Cloudflare 挑战域。
- 浏览器以非 root 的 `meowvps-checkin` 服务用户在临时 profile 下运行，并带 `--no-sandbox`、`--disable-dev-shm-usage` 以适配 VPS 容器；不要将 helper 改造成访问任意 URL 的公开服务。
- 签到服务以 `meowvps-checkin` 非 root 用户运行，并启用 `NoNewPrivileges`、`PrivateTmp`、`ProtectSystem=strict`、`ProtectHome` 和 `UMask=0077`。
- MeowVPS 和 Telegram API 地址必须使用 HTTPS；脚本也禁止跟随 HTTPS 到 HTTP 的降级跳转。
- 如果 Bot Token 曾经出现在公开日志或聊天中，应立即在 BotFather 中撤销并重新生成。
