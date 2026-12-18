/**
 * DoubaoWork / 豆包电脑版 每日签到 —— Cloudflare Worker (支持飞书告警)
 *
 * 协议复用自 smart-open/TraeWorkAssistant (doubao_checkin.rs) + spdw666/multi-agent-checkin-dsh：
 *   1. POST /alice/ug/campaign/v3/detail/      body {"campaign_group_code":"pc_incentive_task_mvp_v3"}
 *      -> data.progress.total_amount / data.tasks[daily_signin].daily_checkin
 *   2. 未签时调 POST /alice/ug/campaign/landing/checkin  body {"scene":"pc_incentive_task_mvp_v3"}
 *      -> data.checked_in / reward_amount / continuous_days
 *
 * KV 键：
 *   db-cred  -> { sessionid, deviceId, cookies, ua, updatedAt }
 *   db-last  -> 上一次执行结果
 */

const DETAIL_BASE = 'https://www.doubao.com/alice/ug/campaign/v3/detail/';
const CHECKIN_BASE = 'https://www.doubao.com/alice/ug/campaign/landing/checkin';
const REFERER = 'https://www.doubao.com/pc/agent-explore';
const SCENE = 'pc_incentive_task_mvp_v3';
const DEFAULT_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 SamanthaDoubao/2.35.8';

const KV_CRED = 'db-cred';
const KV_LAST = 'db-last';

const SESSION_EXPIRED_CODE = 710012001;
const RISK_CONTROL_CODE = 710010702;

function beijingNow() {
  return new Date(Date.now() + 8 * 3600 * 1000).toISOString().replace('T', ' ').slice(0, 19);
}

async function notifyFeishuCard(env, { title, tag = '🚨', template = 'red', markdownContent }) {
  try {
    const appId = env.FEISHU_APP_ID;
    const appSecret = env.FEISHU_APP_SECRET;
    const receiveId = env.FEISHU_RECEIVE_ID;

    if (env.FEISHU_WEBHOOK_URL) {
      await fetch(env.FEISHU_WEBHOOK_URL, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          msg_type: 'interactive',
          card: {
            header: { title: { tag: 'plain_text', content: `${tag} ${title}` }, template },
            elements: [{ tag: 'div', text: { tag: 'lark_md', content: markdownContent } }],
          },
        }),
      });
      return;
    }

    if (appId && appSecret && receiveId) {
      const authResp = await fetch('https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json; charset=utf-8' },
        body: JSON.stringify({ app_id: appId, app_secret: appSecret }),
      });
      const authData = await authResp.json();
      if (authData.code === 0 && authData.tenant_access_token) {
        await fetch('https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json; charset=utf-8',
            Authorization: `Bearer ${authData.tenant_access_token}`,
          },
          body: JSON.stringify({
            receive_id: receiveId,
            msg_type: 'interactive',
            content: JSON.stringify({
              header: { title: { tag: 'plain_text', content: `${tag} ${title}` }, template },
              elements: [{ tag: 'div', text: { tag: 'lark_md', content: markdownContent } }],
            }),
          }),
        });
      }
    }
  } catch (err) {
    console.error('Feishu notify error:', err);
  }
}

function buildQuery(cred) {
  if (cred.queryString && typeof cred.queryString === 'string') {
    return cred.queryString.replace(/^\?/, '');
  }
  const params = new URLSearchParams({
    version_code: '20800',
    language: 'zh',
    device_platform: 'web',
    aid: '497858',
    real_aid: '497858',
    pc_version: '3.45.5',
    samantha_web: '1',
    web_platform: 'desktop',
    'use-olympus-account': '1',
  });
  if (cred.deviceId) {
    params.set('device_id', cred.deviceId);
  }
  return params.toString();
}

function buildCookieHeader(cred) {
  const map = new Map();
  if (cred.cookies && typeof cred.cookies === 'object') {
    for (const [k, v] of Object.entries(cred.cookies)) {
      if (k && v) map.set(k, String(v));
    }
  }
  if (cred.sessionid) map.set('sessionid', String(cred.sessionid));
  if (cred.sid_guard) map.set('sid_guard', String(cred.sid_guard));
  if (cred.msToken) map.set('msToken', String(cred.msToken));
  return Array.from(map.entries()).map(([k, v]) => `${k}=${v}`).join('; ');
}

