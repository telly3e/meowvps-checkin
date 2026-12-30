#!/usr/bin/env python3
"""Mint a MeowVPS login session in a real headed Chromium and export its cookies.

Why this exists
---------------
/auth/login/local now requires a Cloudflare Turnstile response token whose action
is "login".  A token is produced by Cloudflare's browser challenge code, not by
an HTTP header or a password hash.  This helper opens the real account page,
lets the site's own JavaScript render and execute Turnstile, clicks the widget
like a user, and lets the site's own fetch() submit the login form.  It then
exports only meowvps.com cookies as a curl-compatible Netscape cookie jar.

The click/fingerprint handling is adapted from Sophomoresty/turnstile-bypass
(commit abff97cb5345bcff0609472e5b2b789f1f9a9e18, MIT).  See
THIRD_PARTY_NOTICES.md and LICENSES-turnstile-bypass-MIT.txt.

Credentials are read from MEOWVPS_USERNAME / MEOWVPS_PASSWORD in the environment;
they are never accepted as command-line arguments and never written to logs.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

DEFAULT_BASE_URL = "https://meowvps.com"
DEFAULT_TIMEOUT = 150
EXIT_OK = 0
EXIT_CONFIG = 20
EXIT_CAPTCHA = 21
EXIT_CREDENTIALS = 22
EXIT_NETWORK = 23
EXIT_LOGIN = 24

CREDENTIAL_ERRORS = {"invalid_credentials", "disabled"}
CAPTCHA_ERRORS = {"captcha_required", "captcha_failed", "captcha_unavailable"}
TRANSIENT_ERRORS = {"too_many_requests"}


class BrowserLoginError(Exception):
    """An expected failure with a stable exit code for the bash caller."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def log(message: str) -> None:
    print(f"[meowvps-browser-login] {message}", file=sys.stderr, flush=True)


def validate_base_url(value: str) -> str:
    value = (value or "").strip()
    if not value or any(ch.isspace() for ch in value):
        raise BrowserLoginError(EXIT_CONFIG, "MEOWVPS_BASE_URL 不是有效的 HTTPS 地址")
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise BrowserLoginError(EXIT_CONFIG, "MEOWVPS_BASE_URL 必须是有效的 HTTPS 地址")
    if parts.query or parts.fragment:
        raise BrowserLoginError(EXIT_CONFIG, "MEOWVPS_BASE_URL 不能包含查询字符串或片段")
    return value.rstrip("/")


def account_login_url(base_url: str) -> str:
    return f"{base_url}/account/?view=login"


