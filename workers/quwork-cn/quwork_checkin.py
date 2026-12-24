#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QuWork (quwork.cn / llm.rrzu.com) 每日自动签到脚本。

- 自动只读提取 %APPDATA%\\qurwork-desktop\\qurwork-desktop.sqlite 中 auth_session 的 accessToken
- 查询 GET https://llm.rrzu.com/api/user/daily-reward/status
- 若今日可领 (can_claim=true)，调用 POST https://llm.rrzu.com/api/user/daily-reward/claim
- 签到成功/失败/Token 临期 (<3天) 均通过飞书机器人推送至默认群聊 (FEISHU_HOME_CHANNEL)
"""
from __future__ import annotations

import datetime
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request

SQLITE_PATH = os.path.join(
    os.environ.get("APPDATA", os.path.expanduser(r"~\AppData\Roaming")),
    "qurwork-desktop",
    "qurwork-desktop.sqlite",
)
API_BASE = "https://llm.rrzu.com"
STATUS_URL = f"{API_BASE}/api/user/daily-reward/status"
CLAIM_URL = f"{API_BASE}/api/user/daily-reward/claim"
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "quwork_checkin.log")
FEISHU_CLIENT_DIR = os.environ.get(
    "FEISHU_CLIENT_DIR",
    os.path.expanduser(r"~\my-agent-hub\skills\antigravity\feishu-communicator\scripts"),
)


def log(msg: str) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def push_feishu(title: str, markdown: str, color: str = "blue") -> None:
    try:
        if FEISHU_CLIENT_DIR not in sys.path:
            sys.path.insert(0, FEISHU_CLIENT_DIR)
        import feishu_client  # type: ignore

        feishu_client.send_card(title, markdown, color=color)
    except Exception as exc:
        log(f"[WARN] 飞书推送失败: {exc}")


def load_session() -> dict:
    if not os.path.exists(SQLITE_PATH):
        raise FileNotFoundError(f"未找到 QuWork 数据库: {SQLITE_PATH}")
    # 拷贝到临时文件避免与运行中的 QuWork 客户端 WAL 锁冲突
    tmp_dir = tempfile.mkdtemp(prefix="quwork_db_")
    try:
        dst = os.path.join(tmp_dir, "qurwork-desktop.sqlite")
        shutil.copy2(SQLITE_PATH, dst)
        for suffix in ("-wal", "-shm"):
            src_extra = SQLITE_PATH + suffix
            if os.path.exists(src_extra):
                shutil.copy2(src_extra, dst + suffix)
        conn = sqlite3.connect(dst)
        try:
            row = conn.execute("SELECT session_json FROM auth_session WHERE id = 1").fetchone()
            if not row or not row[0]:
                raise RuntimeError("auth_session 为空，请先在 QuWork 客户端登录")
            return json.loads(row[0])
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def api_request(url: str, token: str, method: str = "GET") -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json",
    }
    data = b"{}" if method == "POST" else None
    if method == "POST":
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)


def main() -> int:
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        session = load_session()
    except Exception as exc:
        log(f"[ERR] 读取凭据失败: {exc}")
        push_feishu(
            "🚨 QuWork 自动签到凭据异常",
            f"**时间**：{now_str}\n**原因**：{exc}\n**建议**：请打开 QuWork 客户端确认已登录。",
            color="red",
        )
        return 1

    token = session.get("accessToken") or ""
    expires_at_ms = session.get("expiresAt") or 0
    user = session.get("user") or {}
    username = user.get("display_name") or user.get("username") or "未知账号"

    if not token:
        log("[ERR] accessToken 为空")
        push_feishu(
            "🚨 QuWork 自动签到失败",
            f"**时间**：{now_str}\n**原因**：accessToken 为空，请重新登录 QuWork。",
            color="red",
        )
        return 1

    days_left = None
    if expires_at_ms:
        exp_dt = datetime.datetime.fromtimestamp(expires_at_ms / 1000, tz=datetime.timezone.utc)
        now_utc = datetime.datetime.now(tz=datetime.timezone.utc)
        days_left = (exp_dt - now_utc).total_seconds() / 86400.0
        log(f"账号={username} | token 剩余有效期={days_left:.1f} 天")

    try:
        status_resp = api_request(STATUS_URL, token, method="GET")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200]
        log(f"[ERR] status HTTP {exc.code}: {body}")
        push_feishu(
            "🚨 QuWork 自动签到查询失败",
            f"**账号**：{username}\n**时间**：{now_str}\n**HTTP**：{exc.code}\n**详情**：{body}",
            color="red",
        )
        return 1
    except Exception as exc:
        log(f"[ERR] status 请求异常: {exc}")
        push_feishu(
            "🚨 QuWork 自动签到网络异常",
            f"**账号**：{username}\n**时间**：{now_str}\n**异常**：{exc}",
            color="red",
        )
        return 1

    if not status_resp.get("success"):
        log(f"[ERR] status 返回失败: {status_resp}")
        push_feishu(
            "🚨 QuWork 自动签到状态异常",
            f"**账号**：{username}\n**时间**：{now_str}\n**返回**：`{json.dumps(status_resp, ensure_ascii=False)[:240]}`",
            color="red",
        )
        return 1

    data = status_resp.get("data") or {}
    claimed = bool(data.get("claimed"))
    can_claim = bool(data.get("can_claim"))
    points = data.get("points")
    streak = data.get("consecutive_days")

    if claimed or not can_claim:
        log(f"[OK] 今日已签到 (points={points}, consecutive_days={streak})")
        if days_left is not None and days_left <= 3.0:
            push_feishu(
                "⚠️ QuWork 令牌即将到期",
                f"**账号**：{username}\n**状态**：今日已签（+{points} 积分，连签 {streak} 天）\n**提示**：登录令牌仅剩 **{days_left:.1f} 天**，请打开 QuWork 客户端刷新登录态。",
                color="orange",
            )
        return 0

    try:
        claim_resp = api_request(CLAIM_URL, token, method="POST")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200]
        log(f"[ERR] claim HTTP {exc.code}: {body}")
        push_feishu(
            "🚨 QuWork 自动签到领取失败",
            f"**账号**：{username}\n**时间**：{now_str}\n**HTTP**：{exc.code}\n**详情**：{body}",
            color="red",
        )
        return 1
    except Exception as exc:
        log(f"[ERR] claim 请求异常: {exc}")
        push_feishu(
            "🚨 QuWork 自动签到领取异常",
            f"**账号**：{username}\n**时间**：{now_str}\n**异常**：{exc}",
            color="red",
        )
        return 1

    if not claim_resp.get("success"):
        log(f"[ERR] claim 返回失败: {claim_resp}")
        push_feishu(
            "🚨 QuWork 自动签到失败",
            f"**账号**：{username}\n**时间**：{now_str}\n**返回**：`{json.dumps(claim_resp, ensure_ascii=False)[:240]}`",
            color="red",
        )
        return 1

    cdata = claim_resp.get("data") or {}
    got_pts = cdata.get("points") or points
    new_streak = cdata.get("consecutive_days") or streak
    log(f"[OK] 签到成功! +{got_pts} 积分, 连签 {new_streak} 天 | resp={json.dumps(claim_resp, ensure_ascii=False)}")
    extra = ""
    if days_left is not None and days_left <= 3.0:
        extra = f"\n⚠️ **提醒**：令牌仅剩 **{days_left:.1f} 天**，请尽快打开 QuWork 客户端续期。"
    push_feishu(
        f"✅ QuWork 每日签到成功 (+{got_pts} 积分)",
        f"**账号**：{username}\n**时间**：{now_str}\n**连续签到**：{new_streak} 天{extra}",
        color="green",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
