#!/usr/bin/env python3
"""Qoder CN 无客户端 OAuth PKCE 登录与 Worker 同步脚本。

协议复用自 smart-open/TraeWorkAssistant (qoder_oauth.rs)：
  1. 浏览器打开阿里云 SSO 登录页，完成后回跳设备授权页
  2. 轮询 GET https://openapi.qoder.com.cn/api/v1/deviceToken/poll 获取 30 天 token 与 360 天 refresh_token
  3. 推送到 Qoder CN Cloudflare Worker (/claim?key=...&token=...) 并触发当日 100 Credits 领取

用法：
  python qoder_oauth_login.py --push
"""

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
CACHE_FILE = os.path.join(HERE, ".qoder_oauth_cache.json")

SSO_LOGIN_BASE = "https://qoder.cn/sso/login/aliyun"
DEVICE_AUTH_BASE = "https://qoder.cn/device/selectAccounts"
OPEN_API_BASE = "https://openapi.qoder.com.cn"
DEVICE_AUTH_CLIENT_ID = "732aef47-9cf2-46a2-95fe-4cebb5d0d1fa"
CLIENT_UA = "Qoder/1.1.75"


def load_root_env():
    env_file = os.path.join(ROOT_DIR, ".env")
    env_vars = {}
    if os.path.exists(env_file):
        with open(env_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env_vars[k.strip()] = v.strip()
    return env_vars


def find_admin_key():
    if os.environ.get("QODER_ADMIN_KEY"):
        return os.environ["QODER_ADMIN_KEY"].strip()
    for p in [
        r"D:\WorkBuddy-Data\workspace\wb-checkin\qoder-worker\wrangler.toml",
        os.path.join(HERE, "..", "wrangler.toml"),
    ]:
        if os.path.exists(p):
            try:
                txt = open(p, "r", encoding="utf-8").read()
                m = re.search(r'ADMIN_KEY\s*=\s*"([^"]+)"', txt)
                if m:
                    return m.group(1)
            except Exception:
                pass
    return ""


def build_device_flow():
    verifier = uuid.uuid4().hex + uuid.uuid4().hex
    nonce = str(uuid.uuid4())
    machine_id = str(uuid.uuid4())
    digest = hashlib.sha256(verifier.encode("utf-8")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    device_url = (
        f"{DEVICE_AUTH_BASE}?challenge={challenge}&challenge_method=S256"
        f"&nonce={nonce}&machine_id={machine_id}&directLogin=true&client_id={DEVICE_AUTH_CLIENT_ID}"
    )
    auth_url = f"{SSO_LOGIN_BASE}?oauth_callback={urllib.parse.quote(device_url, safe='')}"
    return {
        "verifier": verifier,
        "nonce": nonce,
        "machine_id": machine_id,
        "auth_url": auth_url,
    }


def poll_once(flow):
    url = (
        f"{OPEN_API_BASE}/api/v1/deviceToken/poll"
        f"?nonce={urllib.parse.quote(flow['nonce'])}"
        f"&verifier={urllib.parse.quote(flow['verifier'])}"
        f"&challenge_method=S256"
    )
    req = urllib.request.Request(url, headers={"User-Agent": CLIENT_UA, "Accept": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception:
        return 0, None


def push_to_worker(worker_url, admin_key, token, proxy):
    url = f"{worker_url.rstrip('/')}/claim?key={urllib.parse.quote(admin_key)}&token={urllib.parse.quote(token, safe='')}"
    cmd = ["curl.exe" if sys.platform == "win32" else "curl", "-sS", "--max-time", "30"]
    if proxy:
        cmd += ["-x", proxy]
    cmd.append(url)
    return subprocess.check_output(cmd, text=True, encoding="utf-8", errors="replace")


def main():
    parser = argparse.ArgumentParser(description="Qoder CN 无客户端 OAuth 登录与同步")
    parser.add_argument("--push", action="store_true", help="登录后推送到 Worker 并触发签到")
    parser.add_argument("--worker", default="")
    parser.add_argument("--key", default="")
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    env_vars = load_root_env()
    worker_url = args.worker or env_vars.get("QODER_WORKER_URL", "")
    admin_key = args.key or find_admin_key()
    proxy = env_vars.get("PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or ""

    flow = build_device_flow()
    print("请在浏览器中打开以下链接完成 Qoder CN 登录授权：")
    print(flow["auth_url"])
    if not args.no_browser:
        webbrowser.open(flow["auth_url"])

    print(f"\n正在等待授权确认（超时 {args.timeout} 秒）...")
    deadline = time.time() + args.timeout
    token_data = None
    while time.time() < deadline:
        status, body = poll_once(flow)
        if status == 200 and isinstance(body, dict):
            tok = body.get("token") or body.get("accessToken") or (body.get("data") or {}).get("token")
            if tok:
                token_data = body
                break
        time.sleep(1.5)

    if not token_data:
        print("[FAIL] 等待浏览器登录授权超时", file=sys.stderr)
        return 1

    token = token_data.get("token") or token_data.get("accessToken") or (token_data.get("data") or {}).get("token")
    refresh_token = token_data.get("refresh_token") or (token_data.get("data") or {}).get("refresh_token") or ""
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "token": token,
            "refresh_token": refresh_token,
            "expires_in": token_data.get("expires_in"),
            "refresh_token_expires_in": token_data.get("refresh_token_expires_in"),
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }, f, ensure_ascii=False, indent=2)

    print(f"[OK] 授权成功！已获取 token (len={len(token)})，缓存至 {CACHE_FILE}")

    if args.push:
        if not worker_url or not admin_key:
            print("[FAIL] 缺少 QODER_WORKER_URL 或 ADMIN_KEY", file=sys.stderr)
            return 1
        print("正在推送至 Qoder CN Worker 并触发今日签到...")
        res = push_to_worker(worker_url, admin_key, token, proxy)
        print(res)
    return 0


if __name__ == "__main__":
    sys.exit(main())