def find_chrome() -> Optional[str]:
    """Return a Chrome/Chromium executable, honouring explicit overrides first."""
    configured = os.environ.get("MEOWVPS_CHROME_PATH") or os.environ.get("CHROME_PATH")
    if configured:
        return configured if os.path.isfile(configured) else None

    names = (
        "google-chrome-stable",
        "google-chrome",
        "chromium",
        "chromium-browser",
        "chrome",
    )
    for name in names:
        found = shutil.which(name)
        if found:
            return found

    candidates = [
        "/usr/bin/google-chrome-stable",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
        "/opt/google/chrome/chrome",
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def missing_browser_message() -> str:
    return (
        "未找到 Google Chrome / Chromium。请重新运行 install.sh，"
        "或通过 MEOWVPS_CHROME_PATH 指定浏览器可执行文件"
    )


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def virtual_display(timeout: float = 8.0):
    """Start a private Xvfb on Linux when DISPLAY is absent.

    Chromium must run headed for the Turnstile path used here; Xvfb supplies a
    virtual display on servers.  The process is always terminated on exit.
    """
    if not sys.platform.startswith("linux") or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        yield None
        return

    xvfb = shutil.which("Xvfb")
    if not xvfb:
        raise BrowserLoginError(EXIT_CONFIG, "没有可用的图形显示且未安装 Xvfb；请重新运行 install.sh")

    # PrivateTmp=yes in the systemd unit gives us an empty /tmp.  Xvfb normally
    # expects /tmp/.X11-unix to exist; create it when the sticky directory is
    # writable by the service user.
    try:
        os.makedirs("/tmp/.X11-unix", mode=0o1777, exist_ok=True)
    except OSError:
        pass

    proc: Optional[subprocess.Popen] = None
    display: Optional[str] = None
    for number in range(90, 140):
        socket_path = f"/tmp/.X11-unix/X{number}"
        if os.path.exists(socket_path) or os.path.exists(f"/tmp/.X{number}-lock"):
            continue
        candidate = subprocess.Popen(
            [xvfb, f":{number}", "-screen", "0", "1366x900x24", "-nolisten", "tcp", "-ac"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if candidate.poll() is not None:
                break
            if os.path.exists(socket_path):
                proc, display = candidate, f":{number}"
                break
            time.sleep(0.1)
        if proc is not None:
            break
        if candidate.poll() is None:
            candidate.terminate()
            try:
                candidate.wait(timeout=2)
            except subprocess.TimeoutExpired:
                candidate.kill()
                candidate.wait(timeout=2)

    if proc is None or display is None:
        raise BrowserLoginError(EXIT_CONFIG, "Xvfb 虚拟显示启动失败")
    old_display = os.environ.get("DISPLAY")
    os.environ["DISPLAY"] = display
    log(f"已启动 Xvfb 虚拟显示 {display}。")
    try:
        yield proc
    finally:
        if old_display is None:
            os.environ.pop("DISPLAY", None)
        else:
            os.environ["DISPLAY"] = old_display
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)


def _domain_matches(domain: str, host: str) -> bool:
    clean = str(domain or "").strip().lower().lstrip(".")
    target = host.strip().lower().lstrip(".")
    return bool(clean and target) and (clean == target or clean.endswith("." + target))


def format_netscape_cookie_jar(cookies: Iterable[dict[str, Any]], host: str) -> tuple[str, int]:
    """Convert Chromium CDP cookies to a private curl Netscape cookie jar.

    Only cookies belonging to the target host (or its subdomains) are exported.
    Session cookies get expiry 0.  Malformed cookies containing control bytes are
    skipped so they cannot corrupt the jar.  Cookie values are returned only in
    the in-memory text written to the mode-0600 jar; they are never logged here.
    """
    rows: list[tuple[str, str, str, str, str, str, bool, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for cookie in cookies:
        name = str(cookie.get("name") or "")
        value = str(cookie.get("value") or "")
        domain = str(cookie.get("domain") or "")
        path = str(cookie.get("path") or "/") or "/"
        if not name or not _domain_matches(domain, host):
            continue
        if any(any(ord(ch) < 32 or ord(ch) == 127 for ch in field) for field in (name, value, domain, path)):
            continue
        if any(ch in name + value + domain + path for ch in ("\t", "\n", "\r")):
            continue
        key = (domain.lower(), path, name)
        if key in seen:
            continue
        seen.add(key)

        try:
            expires_value = float(cookie.get("expires", -1))
            expires = str(max(0, int(expires_value))) if expires_value > 0 else "0"
        except (TypeError, ValueError, OverflowError):
            expires = "0"
        tailmatch = "TRUE" if domain.startswith(".") else "FALSE"
        secure = "TRUE" if cookie.get("secure") is True else "FALSE"
        prepend_http_only = bool(cookie.get("httpOnly"))
        rows.append((domain, tailmatch, path, secure, expires, name, prepend_http_only, value))

    lines = [
        "# Netscape HTTP Cookie File",
        "# Generated by meowvps_browser_login.py. Treat this file as a password.",
    ]
    for row in sorted(rows, key=lambda item: (item[0].lower(), item[2], item[5])):
        domain, tailmatch, path, secure, expires, name, http_only, value = row
        prefix = "#HttpOnly_" if http_only else ""
        # Netscape format: domain, subdomain-match, path, secure, expiry, name, value
        lines.append("\t".join((prefix + domain, tailmatch, path, secure, expires, name, value)))
    return "\n".join(lines) + "\n", len(rows)


def write_private_cookie_jar(path: str, text: str) -> None:
    target = Path(path)
    if not target.is_absolute():
        raise BrowserLoginError(EXIT_CONFIG, "Cookie 输出路径必须是绝对路径")
    if target.is_symlink():
        raise BrowserLoginError(EXIT_CONFIG, "拒绝写入符号链接 Cookie 文件")
    if not target.parent.is_dir():
        raise BrowserLoginError(EXIT_CONFIG, "Cookie 输出目录不存在")
    if target.exists() and not target.is_file():
        raise BrowserLoginError(EXIT_CONFIG, "Cookie 输出路径不是普通文件")
    fd = -1
    tmp_name = ""
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".meowvps-cookies.", dir=str(target.parent))
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            fd = -1
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, target)
        tmp_name = ""
        os.chmod(target, 0o600)
    finally:
        if fd >= 0:
            os.close(fd)
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass


# Runs in the page's main world before the form is submitted.  It observes the
# site's own login fetch without replaying credentials from Python.
LOGIN_HOOK_JS = r"""
(() => {
  if (window.__meowvpsLoginHook) return true;
  window.__meowvpsLoginHook = true;
  window.__meowvpsLogin = { done: false, status: 0, error: "", networkError: "" };
  const originalFetch = window.fetch.bind(window);
  window.fetch = async function(input, init) {
    let isLogin = false;
    try {
      const raw = typeof input === "string" ? input : ((input && input.url) || "");
      const url = new URL(raw, location.href);
      isLogin = url.origin === location.origin && url.pathname === "/auth/login/local";
    } catch (e) {}
    try {
      const response = await originalFetch(input, init);
      if (isLogin) {
        const state = { done: true, status: response.status, error: "", networkError: "" };
        try {
          const data = await response.clone().json();
          if (data && data.error) state.error = String(data.error);
        } catch (e) {}
        window.__meowvpsLogin = state;
      }
      return response;
    } catch (err) {
      if (isLogin) {
        window.__meowvpsLogin = { done: true, status: 0, error: "", networkError: String(err || "fetch_failed") };
      }
      throw err;
    }
  };
  return true;
})()
"""

READ_LOGIN_STATE_JS = "return JSON.stringify(window.__meowvpsLogin || null);"
READ_ALERT_JS = r"""
return (() => {
  const el = document.querySelector('#accountAlert');
  if (!el || el.hidden) return '';
  return String(el.innerText || el.textContent || '').slice(0, 300);
})();
"""
READ_TOKEN_JS = r"""
return (() => {
  try {
    const t = window.turnstile && turnstile.getResponse();
    if (t && String(t).length > 20) return String(t);
  } catch (e) {}
  const inputs = document.querySelectorAll('[name="cf-turnstile-response"]');
  for (const input of inputs) {
    if (input.value && input.value.length > 20) return input.value;
  }
  return '';
})();
"""
WIDGET_RECT_JS = r"""
return (() => {
  const visible = (r) => r && r.width > 10 && r.height > 10;
  const box = (r) => ({ x: r.x, y: r.y, w: r.width, h: r.height });
  const container = document.querySelector('#loginCaptcha');
  const result = { iframe: null, container: null };
  if (!container) return JSON.stringify(result);
  let iframe = null;
  try { iframe = container.querySelector('iframe'); } catch (e) {}
  if (!iframe) {
    for (const f of document.querySelectorAll('iframe')) {
      const src = f.src || f.getAttribute('src') || '';
      if (src.includes('challenges.cloudflare.com')) { iframe = f; break; }
    }
  }
  if (iframe) {
    const r = iframe.getBoundingClientRect();
    if (visible(r)) result.iframe = box(r);
  }
  const r = container.getBoundingClientRect();
  if (!container.hidden && r.width > 10 && r.height > 10) result.container = box(r);
  return JSON.stringify(result);
})();
"""
FORM_VISIBLE_JS = r"""
return JSON.stringify((() => {
  const f = document.querySelector('#loginForm');
  if (!f) return { visible: false, title: document.title, href: location.href };
  const r = f.getBoundingClientRect();
  const auth = document.querySelector('#accountAuth');
  return {
    visible: !f.hidden && !!(auth && !auth.hidden) && r.width > 0 && r.height > 0,
    title: document.title,
    href: location.href
  };
})());
"""


def _js_json(page: Any, script: str) -> Any:
    raw = page.run_js(script)
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    text = str(raw).strip()
    if not text or text == "null":
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def read_token(page: Any) -> str:
    try:
        value = page.run_js(READ_TOKEN_JS)
    except Exception:
        return ""
    return str(value or "")


def read_login_state(page: Any) -> Optional[dict[str, Any]]:
    state = _js_json(page, READ_LOGIN_STATE_JS)
    return state if isinstance(state, dict) else None


def read_alert(page: Any) -> str:
    try:
        return str(page.run_js(READ_ALERT_JS) or "").strip()
    except Exception:
        return ""


def widget_rect(page: Any) -> Optional[dict[str, float]]:
    data = _js_json(page, WIDGET_RECT_JS)
    if not isinstance(data, dict):
        return None
    return data.get("iframe") or data.get("container")


def human_click_widget(page: Any, rect: dict[str, float]) -> tuple[float, float]:
    """Move the pointer in two short stages and click the Turnstile checkbox.

    The extension in turnstilePatch/ patches MouseEvent.screenX/screenY inside
    challenges.cloudflare.com so these CDP mouse events are not trivially
    distinguished from a real pointer by the widget's fingerprint checks.
    """
    actions = page.actions
    # Typical widget is ~300x65; its checkbox centre is near (28, height/2).
    target_x = float(rect["x"]) + min(30.0, max(16.0, float(rect["w"]) * 0.10)) + random.uniform(-2.0, 2.0)
    target_y = float(rect["y"]) + float(rect["h"]) / 2.0 + random.uniform(-2.0, 2.0)
    actions.move_to((target_x - random.uniform(55.0, 90.0), target_y - random.uniform(12.0, 28.0)), duration=random.uniform(0.16, 0.30))
    time.sleep(random.uniform(0.08, 0.18))
    actions.move_to((target_x, target_y), duration=random.uniform(0.12, 0.24))
    time.sleep(random.uniform(0.05, 0.14))
    actions.click()
    return target_x, target_y


def classify_login_response(status: int, error: str) -> tuple[int, str]:
    """Map /auth/login/local HTTP status/error code to an exit code and message."""
    error = str(error or "")
    if status == 0:
        return EXIT_NETWORK, "浏览器登录请求未送达或网络中断"
    if 200 <= status < 300:
        return EXIT_OK, ""
    if error in CREDENTIAL_ERRORS:
        return EXIT_CREDENTIALS, "用户名或密码错误，或账户已被禁用"
    if error in CAPTCHA_ERRORS:
        return EXIT_CAPTCHA, "人机验证未通过或已超时，请重试"
    if error in TRANSIENT_ERRORS or status == 429 or status >= 500:
        return EXIT_NETWORK, f"登录接口暂时不可用（HTTP {status}，{error or 'temporary_error'}）"
    return EXIT_LOGIN, f"登录失败（HTTP {status}，{error or 'unknown_error'}）"


def wait_for_login(page: Any, timeout: float) -> dict[str, Any]:
    """Wait for the site's login fetch result, solving the Turnstile widget if needed."""
    deadline = time.monotonic() + timeout
    last_click = 0.0
    announced = False
    clicks = 0
    while time.monotonic() < deadline:
        state = read_login_state(page)
        if state and state.get("done"):
            if state.get("networkError"):
                raise BrowserLoginError(EXIT_NETWORK, "浏览器登录请求失败（网络错误）")
            status = int(state.get("status") or 0)
            error = str(state.get("error") or "")
            code, message = classify_login_response(status, error)
            if code == EXIT_OK:
                return state
            raise BrowserLoginError(code, message)

        alert = read_alert(page)
        if alert:
            # A captcha callback error happens before the site calls fetch(), so
            # the hook has no status to report.  A backend error is normally
            # already captured above; surface either as a clear failure.
            if "人机验证" in alert or "captcha" in alert.lower():
                raise BrowserLoginError(EXIT_CAPTCHA, f"页面提示：{alert}")
            raise BrowserLoginError(EXIT_LOGIN, f"页面提示：{alert}")

        token = read_token(page)
        now = time.monotonic()
        if len(token) <= 20 and (last_click == 0.0 or now - last_click >= 2.2):
            rect = widget_rect(page)
            if rect:
                if not announced:
                    log("检测到 Turnstile 交互组件，正在自动点击验证框…")
                    announced = True
                try:
                    human_click_widget(page, rect)
                    clicks += 1
                except Exception:
                    # A transient DOM re-render should not abort a solvable challenge.
                    pass
            last_click = now

        time.sleep(0.25)

    raise BrowserLoginError(EXIT_CAPTCHA, f"等待 Turnstile 验证或登录响应超时（{int(timeout)} 秒，已点击 {clicks} 次）")


def build_chromium_options(chrome: str, port: int, profile_dir: str, extension_dir: Path, timeout: float) -> Any:
    """Build DrissionPage browser options (separate for easier static testing)."""
    from DrissionPage import ChromiumOptions

    co = ChromiumOptions()
    co.set_paths(
        browser_path=chrome,
        local_port=port,
        address=f"127.0.0.1:{port}",
        user_data_path=profile_dir,
    )
    co.add_extension(str(extension_dir))
    co.set_timeouts(base=10, page_load=min(45, max(15, int(timeout))), script=10)
    for argument in (
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-background-timer-throttling",
        "--disable-component-update",
        "--disable-sync",
        "--disable-translate",
        "--disable-blink-features=AutomationControlled",
        "--mute-audio",
        "--window-size=1366,900",
        "--lang=zh-CN",
    ):
        # The default DrissionPage launcher already passes the important
        # automation-suppression switches; these mirror the reviewed solver and
        # keep a virtual-display VPS browser small and quiet.
        co.set_argument(argument)
    return co


def _fill_login_form(page: Any, username: str, password: str) -> Any:
    """Wait for the rendered login form, fill it, and return its submit button."""
    deadline = time.monotonic() + 30
    visible = False
    while time.monotonic() < deadline:
        status = _js_json(page, FORM_VISIBLE_JS)
        if isinstance(status, dict) and status.get("visible"):
            visible = True
            break
        time.sleep(0.25)
    if not visible:
        raise BrowserLoginError(EXIT_NETWORK, "账户页未加载出登录表单（可能被网络或 Cloudflare 页面挑战拦截）")

    form = page.ele("#loginForm", timeout=10)
    if not form:
        raise BrowserLoginError(EXIT_LOGIN, "未找到登录表单")
    user_input = form.ele('tag:input@name=username', timeout=5)
    password_input = form.ele('tag:input@name=password', timeout=5)
    submit = form.ele('tag:button@type=submit', timeout=5)
    if not user_input or not password_input or not submit:
        raise BrowserLoginError(EXIT_LOGIN, "登录表单结构不符合预期，站点可能已更新")
    try:
        user_input.click()
        user_input.input(username, clear=True)
        password_input.click()
        password_input.input(password, clear=True)
    except Exception as exc:
        raise BrowserLoginError(EXIT_LOGIN, f"填写登录表单失败：{type(exc).__name__}") from exc

    values = _js_json(
        page,
        "return JSON.stringify((() => { const f=document.querySelector('#loginForm');"
        " return {u:f ? f.querySelector('[name=username]').value : '',"
        " p:f ? f.querySelector('[name=password]').value : ''}; })());",
    )
    if not isinstance(values, dict) or values.get("u") != username or values.get("p") != password:
        raise BrowserLoginError(EXIT_LOGIN, "登录表单填充校验失败")
    return submit


def browser_login(base_url: str, cookie_jar: str, timeout: float) -> int:
    username = os.environ.get("MEOWVPS_USERNAME") or ""
    password = os.environ.get("MEOWVPS_PASSWORD") or ""
    if not username or not password:
        raise BrowserLoginError(EXIT_CONFIG, "缺少 MEOWVPS_USERNAME 或 MEOWVPS_PASSWORD")
    if not os.path.isabs(cookie_jar):
        raise BrowserLoginError(EXIT_CONFIG, "Cookie 输出路径必须是绝对路径")
    if os.path.islink(cookie_jar):
        raise BrowserLoginError(EXIT_CONFIG, "拒绝写入符号链接 Cookie 文件")

    chrome = find_chrome()
    if not chrome:
        raise BrowserLoginError(EXIT_CONFIG, missing_browser_message())
    extension_dir = Path(__file__).resolve().parent / "turnstilePatch"
    if not (extension_dir / "manifest.json").is_file() or not (extension_dir / "script.js").is_file():
        raise BrowserLoginError(EXIT_CONFIG, "缺少 turnstilePatch 浏览器扩展文件，请重新运行 install.sh")

    try:
        from DrissionPage import Chromium
    except Exception as exc:
        raise BrowserLoginError(EXIT_CONFIG, "未安装 DrissionPage 浏览器登录依赖，请重新运行 install.sh") from exc

    host = urlsplit(base_url).hostname or ""
    account_url = account_login_url(base_url)
    log(f"启动有头 Chromium 打开 {account_url}（Turnstile 自动验证）…")

    profile_dir = tempfile.mkdtemp(prefix="meowvps-browser-")
    try:
        os.chmod(profile_dir, 0o700)
    except OSError:
        pass
    browser = None
    try:
        with virtual_display():
            port = _free_local_port()
            co = build_chromium_options(chrome, port, profile_dir, extension_dir, timeout)
            try:
                browser = Chromium(co)
                tabs = browser.get_tabs()
                if not tabs:
                    raise BrowserLoginError(EXIT_NETWORK, "浏览器未创建标签页")
                page = tabs[-1]
                page.get(account_url, timeout=min(45, max(15, int(timeout))))
                submit = _fill_login_form(page, username, password)
                try:
                    page.run_js(LOGIN_HOOK_JS)
                except Exception as exc:
                    raise BrowserLoginError(EXIT_LOGIN, "无法安装登录请求观察器") from exc
                log("正在提交登录，触发 Turnstile…")
                submit.click()
                wait_for_login(page, timeout)
                # Let Set-Cookie be committed before reading Storage.getCookies.
                time.sleep(0.35)
                cookies = browser.cookies(all_info=True)
                jar_text, count = format_netscape_cookie_jar(cookies, host)
                if count == 0:
                    raise BrowserLoginError(EXIT_LOGIN, "登录响应成功，但未从浏览器导出任何站点 Cookie")
                write_private_cookie_jar(cookie_jar, jar_text)
                log(f"Turnstile 验证和登录成功，已导出 {count} 个 Cookie（权限 0600）。")
                return EXIT_OK
            except BrowserLoginError:
                raise
            except Exception as exc:
                text = str(exc)
                if "timeout" in text.lower() or "net::ERR" in text or "HTTP" in text:
                    raise BrowserLoginError(EXIT_NETWORK, f"浏览器加载或网络请求失败（{type(exc).__name__}）") from exc
                raise BrowserLoginError(EXIT_LOGIN, f"浏览器登录失败（{type(exc).__name__}）") from exc
            finally:
                if browser is not None:
                    try:
                        browser.quit()
                    except Exception:
                        pass
    finally:
        shutil.rmtree(profile_dir, ignore_errors=True)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="MeowVPS Turnstile browser login helper")
    parser.add_argument("--url", default=os.environ.get("MEOWVPS_BASE_URL") or DEFAULT_BASE_URL)
    parser.add_argument("--cookie-jar", default=os.environ.get("MEOWVPS_COOKIE_FILE") or "")
    parser.add_argument("--timeout", type=int, default=None)
    args = parser.parse_args(argv)
    try:
        base_url = validate_base_url(args.url)
        timeout = args.timeout
        if timeout is None:
            raw_timeout = os.environ.get("MEOWVPS_BROWSER_TIMEOUT", str(DEFAULT_TIMEOUT))
            try:
                timeout = int(raw_timeout)
            except ValueError as exc:
                raise BrowserLoginError(EXIT_CONFIG, "MEOWVPS_BROWSER_TIMEOUT 必须是 30–600 之间的整数（秒）") from exc
        if timeout < 30 or timeout > 600:
            raise BrowserLoginError(EXIT_CONFIG, "MEOWVPS_BROWSER_TIMEOUT 必须是 30–600 之间的整数（秒）")
        if not args.cookie_jar:
            raise BrowserLoginError(EXIT_CONFIG, "缺少 --cookie-jar 或 MEOWVPS_COOKIE_FILE")
        return browser_login(base_url, args.cookie_jar, float(timeout))
    except BrowserLoginError as exc:
        log(str(exc))
        return exc.code
    except KeyboardInterrupt:
        log("收到中断，已清理浏览器会话。")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