async function callDoubao(baseUrl, cred, bodyObj) {
  const query = buildQuery(cred);
  const url = `${baseUrl}?${query}`;
  const headers = {
    'Content-Type': 'application/json',
    Accept: 'application/json, text/plain, */*',
    'User-Agent': cred.ua || DEFAULT_UA,
    Origin: 'https://www.doubao.com',
    Referer: REFERER,
    Cookie: buildCookieHeader(cred),
  };
  const csrf = cred.cookies?.passport_csrf_token || cred.passport_csrf_token;
  if (csrf) {
    headers['x-tt-passport-csrf-token'] = csrf;
  }

  const res = await fetch(url, {
    method: 'POST',
    headers,
    body: JSON.stringify(bodyObj),
  });
  const text = await res.text();
  if (res.status === 401 || res.status === 403) {
    throw new Error(`登录凭证被拒绝（HTTP ${res.status}），请重新提取 Doubao Cookie`);
  }
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch {
    throw new Error(`返回非 JSON：${text.slice(0, 160)}`);
  }
  return parsed;
}

async function run(env, force = false) {
  const now = new Date().toISOString();
  let result;
  try {
    const cred = await env.DB.get(KV_CRED, 'json');
    if (!cred || (!cred.sessionid && !cred.cookies?.sessionid)) {
      throw new Error('未配置 Doubao 凭证：请先运行 extract_doubao_token.py 推送一次');
    }

    const detail = await callDoubao(DETAIL_BASE, cred, { campaign_group_code: SCENE });
    if (detail.code === SESSION_EXPIRED_CODE) {
      throw new Error(`登录态已失效（code=${detail.code}），请重新登录豆包并同步 Cookie`);
    }
    if (detail.code !== 0) {
      throw new Error(`detail 查询失败 code=${detail.code}: ${detail.msg || '未知错误'}`);
    }

    const data = detail.data || {};
    const totalAmount = data.progress?.total_amount ?? null;
    const tasks = Array.isArray(data.tasks) ? data.tasks : [];
    const signinTask = tasks.find((t) => t.task_kind === 'daily_signin' || t.campaign_code === 'daily_signin');
    const dc = signinTask?.daily_checkin || {};
    const alreadyChecked = Boolean(dc.checked_in_today);
    const streakDays = dc.continuous_days ?? null;

    if (!signinTask) {
      result = {
        at: now,
        beijing_time: beijingNow(),
        ok: true,
        step: 'done',
        claim: 'activity-inactive',
        credits: totalAmount,
        streak_days: null,
      };
    } else if (alreadyChecked && !force) {
      result = {
        at: now,
        beijing_time: beijingNow(),
        ok: true,
        step: 'done',
        claim: 'already-checked-in',
        credits: totalAmount,
        streak_days: streakDays,
      };
    } else {
      const got = await callDoubao(CHECKIN_BASE, cred, { scene: SCENE, biz_params: {} });
      if (got.code === SESSION_EXPIRED_CODE) {
        throw new Error(`签到时登录态失效（code=${got.code}），请重新同步 Cookie`);
      }
      if (got.code === RISK_CONTROL_CODE) {
        result = {
          at: now,
          beijing_time: beijingNow(),
          ok: false,
          step: 'done',
          claim: `risk-control code=${got.code}`,
          credits: totalAmount,
          streak_days: streakDays,
          error: `${got.msg || '系统错误'} —— 需补充设备级 Cookie（ttwid/odin_tt/tt_scid）及匹配的 device_id`,
        };
      } else if (got.code !== 0) {
        result = {
          at: now,
          beijing_time: beijingNow(),
          ok: false,
          step: 'done',
          claim: `claim-failed code=${got.code}`,
          credits: totalAmount,
          streak_days: streakDays,
          error: got.msg || '上游拒绝',
        };
      } else {
        const reward = got.data?.reward_amount ?? dc.reward?.reward_amount ?? 200;
        const newStreak = got.data?.continuous_days ?? (streakDays != null ? streakDays + (alreadyChecked ? 0 : 1) : null);
        result = {
          at: now,
          beijing_time: beijingNow(),
          ok: true,
          step: 'done',
          claim: alreadyChecked && force ? 'claim-ok(forced,already-claimed)' : `claimed +${reward}`,
          credits: totalAmount != null ? totalAmount + (alreadyChecked ? 0 : reward) : reward,
          streak_days: newStreak,
        };
      }
    }
  } catch (err) {
    result = {
      at: now,
      beijing_time: beijingNow(),
      ok: false,
      step: 'failed',
      claim: 'error',
      error: err && err.message ? err.message : String(err),
    };
  }

  if (!result.ok) {
    await notifyFeishuCard(env, {
      title: 'DoubaoWork 自动签到失败告警',
      tag: '🚨',
      template: 'red',
      markdownContent: `**平台**：DoubaoWork (豆包工作)\n**时间**：${beijingNow()}\n**错误**：${result.error || result.claim}\n**建议**：请在 Chrome 登录 doubao.com 并运行 extract_doubao_token.py 重新同步凭证。`,
    });
  }

  await env.DB.put(KV_LAST, JSON.stringify(result));
  return result;
}

