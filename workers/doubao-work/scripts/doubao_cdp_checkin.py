#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DoubaoWork 客户端 CDP 全自动每日签到脚本（方案 B）。

原理：
  1. 状态优先：先通过只读 detail 接口查询今日是否已签，已签则直接退出，不打扰桌面客户端。
  2. 未签时：复用或以 --remote-debugging-port=19223 拉起本机 D:\\DoubaoWork\\app\\DoubaoWork.exe。
  3. 在官方客户端原生渲染上下文中，通过 CDP 真实鼠标事件点击「立即签到」按钮，
     由客户端原生 bdticket.dll / TicketGuard 完成风控签名，100% 避免纯 HTTP 710010702 拦截。
  4. 签完复核到账状态，推送飞书群战报卡片（若启动前客户端未运行则自动退出释放内存）。
"""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import extract_doubao_token as edt  # type: ignore

DOUBAO_EXE = r"D:\DoubaoWork\app\DoubaoWork.exe"
CDP_PORT = 19223
LOG_PATH = os.path.join(HERE, "doubao_cdp_checkin.log")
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


def push_feishu(title: str, markdown: str, color: str = "green") -> None:
    try:
        if FEISHU_CLIENT_DIR not in sys.path:
            sys.path.insert(0, FEISHU_CLIENT_DIR)
        import feishu_client  # type: ignore

        feishu_client.send_card(title, markdown, color=color)
    except Exception as exc:
        log(f"[WARN] 飞书推送失败: {exc}")


def _no_proxy_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get_cdp_pages(port: int = CDP_PORT) -> list[dict]:
    try:
        with _no_proxy_opener().open(f"http://127.0.0.1:{port}/json/list", timeout=2) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return []


def find_chat_page(pages: list[dict]) -> dict | None:
    for p in pages:
        if p.get("type") == "page" and "doubaowork-chat/chat" in (p.get("url") or ""):
            return p
    return None


def is_doubao_running() -> bool:
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq DoubaoWork.exe", "/NH"],
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return "DoubaoWork.exe" in out
    except Exception:
        return False


def stop_doubao() -> None:
    subprocess.run(
        ["taskkill", "/F", "/IM", "DoubaoWork.exe"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def launch_doubao_cdp(port: int = CDP_PORT) -> None:
    # 使用 detached 启动，避免随脚本退出被杀
    DETACHED_PROCESS = 0x00000008
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    subprocess.Popen(
        [DOUBAO_EXE, f"--remote-debugging-port={port}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
    )


def query_readonly_status() -> dict:
    """只读查询当前签到状态（不会触发 710010702）。"""
    try:
        device_id, _ = edt.read_doubao_device_id()
        cookies, _ = edt.load_cookies(9222, None)
        if not cookies.get("sessionid"):
            return {"ok": False, "reason": "no_cookie"}
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        probe = edt.load_probe()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Cookie": cookie_str,
            "Origin": "https://www.doubao.com",
            "Referer": "https://www.doubao.com/",
            "User-Agent": (probe or {}).get(
                "user_agent",
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
            ),
        }
        q = edt.build_query(device_id)
        req = urllib.request.Request(
            f"https://www.doubao.com/alice/ug/campaign/v3/detail/?{q}",
            data=json.dumps({"campaign_group_code": "pc_incentive_task_mvp_v3"}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with _no_proxy_opener().open(req, timeout=15) as resp:
            detail = json.loads(resp.read().decode("utf-8", errors="replace"))
        if detail.get("code") != 0:
            return {"ok": False, "reason": f"code={detail.get('code')} {detail.get('msg')}"}
        data = detail.get("data") or {}
        return {
            "ok": True,
            "checked_in_today": bool(data.get("checked_in_today")),
            "streak": data.get("consecutive_checkin_days", 0),
            "total_amount": data.get("total_reward_amount", 0),
        }
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}


async def cdp_send(ws, msg_id: int, method: str, params: dict | None = None) -> dict:
    payload = {"id": msg_id, "method": method}
    if params:
        payload["params"] = params
    await ws.send(json.dumps(payload))
    for _ in range(30):
        raw = await ws.recv()
        obj = json.loads(raw)
        if obj.get("id") == msg_id:
            return obj
    return {}


async def click_checkin_in_client(ws_url: str) -> dict:
    import websockets

    async with websockets.connect(ws_url, proxy=None, max_size=None) as ws:
        mid = 1

        async def eval_js(expr: str):
            nonlocal mid
            res = await cdp_send(ws, mid, "Runtime.evaluate", {"expression": expr, "returnByValue": True})
            mid += 1
            return (res.get("result") or {}).get("result", {}).get("value")

        # 轮询最多 15 秒等待首页渲染完成并找到签到按钮
        find_js = r"""
        (() => {
          const bodyText = (document.body && document.body.innerText) || '';
          const btns = Array.from(document.querySelectorAll('button, [role="button"]')).filter(el => {
            const r = el.getBoundingClientRect();
            if (r.width < 10 || r.height < 10) return false;
            const t = (el.innerText || '').trim().replace(/\s+/g, ' ');
            return t === '立即签到' || /^立即签到/.test(t) || /^今日签到/.test(t) || t === '去签到';
          });
          let rewardHint = '';
          const m = bodyText.match(/今日签到领\s*\d+\s*额度/);
          if (m) rewardHint = m[0];
          if (btns.length > 0) {
            const r = btns[0].getBoundingClientRect();
            return {
              found: true,
              text: (btns[0].innerText || '').trim(),
              rewardHint,
              x: Math.round(r.x + r.width / 2),
              y: Math.round(r.y + r.height / 2),
              bodyLen: bodyText.length,
            };
          }
          const already = /已签到|明日再来|今日已领|明天再来/.test(bodyText);
          const needLogin = /立即登录|扫码登录|手机号登录/.test(bodyText);
          return {found: false, already, needLogin, rewardHint, bodyLen: bodyText.length};
        })()
        """

        # 轮询最多 35 秒等待首页渲染完成并找到签到按钮（兼容新机冷启动）
        state = None
        for _ in range(35):
            state = await eval_js(find_js)
            if state and (state.get("found") or state.get("already") or state.get("needLogin")):
                break
            await asyncio.sleep(1.0)

        if not state:
            return {"status": "error", "detail": "页面未能完成渲染"}
        if state.get("needLogin"):
            return {"status": "need_login", "detail": "DoubaoWork 客户端处于未登录状态"}
        if not state.get("found"):
            if state.get("already"):
                return {"status": "already_checked_in", "detail": "客户端界面显示今日已签到"}
            return {"status": "no_button", "detail": f"未找到立即签到按钮 (bodyLen={state.get('bodyLen')})"}

        x, y = state["x"], state["y"]
        reward_hint = state.get("rewardHint") or ""
        log(f"发现按钮「{state.get('text')}」({reward_hint}) @ ({x}, {y})，发送真实点击事件...")

        # 发送真实 CDP 鼠标移动 + 按下 + 抬起，触发原生 React 与风控签名
        for ev_type, btn, clicks in [("mouseMoved", "none", 0), ("mousePressed", "left", 1), ("mouseReleased", "left", 1)]:
            params = {"type": ev_type, "x": x, "y": y, "button": btn, "clickCount": clicks}
            await cdp_send(ws, mid, "Input.dispatchMouseEvent", params)
            mid += 1
            await asyncio.sleep(0.08)

        # 等待接口返回并检查按钮是否消失/变化
        for _ in range(8):
            await asyncio.sleep(1.0)
            after = await eval_js(find_js)
            if after and not after.get("found"):
                return {
                    "status": "clicked_ok",
                    "reward_hint": reward_hint,
                    "detail": "点击「立即签到」后按钮已消失，签到请求已提交",
                }

        return {
            "status": "clicked_pending",
            "reward_hint": reward_hint,
            "detail": "已点击「立即签到」，但按钮仍可见（需结合 detail 接口复核）",
        }


def main() -> int:
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 1. 状态优先：先用只读接口查今日是否已签
    pre = query_readonly_status()
    if pre.get("ok") and pre.get("checked_in_today"):
        log(f"[OK] 今日已签到（只读复核：连签 {pre['streak']} 天，累计 {pre['total_amount']} 额度），无需拉起客户端")
        return 0
    if pre.get("ok"):
        log(f"只读查询：今日尚未签到（连签={pre['streak']} 天，累计={pre['total_amount']} 额度），启动客户端 CDP 签到...")
    else:
        log(f"只读预检跳过 ({pre.get('reason')})，直接走客户端 CDP 签到...")

    # 2. 确保 DoubaoWork 客户端带 CDP 端口运行
    was_running = is_doubao_running()
    pages = get_cdp_pages(CDP_PORT)
    chat_page = find_chat_page(pages)

    if not chat_page:
        if not os.path.exists(DOUBAO_EXE):
            msg = f"未找到 DoubaoWork 客户端: {DOUBAO_EXE}"
            log(f"[ERR] {msg}")
            push_feishu("🚨 DoubaoWork 自动签到失败", f"**时间**：{now_str}\n**原因**：{msg}", color="red")
            return 1
        if was_running:
            log("检测到 DoubaoWork 正在运行但未开启调试端口，温和重启以启用 CDP...")
            stop_doubao()
            time.sleep(2)
        else:
            log("拉起 DoubaoWork 客户端 (CDP 端口 19223)...")
        launch_doubao_cdp(CDP_PORT)
        for _ in range(25):
            time.sleep(1)
            chat_page = find_chat_page(get_cdp_pages(CDP_PORT))
            if chat_page:
                break

    if not chat_page:
        msg = "拉起 DoubaoWork 后 25 秒内未检测到主窗口 CDP 页面"
        log(f"[ERR] {msg}")
        push_feishu("🚨 DoubaoWork 自动签到失败", f"**时间**：{now_str}\n**原因**：{msg}", color="red")
        return 1

    # 3. 在客户端原生环境点击「立即签到」
    try:
        click_res = asyncio.run(click_checkin_in_client(chat_page["webSocketDebuggerUrl"]))
    except Exception as exc:
        log(f"[ERR] CDP 交互异常: {exc}")
        push_feishu("🚨 DoubaoWork 自动签到异常", f"**时间**：{now_str}\n**异常**：{exc}", color="red")
        return 1

    log(f"客户端交互结果: {json.dumps(click_res, ensure_ascii=False)}")

    # 4. 等待 2 秒并用只读接口二次复核到账
    time.sleep(2)
    post = query_readonly_status()
    if post.get("ok"):
        log(f"签后复核: checked_in_today={post['checked_in_today']}, streak={post['streak']}, total={post['total_amount']}")

    # 如果脚本启动前客户端本来没开，签完自动关闭释放内存
    if not was_running:
        log("脚本启动前客户端未运行，签完自动关闭客户端。")
        stop_doubao()

    status = click_res.get("status")
    if (post.get("ok") and post.get("checked_in_today")) or status == "clicked_ok":
        reward_hint = click_res.get("reward_hint") or "每日额度"
        extra = ""
        if post.get("ok"):
            extra = f"\n**连续签到**：{post['streak']} 天\n**累计额度**：{post['total_amount']}"
        log("[OK] DoubaoWork 客户端 CDP 自动签到成功！")
        push_feishu(
            f"✅ DoubaoWork 自动签到成功（{reward_hint}）",
            f"**时间**：{now_str}\n**方式**：客户端原生 CDP 自动打卡{extra}",
            color="green",
        )
        return 0

    if status == "already_checked_in":
        log("[OK] 今日已签到（客户端页面确认）")
        return 0

    if status == "need_login":
        push_feishu(
            "⚠️ DoubaoWork 客户端需要重新登录",
            f"**时间**：{now_str}\n**原因**：客户端处于未登录状态，请打开 DoubaoWork 扫码/手机号登录。",
            color="orange",
        )
        return 1

    push_feishu(
        "⚠️ DoubaoWork 自动签到未确认",
        f"**时间**：{now_str}\n**状态**：`{status}`\n**详情**：{click_res.get('detail')}",
        color="orange",
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
