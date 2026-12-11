import { useEffect, useState } from 'react';
import { useStore } from '../stores/sessions';
import type { PlanQuestion } from '../stores/sessions';
import { ChevronDown, ChevronRight, Copy, Pencil } from './icons';
import { toast } from '../stores/toasts';

/** 规划模式计划卡（rev22 首建 / rev23 交互增强）：plan 轮产出的结构化计划
 * 待裁决。批准执行 / 放弃；修订不走按钮（直接发新消息即修订，平台会再进
 * plan 轮）。Claude Code plan mode 的平台化：无头环境里「交互确认」= 异步卡。
 *
 * rev23 卡上交互（不再只读）：
 * - 步骤：勾选纳入/剔除 + 行内编辑（批准时回传 steps 覆盖）
 * - 文件/风险：折叠展示（长计划不霸屏）
 * - 提问（2026-12-11 选项批）：可枚举的问题渲染成可点选的选项胶囊，模型推荐
 *   的默认项预选并标「默认」徽章，另有「自定义」入口弹多行输入框；无选项的
 *   开放问题才是纯文本输入（全宽美化）。答复随批准注入执行指令。
 * - 整卡可折叠 + 复制计划为 markdown。 */

/** 问题项归一（后端收割已归一；旧 kv/未知来源的纯字符串在此兑底） */
function normQ(x: PlanQuestion | string): PlanQuestion {
  if (typeof x === 'string') return { q: x, options: [], default: null };
  return { q: x.q ?? '', options: Array.isArray(x.options) ? x.options : [],
           default: typeof x.default === 'number' ? x.default : null };
}

