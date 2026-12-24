#!/usr/bin/env python3
"""DoubaoWork / 豆包电脑版 凭证提取、本地签到与 Worker 同步脚本。

协议复用自 smart-open/TraeWorkAssistant (doubao_checkin.rs) 与
spdw666/multi-agent-checkin-dsh (provider-doubao.mjs)。

用法：
  python extract_doubao_token.py                          # 检查本地 device_id 与 Chrome CDP 登录态
  python extract_doubao_token.py --local-checkin          # 直接本地执行一次每日签到（静默+失败飞书告警）
  python extract_doubao_token.py --push --worker URL --key KEY   # 提取凭证并推送到 Cloudflare Worker
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
CACHE_FILE = os.path.join(HERE, ".doubao_cookies_cache.json")
PROBE_FILE = os.path.join(HERE, ".doubao_probe_cache.json")
STATE_FILE = os.path.join(HERE, ".doubao_state.json")

DETAIL_BASE = "https://www.doubao.com/alice/ug/campaign/v3/detail/"
CHECKIN_BASE = "https://www.doubao.com/alice/ug/campaign/landing/checkin"
SCENE = "pc_incentive_task_mvp_v3"
REFERER = "https://www.doubao.com/pc/agent-explore"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 SamanthaDoubao/2.35.8"
)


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


def read_doubao_device_id():
    local_app = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    candidates = [
        os.path.join(local_app, "DoubaoWork", "User Data", "Local State"),
        os.path.join(local_app, "Doubao", "User Data", "Local State"),
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
                dev_id = (data.get("aha") or {}).get("device", {}).get("device_id", "")
                if isinstance(dev_id, str) and dev_id.strip():
                    return dev_id.strip(), path
            except Exception:
                pass
    return "", ""


async def fetch_cookies_from_cdp(cdp_port=9222):
    try:
        import websockets
    except ImportError:
        return {}
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{cdp_port}/json/list", timeout=2) as r:
            pages = json.loads(r.read().decode("utf-8"))
        ws_url = next(
            (p.get("webSocketDebuggerUrl") for p in pages if p.get("webSocketDebuggerUrl") and "doubao.com" in (p.get("url") or "")),
            None,
        ) or next((p.get("webSocketDebuggerUrl") for p in pages if p.get("webSocketDebuggerUrl")), None)
        if not ws_url:
            return {}
        async with websockets.connect(ws_url, proxy=None, max_size=None) as ws:
            await ws.send(json.dumps({
                "id": 1,
                "method": "Network.getCookies",
                "params": {"urls": ["https://www.doubao.com"]},
            }))
            for _ in range(10):
                resp = json.loads(await ws.recv())
                if resp.get("id") == 1:
                    clist = (resp.get("result") or {}).get("cookies") or []
                    return {c["name"]: c["value"] for c in clist if c.get("name") and c.get("value")}
            return {}
    except Exception:
        return {}


def load_cookies(cdp_port=9222, cookie_file=None):
    if cookie_file and os.path.exists(cookie_file):
        with open(cookie_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("sessionid"):
            return data, f"file:{cookie_file}"

    cookies = asyncio.run(fetch_cookies_from_cdp(cdp_port))
    if cookies.get("sessionid"):
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cookies, f, ensure_ascii=False, indent=2)
        return cookies, f"cdp:{cdp_port}"

    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            cached = json.load(f)
        if isinstance(cached, dict) and cached.get("sessionid"):
            return cached, f"cache:{CACHE_FILE}"

    return {}, "none"


def build_query(device_id):
    params = {
        "version_code": "20800",
        "language": "zh",
        "device_platform": "web",
        "aid": "497858",
        "real_aid": "497858",
        "pc_version": "3.45.5",
        "samantha_web": "1",
        "web_platform": "desktop",
        "use-olympus-account": "1",
    }
    if device_id:
        params["device_id"] = device_id
    return urllib.parse.urlencode(params)


def load_probe():
    if os.path.exists(PROBE_FILE):
        try:
            with open(PROBE_FILE, "r", encoding="utf-8") as f:
                p = json.load(f)
            if isinstance(p, dict) and (p.get("cookies") or {}).get("sessionid"):
                return p
        except Exception:
            pass
    return None


def call_doubao(base_url, cookies, device_id, body_obj, probe=None):
    qs = (probe or {}).get("queryString") or build_query(device_id)
    ua = (probe or {}).get("ua") or DEFAULT_UA
    url = f"{base_url}?{qs}"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": ua,
        "Origin": "https://www.doubao.com",
        "Referer": REFERER,
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v),
    }
    csrf = cookies.get("passport_csrf_token") or (probe or {}).get("x_tt_passport_csrf_token")
    if csrf:
        headers["x-tt-passport-csrf-token"] = csrf
    req = urllib.request.Request(
        url,
        data=json.dumps(body_obj).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def save_state(state_obj):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state_obj, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def notify_feishu_card(webhook_url, title, tag, template, message):
    if not webhook_url:
        try:
            feishu_dir = os.environ.get(
                "FEISHU_CLIENT_DIR",
                os.path.expanduser(r"~\my-agent-hub\skills\antigravity\feishu-communicator\scripts"),
            )
            if feishu_dir not in sys.path:
                sys.path.insert(0, feishu_dir)
            import feishu_client  # type: ignore
            feishu_client.send_card(f"{tag} {title}", message, color=template)
            return True
        except Exception:
            return False
    payload = {
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"tag": "plain_text", "content": f"{tag} {title}"}, "template": template},
            "elements": [{
                "tag": "div",
                "text": {"tag": "lark_md", "content": message},
            }],
        },
    }
    try:
        req = urllib.request.Request(
            webhook_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10).read()
        return True
    except Exception:
        return False


def run_local_checkin(cookies, device_id, env_vars, probe=None):
    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    now_bj = (now_utc + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
    webhook = env_vars.get("FEISHU_WEBHOOK_URL", "")

    if not cookies.get("sessionid"):
        msg = "未获取到 doubao.com 登录 Cookie（sessionid），请先运行 capture_doubao_probe.py --restart-doubao"
        save_state({"at": now_iso, "beijing_time": now_bj, "ok": False, "claim": "no-cookie", "error": msg})
        notify_feishu_card(webhook, "DoubaoWork 签到凭据缺失", "🚨", "red", f"**时间**：{now_bj}\n**错误**：{msg}")
        print(f"[FAIL] {msg}")
        return 1

    try:
        detail = call_doubao(DETAIL_BASE, cookies, device_id, {"campaign_group_code": SCENE}, probe=probe)
        if detail.get("code") != 0:
            msg = f"detail 查询失败 code={detail.get('code')}: {detail.get('msg', '')}"
            save_state({"at": now_iso, "beijing_time": now_bj, "ok": False, "claim": "detail-error", "error": msg})
            notify_feishu_card(webhook, "DoubaoWork 签到查询异常", "🚨", "red", f"**时间**：{now_bj}\n**错误**：{msg}")
            print(f"[FAIL] {msg}")
            return 1

        data = detail.get("data") or {}
        total_amount = (data.get("progress") or {}).get("total_amount")
        tasks = data.get("tasks") or []
        signin = next((t for t in tasks if t.get("task_kind") == "daily_signin" or t.get("campaign_code") == "daily_signin"), None)
        if not signin:
            save_state({"at": now_iso, "beijing_time": now_bj, "ok": True, "claim": "activity-inactive", "credits": total_amount, "streak_days": None})
            print(f"[OK] activity-inactive (total_amount={total_amount})")
            return 0

        dc = signin.get("daily_checkin") or {}
        streak = dc.get("continuous_days")
        if dc.get("checked_in_today"):
            save_state({"at": now_iso, "beijing_time": now_bj, "ok": True, "claim": "already-checked-in", "credits": total_amount, "streak_days": streak})
            print(f"[OK] already-checked-in streak={streak} total_amount={total_amount}")
            return 0

        got = call_doubao(CHECKIN_BASE, cookies, device_id, {"scene": SCENE, "biz_params": {}}, probe=probe)
        if got.get("code") == 0:
            reward = (got.get("data") or {}).get("reward_amount") or 200
            new_streak = (got.get("data") or {}).get("continuous_days") or streak
            new_total = (total_amount + reward) if isinstance(total_amount, int) else total_amount
            save_state({"at": now_iso, "beijing_time": now_bj, "ok": True, "claim": f"claimed +{reward}", "credits": new_total, "streak_days": new_streak})
            print(f"[OK] claimed +{reward} streak={new_streak} total_amount={new_total}")
            return 0

        if got.get("code") == 710010702:
            msg = f"今日尚未签到（连签={streak}天, 累计={total_amount}额度），纯 HTTP 触发 SDK 校验(710010702)，请在 DoubaoWork 客户端点一次「立即签到」"
            save_state({"at": now_iso, "beijing_time": now_bj, "ok": False, "claim": "pending-client-click", "credits": total_amount, "streak_days": streak, "error": "需客户端点击签到(710010702)"})
            notify_feishu_card(webhook, "DoubaoWork 今日待手动签到提醒", "⚠️", "orange", f"**时间**：{now_bj}\n**状态**：今日尚未签到（连签 {streak} 天，累计 {total_amount} 额度）\n**操作**：请在 `DoubaoWork` 客户端点一下「立即签到」领取 +200 额度。")
            print(f"[REMIND] {msg}")
            return 2

        msg = f"签到失败 code={got.get('code')}: {got.get('msg', '')}"
        save_state({"at": now_iso, "beijing_time": now_bj, "ok": False, "claim": f"code={got.get('code')}", "credits": total_amount, "streak_days": streak, "error": msg})
        notify_feishu_card(webhook, "DoubaoWork 自动签到失败告警", "🚨", "red", f"**时间**：{now_bj}\n**错误**：{msg}")
        print(f"[FAIL] {msg}")
        return 1
    except Exception as e:
        save_state({"at": now_iso, "beijing_time": now_bj, "ok": False, "claim": "error", "error": str(e)})
        notify_feishu_card(webhook, "DoubaoWork 自动签到异常", "🚨", "red", f"**时间**：{now_bj}\n**异常**：{e}")
        print(f"[FAIL] {e}")
        return 1


def push_to_worker(worker_url, admin_key, cookies, device_id, proxy):
    if not cookies.get("sessionid"):
        print("[FAIL] 未获取到 sessionid，无法推送到 Worker")
        return 1
    target = f"{worker_url.rstrip('/')}/claim?key={urllib.parse.quote(admin_key)}"
    payload = json.dumps({
        "sessionid": cookies.get("sessionid", ""),
        "sid_guard": cookies.get("sid_guard", ""),
        "msToken": cookies.get("msToken", ""),
        "deviceId": device_id,
        "cookies": cookies,
        "ua": DEFAULT_UA,
    }, ensure_ascii=False)

    cmd = ["curl.exe" if sys.platform == "win32" else "curl", "-sS", "--max-time", "30", "-X", "POST",
           "-H", "Content-Type: application/json", "-d", payload]
    if proxy:
        cmd += ["-x", proxy]
    cmd.append(target)
    out = subprocess.check_output(cmd, text=True, encoding="utf-8", errors="replace",
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    print(out)
    return 0


def main():
    parser = argparse.ArgumentParser(description="DoubaoWork 凭证提取与签到")
    parser.add_argument("--cdp-port", type=int, default=9222)
    parser.add_argument("--cookie-file", default="")
    parser.add_argument("--local-checkin", action="store_true", help="直接在本地执行签到")
    parser.add_argument("--push", action="store_true", help="推送凭证到 Cloudflare Worker")
    parser.add_argument("--worker", default=os.environ.get("DOUBAO_WORKER_URL", ""))
    parser.add_argument("--key", default=os.environ.get("DOUBAO_ADMIN_KEY", ""))
    parser.add_argument("--proxy", default="")
    args = parser.parse_args()

    env_vars = load_root_env()
    proxy = args.proxy or env_vars.get("PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or ""
    device_id, ls_path = read_doubao_device_id()
    probe = load_probe()
    cookies, source = load_cookies(args.cdp_port, args.cookie_file or None)
    if not cookies.get("sessionid") and probe:
        cookies = probe["cookies"]
        source = f"probe:{PROBE_FILE} ({probe.get('captured_at', '')})"
    elif probe and cookies.get("sessionid"):
        # 使用最新抓取的 Cookie，同时保留 probe 里的设备/请求模板元数据
        probe = dict(probe)
        probe["cookies"] = cookies

    print(f"device_id : {device_id or '(未找到)'} (source={ls_path or 'none'})")
    print(f"cookies   : {len(cookies)} 个, sessionid={'有' if cookies.get('sessionid') else '无'}, ttwid={'有' if cookies.get('ttwid') else '无'} (source={source})")

    if args.local_checkin:
        sys.exit(run_local_checkin(cookies, device_id, env_vars, probe=probe))
    if args.push:
        worker_url = args.worker or env_vars.get("DOUBAO_WORKER_URL", "")
        if not worker_url or not args.key:
            print("[FAIL] --push 需要 --worker 和 --key（或设置 DOUBAO_WORKER_URL / DOUBAO_ADMIN_KEY）")
            sys.exit(1)
        sys.exit(push_to_worker(worker_url, args.key, cookies, device_id, proxy))


if __name__ == "__main__":
    main()
