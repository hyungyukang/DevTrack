// 웹 앱(web/js)을 브라우저 없이 돌려 본다: 흉내 낸 document · fetch 로 app.js 를 그대로 읽어 화면을 그리고 누른다.
// node web_check.mjs <저장소> <기록 폴더> — test_web.py 가 부른다. 결과는 한 줄에 하나씩 'ok 이름' · 'FAIL 이름: 까닭'.
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const [repo, data] = process.argv.slice(2);
const on = {}; // 이벤트 이름 → 처리 함수들
const listen = (type, fn) => { (on[type] ||= []).push(fn); };
const fire = (type, ev = {}) => (on[type] || []).map((fn) => fn(ev));

class El {
  constructor(tag = 'DIV', id = '') { Object.assign(this, { tagName: tag, id, dataset: {}, value: '', hidden: false, style: {}, children: [], attrs: {}, html: '', writes: 0, options: [], elements: [] }); }
  get innerHTML() { return this.html; }
  set innerHTML(v) { this.html = String(v); this.writes++; }
  get classList() { return { add() {}, remove() {}, toggle() {}, contains: () => false }; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
  contains(x) { return x?.inMain && this.id === 'main'; }
  matches() { return false; }
  addEventListener() {}
  setAttribute(k, v) { this.attrs[k] = v; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  removeAttribute() {}
  appendChild(c) { this.children.push(c); return c; }
  remove() {}
  focus() {}
  scrollIntoView() {}
  getBoundingClientRect() { return { top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 }; }
}
const els = new Map();
const byId = (id) => { if (!els.has(id)) els.set(id, new El('DIV', id)); return els.get(id); };
const texts = new Map(); // 화면에 있다고 칠 입력 칸 (id → El)
globalThis.document = {
  documentElement: Object.assign(new El('HTML'), { lang: 'ko', scrollHeight: 0 }), body: new El('BODY'), activeElement: null, hidden: false, title: '', cookie: '', head: new El('HEAD'),
  querySelector: (s) => (/^#[\w-]+$/.test(s) ? (s === '#new-task-form' ? null : byId(s.slice(1))) : null),
  querySelectorAll: () => [], getElementById: (id) => texts.get(id) || (['modal-root', 'main', 'scroll-fab'].includes(id) ? byId(id) : null),
  createElement: (t) => new El(t.toUpperCase()), createTextNode: () => new El('#text'), addEventListener: listen,
};
const store = () => { const m = new Map(); return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: (k) => m.delete(k) }; };
globalThis.localStorage = store();
globalThis.sessionStorage = store();
globalThis.location = { hash: '', origin: 'https://example.org', pathname: '/devtrack/', href: 'https://example.org/devtrack/', reload() {}, protocol: 'https:', hostname: 'example.org' };
const sanitized = [];
Object.assign(globalThis, {
  window: globalThis, addEventListener: listen, removeEventListener() {}, scrollTo(x, y) { globalThis.scrollY = y; }, scrollY: 0, innerHeight: 800,
  matchMedia: () => ({ matches: false, addEventListener() {} }), requestAnimationFrame: (f) => setTimeout(f, 0), Node: El, HTMLElement: El,
  marked: { parse: (s) => `<p>${s}</p>`, use() {}, setOptions() {} }, DOMPurify: { sanitize: (s, o) => { sanitized.push(o || {}); return s; }, addHook() {} },
});
for (const [k, v] of Object.entries({ navigator: { userAgent: 'test', language: 'ko', clipboard: { writeText: async () => {} } } })) Object.defineProperty(globalThis, k, { value: v, configurable: true });
const realInterval = setInterval;
globalThis.setInterval = () => 0; // 폴링은 시험이 직접

let live = false;
let delay = null; // (주소) → 기다릴 ms
let broken = null; // (주소) → 이번에는 503
const asked = [];
globalThis.fetch = async (url, opt = {}) => {
  const p = String(url).split('?')[0];
  asked.push({ url: String(url), cache: opt.cache, method: opt.method || 'GET' });
  const reply = (status, body) => ({ ok: status < 400, status, statusText: '', json: async () => JSON.parse(body), text: async () => body, headers: { get: () => null } });
  if (p === 'api/health') return live ? reply(200, '{"mode":"live"}') : reply(404, '');
  if (p === 'api/agents') return reply(200, '{"listeners":[],"live":null}');
  if (!p.startsWith('data/')) return reply(404, '');
  const f = path.join(data, decodeURIComponent(p.slice(5)));
  const body = fs.existsSync(f) && fs.statSync(f).isFile() ? fs.readFileSync(f, 'utf8') : null; // 물은 때의 내용
  const ms = delay?.(p) || 0;
  const bad = broken?.(p);
  if (ms) await new Promise((r) => setTimeout(r, ms));
  if (bad) return reply(503, '');
  return body == null ? reply(404, '') : reply(200, body);
};

const errors = [];
console.error = (...a) => errors.push(a.map((x) => x?.stack || String(x)).join(' '));
let failed = 0;
const check = async (name, fn) => {
  try { await fn(); console.log(`ok   ${name}`); } catch (e) { failed++; console.log(`FAIL ${name}: ${String(e?.stack || e).slice(0, 700)}`); }
  document.activeElement = null; texts.clear(); byId('modal-root').html = '';
};
const must = (cond, what) => { if (!cond) throw new Error(what); };
const settle = (ms = 30) => new Promise((r) => setTimeout(r, ms));
const main = byId('main');
const go = async (hash) => { location.hash = hash; fire('hashchange'); await settle(15); return main.html; };
const poll = async () => { document.hidden = false; fire('visibilitychange'); await settle(40); };
const click = async (dataset, tag = 'BUTTON') => {
  const el = Object.assign(new El(tag), { dataset });
  el.closest = (s) => (s === '[data-action]' ? el : null);
  fire('click', { target: el, preventDefault() {} });
  await settle(30);
  return byId('modal-root').html;
};
const indexFile = path.join(data, 'index.json');
const readIndex = () => JSON.parse(fs.readFileSync(indexFile, 'utf8'));
let tick = 0;
/** 작업 하나가 바뀐 것처럼 */
const touch = (tid, edit = () => {}) => {
  const f = path.join(data, 'tasks', tid, 'task.json');
  const t = JSON.parse(fs.readFileSync(f, 'utf8')); const idx = readIndex(); const at = new Date(Date.now() + ++tick * 1000).toISOString();
  edit(t); t.updated_at = at; idx.generated_at = at; idx.tasks.find((x) => x.id === tid).updated_at = at; Object.assign(idx.tasks.find((x) => x.id === tid), { title: t.title });
  fs.writeFileSync(f, JSON.stringify(t)); fs.writeFileSync(indexFile, JSON.stringify(idx));
};

live = process.env.WEB_LIVE === '1';
await import(pathToFileURL(path.join(repo, 'web/js/app.js')));
await settle(80);
const i18n = await import(pathToFileURL(path.join(repo, 'web/js/i18n.js')));
i18n.setLang(process.env.WEB_LANG || 'ko');
const idx = readIndex();

await check('모든 화면이 그려짐', async () => {
  const routes = ['', '#/tasks', '#/tasks?status=cancelled', '#/approvals', '#/code', '#/reviews', '#/papers', '#/analysis', '#/brainstorm', '#/docreview', '#/slides', '#/posters', '#/visuals', '#/artifacts', '#/activity', '#/new', '#/guide'];
  for (const t of idx.tasks) for (const tab of ['', '/approvals', '/artifacts', '/issues', '/log']) routes.push(`#/task/${t.id}${tab}`);
  for (const a of idx.artifacts) routes.push(`#/artifact/${a.task_id}/${a.id}`);
  const raw = fs.readFileSync(indexFile, 'utf8') + idx.tasks.map((t) => fs.readFileSync(path.join(data, 'tasks', t.id, 'task.json'), 'utf8')).join();
  for (const r of routes) {
    const n = errors.length; const h = await go(r);
    must(h.length > 50 && errors.length === n, `${r}: ${errors.slice(n).join('\n') || h}`);
    const seen = h.replace(/<[^>]*>/g, ' '); // 보이는 글만
    const odd = seen.match(/[\s\S]{0,40}(\bundefined\b|\bNaN\b|\[object Object\])[\s\S]{0,40}/); // 기록에 원래 있는 말은 빼고
    must(!odd || raw.includes(odd[1]), `${r}: ${odd?.[0]}`);
  }
});

await check('글을 쓰는 중에 기록이 바뀌어도 보내기 · 취소가 됨', async () => {
  const t = idx.tasks.find((x) => x.status === 'in_progress') || idx.tasks[0];
  await go(`#/task/${t.id}`);
  const box = Object.assign(new El('TEXTAREA', `fb-${t.id}`), { inMain: true, value: '보낼 말' });
  texts.set(box.id, box); document.activeElement = box;
  touch(t.id); await poll(); const n = asked.length;
  if (!live) { const m = await click({ action: 'comment', task: t.id }); must(m.includes(t.agent) && m.includes('보낼 말'), m.slice(0, 300)); }
  const c = await click({ action: 'task-cancel', task: t.id }); must(c.includes(t.id), `취소 창이 안 열림: ${c.slice(0, 200)}`);
  document.activeElement = null; texts.clear(); await click({ action: 'modal-close' });
  await go('#/tasks'); await go(`#/task/${t.id}`); must(asked.slice(n).some((x) => x.url.includes(`tasks/${t.id}/task.json`)), '바뀐 작업을 다시 받지 않음');
});

await check('상관없는 기록이 바뀌면 읽던 화면을 다시 그리지 않음', async () => {
  const ids = idx.tasks.map((t) => t.id); const other = idx.tasks.find((t) => t.type === 'code') || idx.tasks[0];
  for (const r of ['#/brainstorm', '#/papers', '#/docreview', '#/slides']) {
    await go(r); const n = main.writes; touch(other.id); await poll(); must(main.writes === n, `${r}: 다시 그림`);
  }
  await go('#/tasks'); const n = main.writes; touch(ids[0], (t) => { t.title += '!'; }); await poll(); must(main.writes > n && main.html.includes('!'), '바뀐 것은 다시 그려야 함');
});

await check('작업을 한 번 받지 못해도 다음 폴링에 다시 받아 그림', async () => {
  const t = idx.tasks[0]; const mine = (p) => p === `data/tasks/${t.id}/task.json`; await go(`#/task/${t.id}`);
  touch(t.id, (x) => { x.title = '새 제목 하나'; }); let left = 1; broken = (p) => mine(p) && left-- > 0; await poll(); must(!main.html.includes('새 제목 하나'), '503 인데 새것이 보임'); await poll(); must(main.html.includes('새 제목 하나'), '다음 폴링에도 옛 제목');
  const n = main.writes; const m = asked.length; await poll(); must(main.writes === n && !asked.slice(m).some((x) => mine(x.url.split('?')[0])), '받은 뒤에도 되풀이');
  await go('#/tasks'); touch(t.id, (x) => { x.title = '새 제목 둘'; }); await poll(); left = 1; await go(`#/task/${t.id}`); await poll(); must(main.html.includes('새 제목 둘'), '화면을 옮기다 실패한 것'); // 다른 화면에 있을 때 바뀐 작업
  broken = null;
});

await check('작업을 받는 사이에 다시 그리거나 또 바뀌어도 마지막 내용이 남음', async () => {
  const t = idx.tasks[0]; const mine = (p) => p === `data/tasks/${t.id}/task.json`; await go(`#/task/${t.id}`);
  touch(t.id, (x) => { x.title = '늦은 제목'; }); delay = (p) => (mine(p) ? 80 : 0); poll(); await settle(30); await go(`#/task/${t.id}`); await settle(120); must(main.html.includes('늦은 제목'), '받는 사이에 다시 그리면 옛 화면이 남음');
  await go('#/tasks'); touch(t.id, (x) => { x.title = '앞의 것'; }); await poll(); let ms = 160; delay = (p) => { if (!mine(p)) return 0; const x = ms; ms = 5; return x; }; // 앞에 물은 것이 더 늦게 옴
  await go(`#/task/${t.id}`); touch(t.id, (x) => { x.title = '마지막 것'; }); poll(); await settle(260); delay = null; must(ms === 5 && main.html.includes('마지막 것'), '늦게 온 예전 응답이 남음'); await go('#/tasks'); must((await go(`#/task/${t.id}`)).includes('마지막 것'), '늦게 온 예전 응답이 새것을 덮음');
});

await check('써 둔 글은 그 결과물 · 그 작업의 칸에만', async () => {
  const html = Object.getOwnPropertyDescriptor(El.prototype, 'innerHTML'); const t = idx.tasks.find((x) => idx.artifacts.filter((a) => a.task_id === x.id).length > 1); const [a, b] = idx.artifacts.filter((x) => x.task_id === t.id);
  Object.defineProperty(main, 'innerHTML', { configurable: true, get() { return this.html; }, set(v) { html.set.call(this, v); texts.clear(); for (const m of String(v).matchAll(/<textarea id="([^"]+)"/g)) texts.set(m[1], Object.assign(new El('TEXTAREA', m[1]), { inMain: true })); } });
  main.querySelectorAll = (q) => (q.startsWith('textarea[id]') ? [...texts.values()] : []);
  const box = () => [...texts.values()].find((x) => x.id.startsWith('fb-')) || must(false, `메시지 칸이 없음: ${location.hash}`); const at = { [a.id]: `#/artifact/${t.id}/${a.id}`, [b.id]: `#/artifact/${t.id}/${b.id}`, task: `#/task/${t.id}` };
  for (const [k, h] of Object.entries(at)) { await go(h); must(box().value === '', `${k} 에 다른 칸의 글: ${box().value}`); box().value = `${k} 에 쓴 글`; }
  for (const [k, h] of Object.entries(at)) { await go(h); must(box().value === `${k} 에 쓴 글`, `${k}: ${box().value}`); }
  if (!live) { await go(at[a.id]); const m = await click({ action: 'comment', task: t.id, artifact: a.id }); must(m.includes(`${a.id} 에 쓴 글`) && !m.includes(`${b.id} 에 쓴 글`), m.slice(0, 300)); await click({ action: 'modal-close' }); }
  delete main.innerHTML; delete main.querySelectorAll; texts.clear();
});

await check('폴링은 한 번에 하나, 정적 웹은 바뀌었는지만 물음', async () => {
  const n = asked.length; delay = (p) => (p === 'data/index.json' ? 60 : 0);
  fire('visibilitychange'); fire('visibilitychange'); fire('visibilitychange'); await settle(150); delay = null;
  const got = asked.slice(n).filter((x) => x.url.startsWith('data/index.json')); must(got.length === 1, `${got.length}번 물음`);
  must(live ? got[0].cache === 'no-store' : got[0].cache === 'no-cache' && !got[0].url.includes('?'), JSON.stringify(got[0]));
});

await check('리포트의 HTML 은 앱의 버튼이 되지 못함', async () => {
  must(sanitized.length && sanitized.every((o) => o.ALLOW_DATA_ATTR === false && o.FORBID_TAGS?.includes('style') && o.FORBID_TAGS.includes('button')), JSON.stringify(sanitized.slice(0, 3)));
});

await check('창 안에서 누르고 바깥에서 놓으면 닫지 않음', async () => {
  const t = idx.tasks.find((x) => x.status === 'in_progress') || idx.tasks[0]; await go(`#/task/${t.id}`); await click({ action: 'task-cancel', task: t.id });
  const back = Object.assign(new El('DIV'), { dataset: { action: 'modal-close-back' } }); back.closest = (s) => (s === '[data-action]' ? back : null);
  fire('pointerdown', { target: new El('P') }); fire('pointerup'); fire('click', { target: back, preventDefault() {} }); await settle(); must(byId('modal-root').html, '닫혔음');
  fire('pointerdown', { target: back }); fire('pointerup'); fire('click', { target: back, preventDefault() {} }); await settle(); must(!byId('modal-root').html, '안 닫힘');
});

void realInterval;
process.exit(failed ? 1 : 0);