export default function PlanCard() {
  const plan = useStore(s => s.plan);
  const live = useStore(s => !!s.live);          // 会话里有 turn 在跑（仅用于提示，不再禁用按钮）
  // 裁决在途态：按钮只防重复点击，不因「会话里有 turn 在跑」而禁用——此前
  // disabled={busy} 让晚到插话转发的修订轮跑多久，批准/放弃就灰多久（2026-12-11
  // 用户现场：插话被转发成 20 分钟修订轮，按钮全程不可点，只好复制卡片文字发消息）。
  // 批准/放弃本身是投排队消息，当前轮结束后自然生效；后端裁决时作废排队中的规划轮。
  const [deciding, setDeciding] = useState(false);
  // 卡上编辑态：steps {text, on}；问题项=选项胶囊选中下标 sel（null=未选）+
  // 自定义/无选项题的文本 answers；plan 变更（新修订轮）重置
  const [steps, setSteps] = useState<{ text: string; on: boolean }[]>([]);
  const [sel, setSel] = useState<(number | null)[]>([]);
  const [custom, setCustom] = useState<boolean[]>([]);
  const [answers, setAnswers] = useState<string[]>([]);
  const [editing, setEditing] = useState<number | null>(null);
  const [collapsed, setCollapsed] = useState(false);
  // 打回修改（2026-11-23 复盘）：写意见 → 作为消息发出 → 平台带着这一版计划
  // 重新规划（版本号 +1）。此前修订只能自己在输入框组织措辞，卡上无入口。
  const [reviseOpen, setReviseOpen] = useState(false);
  const [revise, setRevise] = useState('');
  const [revising, setRevising] = useState(false);
  const qitems = (plan?.questions ?? []).map(normQ).filter(qd => qd.q);
  useEffect(() => {
    setSteps((plan?.steps ?? []).map(text => ({ text, on: true })));
    const qs = (plan?.questions ?? []).map(normQ).filter(qd => qd.q);
    setSel(qs.map(qd => qd.default));            // 模型推荐的默认项预选
    setCustom(qs.map(() => false));
    setAnswers(qs.map(() => ''));
    setEditing(null);
    setCollapsed(false);
    setReviseOpen(false);
    setRevise('');
    setRevising(false);                  // 新版计划到达：清「重新规划中」
  }, [plan]);
  if (!plan) return null;
  const fallback = !plan.steps.length && !!plan.raw;
  const chosen = steps.filter(s => s.on && s.text.trim());
  // 每题的有效答复：自定义态=文本；选了选项=选项原文；未选且无自定义=空
  // （空+模型标了默认 → 后端批准时自动应用默认项）
  const effAnswers = qitems.map((qd, i) =>
    custom[i] ? (answers[i] ?? '').trim()
    : sel[i] != null && sel[i] >= 0 && sel[i] < qd.options.length
      ? qd.options[sel[i]] : '');
  const answeredN = effAnswers.filter(a => a).length;

  const doApprove = async () => {
    if (deciding) return;
    const opts: { steps?: string[]; answers?: string[] } = {};
    if (plan.steps.length) {
      if (chosen.length !== plan.steps.length || steps.some((s, i) => s.text !== plan.steps[i])) {
        opts.steps = chosen.map(s => s.text.trim());
      }
    }
    if (plan.questions.length && answeredN) opts.answers = effAnswers;
    setDeciding(true);
    try {
      await useStore.getState().decidePlan('approve', opts);
    } finally {
      setDeciding(false);
    }
  };

  const doAbort = async () => {
    if (deciding) return;
    setDeciding(true);
    try {
      await useStore.getState().decidePlan('abort');
    } finally {
      setDeciding(false);
    }
  };

  /** 打回：修订意见走普通消息通道——未裁决计划在场时平台自动再进规划轮
   *  （免任务形态判定，且把这一版计划带进修订轮提示）。 */
  const doRevise = () => {
    const text = revise.trim();
    if (!text) return;
    setRevise('');
    setReviseOpen(false);
    setRevising(true);
    void useStore.getState().sendMessage(`【计划修订意见】${text}`);
  };

  const copyPlan = () => {
    const md = [
      `# 实施计划${plan.revision > 1 ? ` v${plan.revision}` : ''}`, '',
      `目标：${plan.goal || '（无）'}`, '',
      ...(chosen.length ? ['## 步骤', ...chosen.map((s, i) => `${i + 1}. ${s.text}`), ''] : []),
      ...(plan.files.length ? ['## 涉及文件/资源', plan.files.join('；'), ''] : []),
      ...(plan.risks.length ? ['## 风险与对策', plan.risks.join('；'), ''] : []),
      ...(plan.questions.length ? ['## 待确认', ...qitems.map(qd => `- ${qd.q}`), ''] : []),
    ].join('\n');
    void navigator.clipboard.writeText(md).then(
      () => toast('计划已复制为 Markdown'), () => toast('复制失败', false));
  };

  return (
    <div className={`plan-card${collapsed ? ' collapsed' : ''}`}>
      <div className="plan-head">
        <button className="plan-fold" title={collapsed ? '展开计划卡' : '折叠计划卡'}
                onClick={() => setCollapsed(c => !c)}>
          {collapsed ? <ChevronRight size={14} /> : <ChevronDown size={14} />}
        </button>
        <span className="plan-badge">📋 实施计划{plan.revision > 1 ? ` · v${plan.revision}` : ''}</span>
        {!collapsed && <span className="plan-note">
          agent 已完成规划（只读探索，未动任何文件）——批准后才开始执行</span>}
        <span className="plan-head-ops">
          <button className="btn ghost sm" title="复制计划为 Markdown"
                  onClick={copyPlan}><Copy size={13} /></button>
        </span>
      </div>
      {!collapsed && <>
        {plan.goal && <div className="plan-goal">{plan.goal}</div>}
        {!!steps.length && (
          <div className="plan-steps-box">
            <div className="plan-sec-title">
              步骤（{chosen.length}/{steps.length} 将执行）
              <span className="plan-sec-ops">
                <button className="link" onClick={() => setSteps(ss => ss.map(s => ({ ...s, on: true })))}>全选</button>
                <button className="link" onClick={() => setSteps(ss => ss.map(s => ({ ...s, on: false })))}>全不选</button>
              </span>
            </div>
            <ol className="plan-steps">
              {steps.map((s, i) => (
                <li key={i} className={s.on ? '' : 'off'}>
                  <input type="checkbox" checked={s.on} title={s.on ? '纳入执行' : '剔除'}
                         onChange={e => setSteps(ss => ss.map((x, j) => j === i ? { ...x, on: e.target.checked } : x))} />
                  {editing === i ? (
                    <input className="plan-step-edit" autoFocus value={s.text}
                           onChange={e => setSteps(ss => ss.map((x, j) => j === i ? { ...x, text: e.target.value } : x))}
                           onKeyDown={e => { if (e.key === 'Enter' || e.key === 'Escape') setEditing(null); }}
                           onBlur={() => setEditing(null)} />
                  ) : (
                    <span className="plan-step-text"
                          onDoubleClick={() => setEditing(i)}>{s.text}</span>
                  )}
                  <button className="plan-step-edit-btn" title="编辑此步"
                          onClick={() => setEditing(editing === i ? null : i)}>
                    <Pencil size={11} />
                  </button>
                </li>
              ))}
            </ol>
            <div className="plan-edit-hint">双击步骤或点 ✎ 可改写；去勾=批准时不执行该步</div>
          </div>
        )}
        {!!plan.files.length && (
          <details className="plan-row-box"><summary><b>涉及文件/资源</b>（{plan.files.length}）</summary>
            <div className="plan-row">{plan.files.join('；')}</div></details>
        )}
        {!!plan.risks.length && (
          <details className="plan-row-box"><summary><b>风险与对策</b>（{plan.risks.length}）</summary>
            <div className="plan-row">{plan.risks.join('；')}</div></details>
        )}
        {!!qitems.length && (
          <div className="plan-q-box">
            <div className="plan-sec-title">
              待你确认（已定 {answeredN}/{qitems.length}）
              <span className="plan-sec-ops">
                <button className="link" title="全部采用模型推荐项/按计划执行——随批准注入执行指令"
                        onClick={() => { setSel(qitems.map(qd => qd.default));
                          setCustom(qitems.map(() => false));
                          setAnswers(qitems.map(() => '')); }}>
                  全部用推荐项
                </button>
              </span>
            </div>
            {qitems.map((qd, i) => (
              <div key={i} className="plan-q-row">
                <div className="plan-q-text">{qd.q}</div>
                {qd.options.length > 0 ? (
                  <>
                    <div className="plan-q-opts" role="radiogroup" aria-label={qd.q}>
                      {qd.options.map((opt, oi) => (
                        <button key={oi} type="button" role="radio"
                                aria-checked={sel[i] === oi}
                                title={qd.default === oi ? '模型推荐项' : undefined}
                                className={`plan-q-opt${sel[i] === oi ? ' on' : ''}${qd.default === oi ? ' dflt' : ''}`}
                                onClick={() => {
                                  setCustom(cs => cs.map((c, j) => j === i ? false : c));
                                  setSel(ss => ss.map((x, j) => j === i ? (x === oi ? null : oi) : x));
                                }}>
                          <span className="plan-q-opt-text">{opt}</span>
                          {qd.default === oi && <span className="plan-q-def-tag">默认</span>}
                        </button>
                      ))}
                      <button type="button"
                              className={`plan-q-opt plan-q-custom-btn${custom[i] ? ' on' : ''}`}
                              title="都不合适？自己写"
                              onClick={() => setCustom(cs => cs.map((c, j) => j === i ? !c : c))}>
                        自定义…
                      </button>
                    </div>
                    {custom[i] && (
                      <textarea className="plan-q-input" autoFocus rows={2}
                                value={answers[i] ?? ''}
                                placeholder="你的方案（随批准注入执行指令；留空则按上面选的/默认项执行）"
                                onChange={e => setAnswers(as => as.map((a, j) => j === i ? e.target.value : a))} />
                    )}
                    {!custom[i] && sel[i] == null && (
                      <div className="plan-q-hint">未选择——批准时按模型推荐项/计划执行</div>
                    )}
                  </>
                ) : (
                  <textarea className="plan-q-input" rows={2}
                            value={answers[i] ?? ''}
                            placeholder="开放问题，没有预设选项——写你的想法；留空＝按计划执行"
                            onChange={e => setAnswers(as => as.map((a, j) => j === i ? e.target.value : a))} />
                )}
              </div>
            ))}
          </div>
        )}
        {fallback && (
          <details className="plan-raw"><summary>本轮规划原文（模型未按结构输出）</summary>
            <pre>{plan.raw}</pre></details>
        )}
        <div className="plan-ops">
          <button className="btn primary" disabled={deciding || !chosen.length && !!steps.length}
                  title={!chosen.length && !!steps.length ? '请至少勾选一个步骤（或改用发消息修订）'
                         : live ? 'agent 正在运行：批准会在当前轮结束后开始执行（排队）' : undefined}
                  onClick={() => void doApprove()}>
            ✓ 批准并开始执行{chosen.length && chosen.length !== plan.steps.length ? `（${chosen.length} 步）` : ''}
          </button>
          <button className="btn ghost" disabled={deciding}
                  onClick={() => void doAbort()}>放弃</button>
          <button className="btn ghost" disabled={deciding || revising}
                  title="不批准：写下哪里要改，agent 会带着这一版计划重新规划"
                  onClick={() => setReviseOpen(o => !o)}>打回修改</button>
          <span className="plan-hint">
            {live ? 'agent 正在运行——批准/放弃立即生效于计划，执行排在其后；要改计划点「打回修改」'
                  : '要改计划？点「打回修改」写意见——agent 会带着上一版计划重新规划'}
          </span>
        </div>
        {revising && (
          <div className="plan-revising">已打回，正在按你的意见重新规划…（新计划会替换本卡）</div>
        )}
        {reviseOpen && !revising && (
          <div className="plan-revise">
            <textarea className="plan-revise-input" autoFocus value={revise}
                      placeholder="要改哪里？例如：第 2 步改成用 Redis；补上回滚方案；先别动数据库"
                      onChange={e => setRevise(e.target.value)}
                      onKeyDown={e => {
                        if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) doRevise();
                      }} />
            <div className="plan-revise-ops">
              <button className="btn primary sm" disabled={deciding || revising || !revise.trim()}
                      onClick={doRevise}>发送并重新规划</button>
              <span className="plan-hint">Ctrl/⌘+Enter 发送</span>
            </div>
          </div>
        )}
      </>}
    </div>
  );
}
