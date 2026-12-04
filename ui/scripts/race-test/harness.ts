// 前端消息流竞态 harness：真实跑 ui 的 zustand store，mock fetch + FakeEventSource 驱动 SSE。
// 覆盖「吞消息」（S1-S10，2026-10-26）与「重复回显」（D1/D2，2026-12-04）两类回归。
// 每个场景独立进程跑（resync 有 5s 模块级冷却）：`npm run race-test`（run.mjs 打包+逐场景）。
import './stub';                       // 必须最先 import（esbuild 按序求值）
import { useStore } from '../../src/stores/sessions';

const sidA = 'sess-A', sidB = 'sess-B';
const sleep = (ms: number) => new Promise(r => setTimeout(r, ms));
const clone = (x: any) => JSON.parse(JSON.stringify(x));

// ---------------- 内存服务器 ----------------
const now = () => new Date().toISOString();
let nextTid = 100, nextMid = 500;
const db: Record<string, { messages: any[]; turns: any[] }> = {
  [sidA]: {
    messages: [
      { id: 1, turn_id: 11, role: 'user', content: '历史问题', blocks_json: null, created_at: now() },
      { id: 2, turn_id: 11, role: 'assistant', content: '历史回答', blocks_json: null, created_at: now() },
    ],
    turns: [{ id: 11, session_id: sidA, status: 'done', mode: 'foreground' }],
  },
  [sidB]: {
    messages: [{ id: 3, turn_id: 31, role: 'user', content: 'B会话消息', blocks_json: null, created_at: now() }],
    turns: [{ id: 31, session_id: sidB, status: 'done', mode: 'foreground' }],
  },
};

const cfg = {
  postCommitDelay: 0,      // POST 到达→服务端落库
  postRespondDelay: 0,     // 落库→响应发出（模拟慢响应）
  getDelay: 0,             // GET 到达→响应发出
  steerDelay: 0,
  steerOk: true,
  postFail: false,
  onCommit: null as ((tid: number) => void) | null,
};

const jresp = (data: any, status = 200) => ({
  ok: status < 400, status, json: async () => data,
});

const detail = (sid: string) => ({
  ...clone(db[sid]), artifacts: [], subtasks: [],
  params: {}, params_effective: {}, params_profile: {}, skills_available: [],
  messages_folded: 0,
});

(globalThis as any).fetch = async (url: string, init?: any) => {
  const u = url as string, m = (init?.method ?? 'GET').toUpperCase();
  // 快照在「到达时刻」读库（真实服务端语义），响应可延迟
  if (u === '/api/sessions' && m === 'GET') return jresp({ sessions: [sessRow(sidA), sessRow(sidB)] });
  let mm = /^\/api\/sessions\/([^/]+)(\/.*)?$/.exec(u);
  if (mm) {
    const sid = decodeURIComponent(mm[1]), sub = mm[2] ?? '';
    if (sub === '' && m === 'GET') { const snap = detail(sid); await sleep(cfg.getDelay); return jresp(snap); }
    if (sub === '/timeline') return jresp({ timeline: [] });
    if (sub === '/live') return jresp({ live: liveOf(sid) });
    if (sub === '/messages' && m === 'POST') {
      const body = JSON.parse(init.body);
      await sleep(cfg.postCommitDelay);
      const tid = ++nextTid;
      const turn = { id: tid, session_id: sid, status: 'queued', mode: body.mode ?? 'foreground' };
      db[sid].turns.push(turn);
      db[sid].messages.push({ id: ++nextMid, turn_id: tid, role: 'user', content: body.text, blocks_json: null, created_at: now() });
      cfg.onCommit?.(tid);
      await sleep(cfg.postRespondDelay);
      if (cfg.postFail) throw new Error('模拟网络中断');
      return jresp({ turn });
    }
    if (sub === '/steer' && m === 'POST') { await sleep(cfg.steerDelay); return jresp({ ok: true, steered: cfg.steerOk }); }
  }
  return jresp({});
};

function sessRow(id: string) {
  return { id, title: id, profile: 'assistant', status: 'active', session_fresh: 0,
    claude_session_id: null, cost_usd: 0, created_at: now(), updated_at: now() };
}
function liveOf(sid: string) {
  const act = db[sid].turns.find(t => t.status === 'running') ?? db[sid].turns.find(t => t.status === 'queued');
  if (!act) return null;
  return { turnId: act.id, status: act.status, items: [], todos: [], startedAt: now() };
}

