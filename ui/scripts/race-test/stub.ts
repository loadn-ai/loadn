// node 环境垫片：必须在 store 模块求值前执行（esbuild 按导入序求值）。
// localStorage / alert / EventSource（可驱动 fire 的假连接）。
const g = globalThis as any;

g.localStorage ??= {
  _s: new Map<string, string>(),
  getItem(k: string) { return this._s.get(k) ?? null; },
  setItem(k: string, v: string) { this._s.set(k, v); },
  removeItem(k: string) { this._s.delete(k); },
};
g.__alerts = [];
g.alert ??= (msg: string) => { g.__alerts.push(String(msg)); };
g.window = undefined;                   // store 里 typeof window 判断用
g.location ??= { search: '', href: 'http://localhost/', pathname: '/', hash: '' };
g.history ??= { replaceState() {} };    // bootstrapTokenFromUrl 兜底

let _eid = 0;
g.EventSource = class FakeEventSource {
  url: string;
  handlers = new Map<string, (ev: any) => void>();
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: (() => void) | null = null;
  constructor(url: string) { this.url = url; }
  addEventListener(type: string, h: (ev: any) => void) { this.handlers.set(type, h); }
  close() { this.handlers.clear(); }
  /** harness 驱动入口：走 client.ts 真实 handler（lastEventId 去重链路一并覆盖） */
  _fire(type: string, data: any) {
    const h = this.handlers.get(type);
    if (!h) throw new Error(`FakeES 无 ${type} 处理器（未连接？）`);
    h({ lastEventId: String(++_eid), type, data: JSON.stringify(data) });
  }
};