export default {
  async scheduled(event, env) {
    console.log('doubao cron fired at', new Date().toISOString());
    try {
      const result = await run(env);
      console.log('result:', JSON.stringify(result));
    } catch (err) {
      await notifyFeishuCard(env, {
        title: 'DoubaoWork 定时任务执行异常',
        tag: '🚨',
        template: 'red',
        markdownContent: `**平台**：DoubaoWork\n**时间**：${beijingNow()}\n**异常**：${err && err.message ? err.message : String(err)}`,
      });
    }
  },

  async fetch(request, env) {
    const url = new URL(request.url);

    if (url.pathname === '/status') {
      const last = await env.DB.get(KV_LAST, 'json');
      const cred = await env.DB.get(KV_CRED, 'json');
      return new Response(JSON.stringify({
        tokenSet: !!(cred && (cred.sessionid || cred.cookies?.sessionid)),
        updatedAt: cred?.updatedAt || null,
        deviceId: cred?.deviceId ? String(cred.deviceId).slice(0, 8) + '...' : null,
        cookieCount: cred?.cookies ? Object.keys(cred.cookies).length : 0,
        lastResult: last,
      }, null, 2), {
        headers: { 'Content-Type': 'application/json; charset=utf-8' },
      });
    }

    if (url.pathname === '/claim') {
      const key = url.searchParams.get('key') || request.headers.get('x-admin-key') || '';
      const adminKey = env.ADMIN_KEY || '';
      if (!adminKey || key !== adminKey) {
        return new Response(JSON.stringify({ ok: false, error: 'unauthorized' }), {
          status: 401,
          headers: { 'Content-Type': 'application/json; charset=utf-8' },
        });
      }

      if (request.method === 'POST') {
        try {
          const payload = await request.json();
          if (payload && (payload.sessionid || payload.cookies?.sessionid)) {
            await env.DB.put(KV_CRED, JSON.stringify({
              sessionid: payload.sessionid || payload.cookies?.sessionid || '',
              sid_guard: payload.sid_guard || payload.cookies?.sid_guard || '',
              msToken: payload.msToken || payload.cookies?.msToken || '',
              deviceId: payload.deviceId || '',
              cookies: payload.cookies || {},
              ua: payload.ua || '',
              queryString: payload.queryString || '',
              updatedAt: new Date().toISOString(),
            }));
          }
        } catch {
          // ignore empty body on manual POST trigger
        }
      } else {
        const sessionid = url.searchParams.get('sessionid');
        const deviceId = url.searchParams.get('deviceId');
        if (sessionid) {
          const existing = (await env.DB.get(KV_CRED, 'json')) || {};
          await env.DB.put(KV_CRED, JSON.stringify({
            ...existing,
            sessionid,
            deviceId: deviceId || existing.deviceId || '',
            updatedAt: new Date().toISOString(),
          }));
        }
      }

      const force = url.searchParams.get('force') === '1';
      const result = await run(env, force);
      return new Response(JSON.stringify(result, null, 2), {
        headers: { 'Content-Type': 'application/json; charset=utf-8' },
      });
    }

    if (url.pathname === '/test-notify') {
      const key = url.searchParams.get('key');
      const adminKey = env.ADMIN_KEY || '';
      if (!adminKey || key !== adminKey) {
        return new Response(JSON.stringify({ ok: false, error: 'unauthorized' }), {
          status: 401,
          headers: { 'Content-Type': 'application/json; charset=utf-8' },
        });
      }
      await notifyFeishuCard(env, {
        title: 'DoubaoWork 签到告警通道连通性测试',
        tag: 'ℹ️',
        template: 'blue',
        markdownContent: 'DoubaoWork (豆包工作) 每日自动签到已成功对接飞书告警总线！\n- 每日签到领 200 额度（30 天最高 8,800）\n- 静默打卡 + 异常红牌告警',
      });
      return new Response(JSON.stringify({ ok: true, msg: 'Test notification sent to Feishu' }), {
        headers: { 'Content-Type': 'application/json; charset=utf-8' },
      });
    }

    return new Response(
      'DoubaoWork daily checkin worker\n' +
      '  schedule: daily 09:15 Asia/Shanghai\n' +
      '  GET  /status  -> last result\n' +
      '  POST /claim?key=...  -> update cookies/deviceId & run\n' +
      '  GET  /test-notify?key=...  -> test feishu alert\n', {
      headers: { 'Content-Type': 'text/plain; charset=utf-8' },
    });
  },
};
