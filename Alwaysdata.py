#!/usr/bin/env python3
"""
alwaysdata 管理后台定期登录保活脚本。

流程：GET 登录页提取 CSRF → POST 表单登录 → GET dashboard 确认账号活跃 → Telegram 通知（可选）。

本地运行：
    1. 在 .env 中设置 ALWAYSDATA_EMAIL 和 ALWAYSDATA_PASSWORD 
    2. pip install -r requirements.txt
    3. python login_alwaysdata.py
CI 运行（GitHub Actions）：
    在仓库 Settings → Secrets 中添加 ALWAYSDATA_EMAIL 和 ALWAYSDATA_PASSWORD
"""

import os
import re
import sys
import logging
from datetime import datetime

# 本地运行时从 .env 加载环境变量（CI 中无需此步骤）
try:
    from dotenv import load_dotenv

    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("alwaysdata-login")

LOGIN_URL = "https://admin.alwaysdata.com/login/"
DASHBOARD_URL = "https://admin.alwaysdata.com/"
TIMEOUT = 20


def mask_email(email: str) -> str:
    """日志/通知里脱敏邮箱，不出现完整账号。"""
    value = str(email or "")
    if "@" not in value:
        return value[:1] + "*" if value else "?"
    name, _, domain = value.partition("@")
    masked = f"{name[:2]}***" if len(name) > 2 else f"{name[:1] or '*'}*"
    return f"{masked}@***"


def send_telegram(text: str) -> None:
    """发送 Telegram 消息，失败不影响主流程。"""
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
    except Exception as e:
        log.warning(f"Telegram 通知发送失败（不影响主流程）: {e}")


def extract_csrf_token(html: str) -> str | None:
    """从登录页面 HTML 中提取 csrfmiddlewaretoken 隐藏域的值。"""
    match = re.search(r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', html)
    return match.group(1) if match else None


def login() -> bool:
    email = os.environ.get("ALWAYSDATA_EMAIL", "").strip()
    password = os.environ.get("ALWAYSDATA_PASSWORD", "")
    tag = mask_email(email)

    if not email or not password:
        log.error("缺少环境变量 ALWAYSDATA_EMAIL 或 ALWAYSDATA_PASSWORD。")
        send_telegram(f"❌ Alwaysdata 保活失败：未配置凭据")
        return False

    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
        "Referer": LOGIN_URL,
    })

    # ── Step 1: GET 登录页，获取 CSRF token ──────────────────────
    log.info(f"[{tag}] 🔄 获取登录页 Token...")
    try:
        resp = session.get(LOGIN_URL, timeout=TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as e:
        log.error(f"[{tag}] ❌ 无法访问登录页: {e}")
        send_telegram(f"❌ Alwaysdata 保活失败\n{tag}: 无法访问登录页")
        return False

    csrf_token = extract_csrf_token(resp.text)
    if not csrf_token:
        log.error(f"[{tag}] ❌ 无法提取 CSRF token，页面结构可能已变更。")
        send_telegram(f"❌ Alwaysdata 保活失败\n{tag}: 找不到 CSRF token")
        return False
    log.info(f"[{tag}] CSRF token 提取成功")

    # ── Step 2: POST 提交登录表单 ─────────────────────────────────
    log.info(f"[{tag}] 🚀 提交登录请求...")
    form_data = {
        "csrfmiddlewaretoken": csrf_token,
        "login": email,
        "password": password,
        "alive": "on",
    }

    try:
        resp = session.post(LOGIN_URL, data=form_data, timeout=TIMEOUT)
    except requests.RequestException as e:
        log.error(f"[{tag}] ❌ 登录请求网络错误: {e}")
        send_telegram(f"❌ Alwaysdata 保活失败\n{tag}: 登录请求网络错误")
        return False

    # ── Step 3: 校验 sessionid ────────────────────────────────────
    if "sessionid" not in session.cookies.get_dict():
        # 检查是否是 2FA
        if re.search(r"two.?factor|2fa|otp|verification code", resp.text, re.I):
            log.error(f"[{tag}] ❌ 检测到两步验证（2FA），无法自动完成。")
            send_telegram(f"❌ Alwaysdata 保活失败\n{tag}: 检测到 2FA")
        else:
            log.error(f"[{tag}] ❌ 登录失败：未获取到 sessionid（HTTP {resp.status_code}）")
            send_telegram(f"❌ Alwaysdata 保活失败\n{tag}: 凭据错误")
        return False

    log.info(f"[{tag}] ✅ sessionid 已获取，登录成功")

    # ── Step 4: 访问管理面板，确认账号活跃 ────────────────────────
    log.info(f"[{tag}] 🔍 访问管理面板确认账号活跃...")
    dash_ok = False
    try:
        dash_resp = session.get(DASHBOARD_URL, timeout=TIMEOUT)
        if "login" in dash_resp.url:
            log.warning(f"[{tag}] ⚠️ 面板重定向到登录页，会话可能无效")
        else:
            log.info(f"[{tag}] ✅ 面板访问成功（HTTP {dash_resp.status_code}），保活完成")
            dash_ok = True
    except requests.RequestException as e:
        log.warning(f"[{tag}] ⚠️ 面板访问网络错误（不影响保活结果）: {e}")

    # ── 汇总 + 通知 ───────────────────────────────────────────────
    if dash_ok:
        send_telegram(f"✅ Alwaysdata 保活成功\n{tag}: 登录 + 面板验证完成")
    else:
        send_telegram(f"⚠️ Alwaysdata 保活部分成功\n{tag}: 登录成功，面板验证未通过")

    return True


def main() -> None:
    log.info(f"=== alwaysdata 登录脚本启动 @ {datetime.now().isoformat()} ===")
    if login():
        log.info("脚本执行完毕，账户保活成功。")
        sys.exit(0)
    else:
        log.error("脚本执行完毕，登录未成功，请查看上方日志。")
        sys.exit(1)


if __name__ == "__main__":
    main()