// ---------------- SSE 驱动 ----------------
async function open(sid: string) {
  await useStore.getState().openSession(sid);
  await sleep(5);                       // 等 connectSse 的 .then 微任务落定
}
function fireSSE(type: string, data: any) {
  const es = useStore.getState().es as any;
  if (!es?._fire) throw new Error('SSE 未连接');
  es._fire(type, data);
}
const S = () => useStore.getState();
const userMsgs = () => S().messages.filter(m => m.role === 'user');

// ---------------- 场景 ----------------
const scenarios: Record<string, () => Promise<void>> = {

  // S1 主根因：发送→切窗回来 resync（快照早于落库）→POST 响应后到
  async s1_resync_swallow() {
    cfg.postCommitDelay = 100; cfg.postRespondDelay = 30;
    await open(sidA);
    const p = S().sendMessage('第一条新消息');
    await sleep(10);
    await S().resync();                 // GET 在 t≈10 读库（落库前）
    await p; await sleep(50);
    const hit = userMsgs().filter(m => m.content === '第一条新消息');
    if (hit.length !== 1 || hit[0].turn_id == null)
      throw new Error(`S1 吞消息: ${JSON.stringify(hit.map(m => [m.id, m.turn_id]))}`);
  },

  // S2 连续发送+上一 turn 恰好终态：终态 300ms 回填的快照早于新 POST 落库
  async s2_turn_done_refetch_swallow() {
    db[sidA].turns[0].status = 'running';       // 历史 turn 在跑
    cfg.postCommitDelay = 500; cfg.postRespondDelay = 10;
    await open(sidA);
    const p = S().sendMessage('接续消息');
    await sleep(20);
    fireSSE('turn_done', { turn_id: 11 });      // 300ms 后回填，快照 t≈320 < 落库 t≈520
    await p; await sleep(600);
    const hit = userMsgs().filter(m => m.content === '接续消息');
    if (hit.length !== 1 || hit[0].turn_id == null)
      throw new Error(`S2 吞消息: ${JSON.stringify(hit.map(m => [m.id, m.turn_id]))}`);
  },

  // S3 连续双发：唯一乐观 id + turns 去重（旧代码同毫秒撞 -Date.now()）
  async s3_consecutive_sends() {
    cfg.postCommitDelay = 40;
    cfg.postRespondDelay = 200;         // a 慢 b 快 → 乱序落定
    cfg.onCommit = tid => fireSSE('turn_queued', { turn_id: tid, mode: 'foreground' });
    await open(sidA);
    const pa = S().sendMessage('连发甲');
    const pb = S().sendMessage('连发乙');
    await Promise.all([pa, pb]); await sleep(80);
    const a = userMsgs().find(m => m.content === '连发甲');
    const b = userMsgs().find(m => m.content === '连发乙');
    if (!a || !b) throw new Error('S3 丢消息');
    if (a.turn_id == null || b.turn_id == null || a.turn_id === b.turn_id)
      throw new Error(`S3 turn_id 错乱: a=${a.turn_id} b=${b.turn_id}`);
    if (S().messages[S().messages.length - 2] !== a || S().messages[S().messages.length - 1] !== b)
      throw new Error('S3 顺序错乱');
    for (const t of [a.turn_id, b.turn_id])
      if (S().turns.filter(x => x.id === t).length !== 1) throw new Error('S3 turns 重复');
  },

  // S4 发送后切会话：A 的 turn 不许写进 B；切回 A 服务端已落库
  async s4_session_switch_contamination() {
    cfg.postCommitDelay = 60; cfg.postRespondDelay = 120;
    await open(sidA);
    const p = S().sendMessage('A 的消息');
    await sleep(10);
    await open(sidB);
    await p; await sleep(30);
    if (S().messages.some(m => m.content === 'A 的消息'))
      throw new Error('S4 A 消息污染 B 会话');
    if (S().turns.some(t => t.session_id === sidA && t.id > 50))
      throw new Error('S4 A turn 污染 B 会话');
    await open(sidA);
    const hit = userMsgs().filter(m => m.content === 'A 的消息');
    if (hit.length !== 1 || hit[0].turn_id == null)
      throw new Error(`S4 切回后吞消息: ${JSON.stringify(hit.map(m => m.id))}`);
  },

  // S5 A→B→A 快速切回：A 的重进快照早于 POST 落库
  async s5_switch_back_stale_snapshot() {
    cfg.postCommitDelay = 200; cfg.postRespondDelay = 10;
    await open(sidA);
    const p = S().sendMessage('闪切消息');
    await sleep(10);
    await open(sidB);
    await sleep(10);
    await open(sidA);                   // GET t≈25 < 落库 t≈210
    await p; await sleep(60);
    const hit = userMsgs().filter(m => m.content === '闪切消息');
    if (hit.length !== 1 || hit[0].turn_id == null)
      throw new Error(`S5 吞消息: ${JSON.stringify(hit.map(m => [m.id, m.turn_id]))}`);
    if (!S().turns.some(t => t.id === hit[0].turn_id)) throw new Error('S5 turn 行丢失');
  },

  // S6 快照已含服务端副本 + POST 响应后到：不得双条
  async s6_no_duplicate() {
    cfg.postCommitDelay = 50; cfg.postRespondDelay = 150;
    await open(sidA);
    const p = S().sendMessage('去重消息');
    await sleep(70);                    // 落库后（t=50），响应前（t=200）
    fireSSE('resync', { messages: clone(db[sidA].messages), turns: clone(db[sidA].turns) });
    await p; await sleep(40);
    const hit = userMsgs().filter(m => m.content === '去重消息');
    if (hit.length !== 1) throw new Error(`S6 双条: ${hit.length}`);
  },

  // S7 排队消息被别处撤回（POST 响应前）：不复活
  async s7_retracted_while_inflight() {
    cfg.postCommitDelay = 50; cfg.postRespondDelay = 250;
    await open(sidA);
    const p = S().sendMessage('将被撤回');
    await sleep(80);                    // 已落库（turn queued），响应未回
    const turn = db[sidA].turns.find(t => t.status === 'queued' && t.id > 50)!;
    db[sidA].turns = db[sidA].turns.filter(t => t.id !== turn.id);
    db[sidA].messages = db[sidA].messages.filter(m => m.turn_id !== turn.id);
    fireSSE('turn_deleted', { turn_id: turn.id });
    await p; await sleep(80);
    if (userMsgs().some(m => m.content === '将被撤回'))
      throw new Error('S7 已撤回消息复活');
  },

  // S8 插话：受理回执乐观回显（SSE 掉线窗口可见）+ SSE 事件收编不双条
  async s8_steer_display() {
    db[sidA].turns[0].status = 'running';
    await open(sidA);
    // 8a 回执先到、SSE 后到 → 收编补 id
    cfg.steerDelay = 20;
    const p1 = S().steerOrSend('插话其一');
    await p1;
    let items = S().live!.items.filter(i => i.kind === 'steer') as any[];
    if (items.length !== 1 || items[0].text !== '插话其一')
      throw new Error('S8a 插话无本地回显');
    fireSSE('steer', { turn_id: 11, text: '插话其一', id: 'st-1' });
    items = S().live!.items.filter(i => i.kind === 'steer') as any[];
    if (items.length !== 1 || items[0].id !== 'st-1') throw new Error('S8a 未收编/双条');
    // 8b SSE 先到、回执后到 → 插入查重
    cfg.steerDelay = 150;
    const p2 = S().steerOrSend('插话其二');
    await sleep(40);
    fireSSE('steer', { turn_id: 11, text: '插话其二', id: 'st-2' });
    await p2; await sleep(20);
    const t2 = S().live!.items.filter(i => (i as any).kind === 'steer' && (i as any).text === '插话其二') as any[];
    if (t2.length !== 1 || t2[0].id !== 'st-2') throw new Error('S8b 双条/无 id');
  },

  // S9 发送失败：乐观撤除 + 草稿回填 + 告警（原有行为不回归）
  async s9_failure_rollback() {
    cfg.postFail = true; cfg.postCommitDelay = 30;
    await open(sidA);
    const before = S().messages.length;
    await S().sendMessage('会失败的消息').catch(() => {});
    await sleep(40);
    if (S().messages.length !== before) throw new Error('S9 乐观消息未撤除');
    const alerted = (globalThis as any).__alerts as string[];
    if (!alerted.some(a => a.includes('发送失败'))) throw new Error('S9 未告警');
  },

  // S10 已落定 + 陈旧快照后到（读取早于落库、落地晚于落定）
  async s10_stale_snapshot_after_settle() {
    cfg.postCommitDelay = 100; cfg.postRespondDelay = 10;
    cfg.getDelay = 400;                 // GET t=0 读库（陈旧），t=400 才落地
    await open(sidA); cfg.getDelay = 0;
    const p = S().sendMessage('陈旧快照');
    await sleep(10);
    const rp = S().resync();            // 读库 t≈10 < 落库 t≈110；落地 t≈410 > 落定 t≈120
    await p; await rp; await sleep(60);
    const hit = userMsgs().filter(m => m.content === '陈旧快照');
    if (hit.length !== 1 || hit[0].turn_id == null)
      throw new Error(`S10 吞消息: ${JSON.stringify(hit.map(m => [m.id, m.turn_id]))}`);
    if (!S().turns.some(t => t.id === hit[0].turn_id)) throw new Error('S10 turn 行丢失');
  },

  // ---- 重复回显（12-04 用户报障「前端回显还是偶发重复」）----
  // D1 普通发送→POST 落定→turn_done 300ms 回填（快照含服务端副本）：必须恰好 1 条
  async d1_turn_done_backfill_duplicate() {
    await open(sidA);
    const p = S().sendMessage('普通消息');
    await p; await sleep(20);
    const tid = S().turns[S().turns.length - 1].id;
    fireSSE('turn_started', { turn_id: tid });
    db[sidA].turns.find(t => t.id === tid)!.status = 'done';
    fireSSE('turn_done', { turn_id: tid });
    await sleep(450);
    const hit = userMsgs().filter(m => m.content === '普通消息');
    if (hit.length !== 1) throw new Error(`D1 重复回显: ${JSON.stringify(hit.map(m => [m.id, m.turn_id]))}`);
  },
  // D2 长会话（本地已比服务端尾窗多出更早历史 → head 非空）：同上流程
  async d2_long_session_backfill_duplicate() {
    for (let i = 0; i < 6; i++) {           // 本地 2 条 + 6 = 8；服务端尾窗截到 5 → head=3
      db[sidA].turns.push({ id: 90 + i, session_id: sidA, status: 'done', mode: 'foreground' });
      db[sidA].messages.push({ id: 10 + i, turn_id: 90 + i, role: i % 2 ? 'assistant' : 'user', content: '旧' + i, blocks_json: null, created_at: now() });
    }
    const realFetch = (globalThis as any).fetch;
    (globalThis as any).fetch = async (url: string, init?: any) => {
      const r = await realFetch(url, init);
      const u = url as string;
      if (/^\/api\/sessions\/[^/]+$/.test(u) && !(init?.method)) {
        const d = await r.json(); d.messages = d.messages.slice(-5); return jresp(d);
      }
      return r;
    };
    await open(sidA);
    const before = S().messages.length;
    const p = S().sendMessage('长会话新消息');
    await p; await sleep(20);
    const tid = S().turns[S().turns.length - 1].id;
    fireSSE('turn_started', { turn_id: tid });
    db[sidA].turns.find(t => t.id === tid)!.status = 'done';
    fireSSE('turn_done', { turn_id: tid });
    await sleep(450);
    const hit = userMsgs().filter(m => m.content === '长会话新消息');
    const total = S().messages.length;
    if (hit.length !== 1) throw new Error(`D2 重复回显(before=${before}, after=${total}): ${JSON.stringify(hit.map(m => [m.id, m.turn_id]))}`);
    if (total !== before + 1) throw new Error(`D2 总数漂移（harness POST 只落用户行） before=${before} after=${total}`);
  },
};

// ---------------- main ----------------
const name = process.argv[2];
const fn = scenarios[name];
if (!fn) { console.error('未知场景:', name, '| 可用:', Object.keys(scenarios).join(' ')); process.exit(2); }
fn().then(
  () => { console.log('PASS', name); process.exit(0); },
  e => { console.error('FAIL', name, '-', e instanceof Error ? e.message : e); process.exit(1); },
);
