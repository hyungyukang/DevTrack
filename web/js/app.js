// DevTrack 웹 앱 — 정적 호스팅(읽기 전용)과 로컬 서버(쓰기 가능) 모두에서 동작
import {
  html, raw, icon, STATUS, TYPES, APPROVAL_STATUS, APPROVAL_KIND, LOG_KIND, SEVERITY, ART_KIND,
  FINDING_SEV, FINDING_STATUS, CROSS_VERDICT, VERDICT, CONFIDENCE, DOC_KIND, CHECK_RATING, pick, badge, ago, fmtAbs, fmtRel, fmtBytes, authorName, shellQuote, copyText, LS, tsNum,
  isUnassigned, aiName, agentLabel, MODELS, setModelCatalog, REVIEW_STATE, effortsFor, effortLabel, normalizeModel, specLabel, specMatches,
  RUN_STATE, RUN_ACTIVE, CARD_STATE, CARD_ERROR, CARD_VERDICT, CARD_ACTIVE,
} from './util.js';
import { artifactUrl, renderArtifactInto, renderMarkdown, enhance } from './viewers.js';
import { L, translated, translatedStrings, getLang, setLang, applyStatic, locale } from './i18n.js';
import { checkAccess, showLock, forgetKey, isLocked } from './lock.js';

/** 번역 문구 안의 {이름} 자리에 값을 이스케이프해 넣은 HTML (번역 문구 자체의 태그는 그대로) */
const LH = (ko, vars = {}) => raw(L(ko).replace(/\{(\w+)\}/g, (m, k) => (k in vars ? String(html`${vars[k]}`) : m)));

const POLL_MS = 10000;
const ACTIVE = ['in_progress', 'awaiting_approval', 'changes_requested', 'blocked', 'queued'];
const DECISION = translated({
  approve: { label: '승인', tone: 'green' },
  changes: { label: '수정 요청', tone: 'orange' },
  reject: { label: '거절', tone: 'red' },
});
// 작업 유형 → 분야 섹션 (사이드바 메뉴)
const SECTION_OF_TYPE = { code: 'code', paper: 'papers', slides: 'slides', poster: 'posters', analysis: 'analysis', visualization: 'analysis', review: 'reviews', docreview: 'docreview', visual: 'visuals', brainstorm: 'brainstorm' };
const SECTION_LABEL = translatedStrings({ code: '코드 개발', papers: '논문 작성', slides: '발표 자료', posters: '포스터', analysis: '데이터 분석', reviews: '코드 리뷰', docreview: '문서 리뷰', visuals: '문서 시각화', brainstorm: '브레인스토밍', tasks: '작업' });
// 작업을 고른 채로 여는 분야 화면 (#/brainstorm/T-0009)
const PER_TASK_SECTIONS = ['brainstorm', 'docreview', 'reviews', 'slides', 'posters', 'visuals'];
// 유형마다 쓰는 스킬 (store.TYPE_SKILLS 와 같게) — 새 작업 지시 폼 안내 · 정적 모드 지시문
const TYPE_SKILL = { paper: 'write-paper', slides: 'make-slides', poster: 'make-poster', visual: 'visualize-doc', docreview: 'review-doc', review: 'review-pr' };
const ANALYSIS_TYPES = ['analysis', 'visualization'];
const FIGURE_KINDS = ['image', 'html'];

const state = {
  mode: 'static',
  access: null, // 웹 비밀번호 (lock.js 의 checkAccess 결과 — auth 가 있으면 비밀번호가 걸린 사이트)
  index: null,
  loadError: null,
  tasks: new Map(),
  stale: new Set(), // 기록이 바뀌어 다음에 쓸 때 다시 받을 작업 — 받을 때까지는 전 것을 둔다 (글을 쓰는 중에 지우면 보내기 · 취소 버튼이 작업을 못 찾았다)
  used: new Set(), // 지금 화면을 그리며 쓴 작업 — 그 가운데 stale 이 남았으면 (받지 못함) 다음 폴링에 다시 그린다
  knownPending: null,
  lastEventTs: 0,
  details: new Map(),
  taskSearch: '',
  listeners: null, // 웹 입력을 기다리는 AI (로컬 서버 모드만, null = 알 수 없음)
  live: null, // 지금 일하는 AI · 켜진 실행기 (data/live.json — 정적 웹도 읽음, null = 알 수 없음)
  liveShown: null, // 대시보드에 마지막으로 그린 live 상태 (liveKey) — 달라지면 다시 그린다
  workSet: new Set(), // 대시보드를 그릴 때 AI 가 일하고 있던 작업 ID (카드 · 줄의 Working 표시)
  guides: {}, // 사용 방법 문서 (파일 이름 → 본문)
  pendingRender: false, // 입력 중이라 미뤄 둔 화면 갱신 — 입력이 끝나면 저절로 반영
  writes: 0, // 보내는 중인 쓰기 요청 수 (그동안은 화면을 다시 그리지 않음)
  pointerDown: false, // 마우스 · 터치를 누르고 있는 중 (그동안 다시 그리면 누르던 버튼의 클릭이 사라짐)
  drafts: new Map(), // 입력 칸에 써 둔 보내기 전의 글 (칸의 id → 글) — 다른 탭 · 화면에 다녀와도 남게
  markup: '', // 마지막으로 그린 화면 (시각 글자는 뺀 것) — 저절로 다시 그릴 때 같으면 그대로 둔다
  pressed: null, // 마우스 · 터치를 누르기 시작한 곳
  ghFolders: new Map(), // 보내기 창의 파일 올리기 폴더 (창 제목 → 폴더) — 창을 닫았다 열어도 이미 올린 파일을 잃지 않게
  openCards: new Set(), // 결과 보고를 펼친 카드 ('작업/카드@끝난 때')
  noteText: new Map(), // 인계 메모 본문 ('작업 ID@판' → 글)
  noteEdit: null, // 고치는 중인 인계 메모 { tid, text } — 다시 그려도 쓰던 글이 남게
  freshPick: new Set(), // 메시지 칸에서 '새 대화로' 를 고른 작업 (실시간 — 다시 그려도 남게)
  dashMore: new Set(), // 대시보드에서 펼친 목록 ('ded' 켜진 전용 대화 · 'attn' 확인이 필요한 항목 · 'work' 진행 중인 작업 · 'feed' 최근 활동)
};

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));

// ====================================================================== 데이터
async function getJSON(path, { revalidate = false } = {}) {
  // 응답이 오지 않는 요청 하나가 폴링을 영영 막지 않게 시간을 정한다
  const signal = AbortSignal.timeout?.(120000);
  // revalidate: 웹 서버에 바뀌었는지만 묻는다 (안 바뀌었으면 304 — 큰 index.json 을 10초마다 새로 받지 않게)
  const r = revalidate ? await fetch(path, { cache: 'no-cache', signal })
    : await fetch(`${path}${path.includes('?') ? '&' : '?'}_=${Date.now()}`, { cache: 'no-store', signal });
  if (!r.ok) throw Object.assign(new Error(`${r.status} ${r.statusText || ''} — ${path}`), { status: r.status });
  return r.json();
}

async function detectMode() {
  try {
    const r = await fetch('api/health', { cache: 'no-store' });
    if (r.ok) {
      const j = await r.json();
      if (j && j.mode === 'live') return 'live';
    }
  } catch { /* 정적 호스팅 */ }
  return 'static';
}

const loads = new Map(); // 작업 id → 지금 받는 중인 약속 (겹쳐 그려도 같은 응답을 함께 기다리고, 늦게 온 예전 응답은 버린다)

/** 작업 상세. 받지 못하면 전 것을 주고 stale 로 남겨 둔다 — 보는 화면이 쓴 작업(state.used)이면 다음 폴링이 다시 받아 그린다 */
function loadTask(id) {
  state.used.add(id);
  if (state.tasks.has(id) && !state.stale.has(id)) return loads.get(id) || Promise.resolve(state.tasks.get(id));
  state.stale.delete(id); // 받는 사이에 또 바뀌면 poll 이 다시 표시한다
  const p = fetchTask(id, () => loads.get(id) === p).finally(() => { if (loads.get(id) === p) loads.delete(id); });
  loads.set(id, p);
  return p;
}

async function fetchTask(id, isLast) {
  let t; let err;
  try { t = await getJSON(`data/tasks/${encodeURIComponent(id)}/task.json`); } catch (e) { err = e; }
  if (!isLast()) return loads.get(id) || state.tasks.get(id) || t; // 그사이 더 새로 받기 시작한 것이 있다
  if (!err) { state.tasks.set(id, t); return t; }
  if (err.status === 404) state.tasks.delete(id);
  else state.stale.add(id);
  if (state.tasks.has(id)) return state.tasks.get(id);
  throw err;
}

async function api(path, body) {
  state.writes++;
  try {
    const r = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    let j = {};
    try { j = await r.json(); } catch { /* 빈 응답 */ }
    if (!r.ok) throw new Error((getLang() === 'en' && j.error_en) || j.error || `${r.status} ${r.statusText}`);
    return j;
  } finally {
    state.writes--;
  }
}

// ====================================================================== 라우팅 / 렌더링
function parseRoute() {
  const h = location.hash.replace(/^#\/?/, '');
  const [p, qs = ''] = h.split('?');
  const parts = p.split('/').filter(Boolean).map(decodeURIComponent);
  return { name: parts[0] || 'dashboard', rest: parts.slice(1), q: Object.fromEntries(new URLSearchParams(qs)) };
}

const VIEWS = {
  dashboard: viewDashboard,
  tasks: viewTasks,
  task: viewTask,
  approvals: viewApprovals,
  code: viewCode,
  reviews: viewReviews,
  papers: viewPapers,
  analysis: viewAnalysis,
  brainstorm: viewBrainstorm,
  docreview: viewDocReview,
  slides: (r) => viewDecks(r, false),
  posters: (r) => viewDecks(r, true),
  visuals: viewVisuals,
  artifacts: viewArtifacts,
  artifact: viewArtifact,
  activity: viewActivity,
  new: viewNewTask,
  guide: viewGuide,
};

let renderSeq = 0;
/** auto: 새 데이터로 저절로 다시 그리는 경우 — 그사이 입력을 시작했으면 바꾸지 않고 미룬다 */
async function render({ keepScroll = false, auto = false } = {}) {
  const seq = ++renderSeq;
  const route = parseRoute();
  const key = [route.name, ...route.rest].join('/');
  const sameView = state.routeKey === key;
  state.routeKey = key;
  const main = $('#main');
  saveDetails(main);
  const y = window.scrollY;
  updateChrome(route);
  state.used = new Set();
  let view;
  try {
    if (!state.index && route.name !== 'guide') view = state.loadError ? viewLoadError(state.loadError) : html`<div class="empty">${L('불러오는 중…')}</div>`;
    else view = VIEWS[route.name] ? await VIEWS[route.name](route) : viewNotFound();
  } catch (e) {
    console.error(e);
    view = viewError(e);
  }
  if (seq !== renderSeq) return;
  if (auto && isBusy()) { deferRender(); return; }
  const text = String(view);
  // '3분 전' 같은 글자만 다르면 같은 화면이다 (그 글자는 30초마다 따로 고친다)
  const markup = text.replace(/(<time\b[^>]*>)[^<]*/g, '$1');
  const same = auto && sameView && markup === state.markup && !main.querySelector('.av-error');
  state.pendingRender = false;
  $('#update-pill').classList.remove('show');
  // 다른 작업의 기록 때문에 다시 그리는 것이면 읽던 PDF · 리포트를 처음부터 다시 부르지 않는다
  if (same) return;
  state.markup = markup;
  saveDrafts(main);
  main.innerHTML = text;
  restoreDetails(main);
  restoreDrafts(main);
  const mounted = hydrate(main);
  window.scrollTo(0, keepScroll ? y : 0);
  syncScrollFab();
  if (keepScroll && y) {
    const at = window.scrollY;
    Promise.allSettled(mounted).then(() => { // 리포트 · diff 가 늦게 채워져 화면이 짧았으면, 그사이 움직이지 않았을 때만 읽던 곳으로
      if (seq === renderSeq && window.scrollY === at && at !== y) window.scrollTo(0, y);
    });
  }
}

/** 입력 칸에 써 둔 글(보내기 전 메시지 · 코멘트)을 적어 두었다가, 다시 그리거나 다른 탭에 다녀와도 그대로 둔다. 비운 칸은 잊는다 */
function saveDrafts(root) {
  $$('textarea[id], input[id]', root).forEach((el) => {
    if (el.id === 'task-search' || el.dataset.noteEdit != null || ['checkbox', 'radio', 'hidden'].includes(el.type)) return;
    if (el.value) state.drafts.set(el.id, el.value); else state.drafts.delete(el.id);
  });
}
function restoreDrafts(root) {
  state.drafts.forEach((v, id) => {
    const el = document.getElementById(id);
    if (el && root.contains(el) && !el.value) el.value = v;
  });
}

// 새 작업 지시에 쓰던 글 — 새로 고침 · 다른 화면 · 휴대폰이 탭을 내린 뒤에도 남게 이 탭의 저장소(sessionStorage)에 둔다
const NEW_DRAFT = 'devtrack.newDraft';
function saveNewDraft(form) {
  const fields = Array.from(form.elements).filter((el) => el.name && !['file', 'submit', 'button', 'hidden'].includes(el.type));
  const wrote = fields.some((el) => el.matches('textarea, input[type="text"]') && el.value.trim() && !ALL_TEMPLATES.includes(el.value) && el.value !== el.defaultValue);
  try {
    if (!wrote) return sessionStorage.removeItem(NEW_DRAFT);
    sessionStorage.setItem(NEW_DRAFT, JSON.stringify(fields.map((el) => [el.name, ['checkbox', 'radio'].includes(el.type) ? el.checked : el.value, el.type === 'radio' ? el.value : null])));
  } catch { /* 저장소 사용 불가 */ }
}
function clearNewDraft() { try { sessionStorage.removeItem(NEW_DRAFT); } catch { /* 저장소 사용 불가 */ } }
function restoreNewDraft(form) {
  let saved = null;
  try { saved = JSON.parse(sessionStorage.getItem(NEW_DRAFT) || 'null'); } catch { /* 깨진 값 */ }
  if (!Array.isArray(saved)) return;
  // 고른 값에 따라 다른 칸의 목록이 달라지므로(담당 AI → 모델) 두 번: 넣고, 화면을 맞춘 뒤, 다시 넣는다
  for (let i = 0; i < 2; i++) {
    for (const [name, value, own] of saved) {
      const el = Array.from(form.elements).find((x) => x.name === name && (own == null || x.value === own));
      if (!el) continue;
      if (typeof value === 'boolean') el.checked = value;
      else if (el.tagName !== 'SELECT' || Array.from(el.options).some((o) => o.value === value)) el.value = value;
    }
    form.querySelectorAll('select').forEach((el) => { if (!el.matches('[data-rel-add]')) el.dispatchEvent(new Event('change', { bubbles: true })); });
    syncRelated(form);
  }
  form.dataset.dirty = '1';
  const note = $('[data-draft-note]', form);
  if (note) note.hidden = false;
}

/** 입력 중이라 지금은 다시 그리지 않음 — '새 업데이트 보기' 를 띄우고, 입력이 끝나면 저절로 반영 */
function deferRender() {
  state.pendingRender = true;
  $('#update-pill').classList.add('show');
  updateChrome();
}

/** 입력이 끝났으면 미뤄 둔 갱신을 반영 */
function applyPending() {
  if (state.pendingRender && !isBusy()) render({ keepScroll: true, auto: true });
}

/** 그린 화면을 살아 움직이게 → 아직 채우는 중인 것들(결과물 · 메모)의 Promise 목록 */
function hydrate(root) {
  const mounted = [];
  enhance(root);
  $$('[data-av]', root).forEach((el) => {
    const d = el.closest('details');
    if (d && !d.open) {
      d.addEventListener('toggle', () => d.open && mountArtifact(el));
      return;
    }
    mounted.push(mountArtifact(el));
  });
  const search = $('#task-search', root);
  if (search) {
    search.value = state.taskSearch;
    search.addEventListener('input', () => { state.taskSearch = search.value; filterTasks(); });
    filterTasks();
  }
  const form = $('#new-task-form', root);
  if (form) {
    form.addEventListener('submit', submitNewTask);
    restoreNewDraft(form);
    // 고르기만 한 항목(유형 · 담당 AI …)도 다시 그리면 사라지므로, 손대기 시작하면 저절로 다시 그리지 않는다
    const touch = () => { form.dataset.dirty = '1'; saveNewDraft(form); };
    form.addEventListener('input', touch);
    form.addEventListener('change', touch);
  }
  mounted.push(...$$('[data-note]', root).map(loadNote), ...$$('[data-card-result]', root).map(loadCardResult));
  const noteTa = $('textarea[data-note-edit]', root);
  if (noteTa) noteTa.addEventListener('input', () => { if (state.noteEdit) state.noteEdit.text = noteTa.value; });
  const guide = $('.guide-body', root);
  if (guide) setupGuide(guide, $('.guide-toc', root));
  return mounted;
}

function mountArtifact(el) {
  if (el.dataset.mounted) return;
  el.dataset.mounted = '1';
  const [tid, fid] = el.dataset.av.split('/');
  const task = state.tasks.get(tid);
  const art = task?.artifacts?.find((a) => a.id === fid);
  if (!art) { el.innerHTML = `<div class="av-error">${L('결과물을 찾을 수 없습니다')}</div>`; return; }
  const ok = buildInfo(task)?.ok;
  // PowerPoint 는 같은 이름의 미리보기 PDF(devtrack pptx --pdf)가 있으면 함께 보여 준다
  const stem = (n) => (n || '').replace(/\.[^.]+$/, '');
  const previewPdf = art.kind === 'pptx'
    ? [...(task.artifacts || [])].reverse().find((a) => a.kind === 'pdf' && a.path && stem(a.filename) === stem(art.filename)) : null;
  return renderArtifactInto(el, tid, art, {
    previewPdf,
    resolveImage: (p) => resolveFigure(tid, p),
    resolveFile: (p, o) => resolveFile(tid, p, o),
    pdfHref: ok ? `#/artifact/${tid}/${ok.pdf}` : null,
  });
}

/** 결과물을 저장할 때의 파일 이름 정리 (store.py 의 _safe_name 과 같게) — index.json 에 원래 이름(filename)이 없던 기록용 */
function safeName(name) {
  const base = baseName(name) || 'file';
  const i = base.lastIndexOf('.');
  const [stem, ext] = i > 0 ? [base.slice(0, i), base.slice(i)] : [base, ''];
  return (stem.replace(/[^A-Za-z0-9._-]+/g, '_').replace(/^[._]+|[._]+$/g, '') || 'file').slice(0, 100)
    + ext.replace(/[^A-Za-z0-9.]+/g, '').slice(0, 12);
}

/** 마크다운 리포트의 ![](figs/fig8.png) · [스크립트](analyze.py) → 같은 파일 이름으로 올라온 결과물.
 *  올릴 때의 원래 이름(filename)으로 찾고, 없으면 저장된 이름(F-<n>_ 뒤)과 비교한다. 그림(image)은 이름이 같은 그림이 없으면
 *  확장자만 다른 그림도 받는다. 같은 작업 > 연결된 작업 > 그 외, 같으면 나중에 올린 것 */
function resolveFile(tid, ref, { image = false } = {}) {
  let p = String(ref).split(/[?#]/)[0];
  try { p = decodeURIComponent(p); } catch { /* 그대로 */ }
  const want = baseName(p).toLowerCase();
  if (!want) return null;
  const stemOf = (n) => n.replace(/\.[^.]*$/, '');
  const stored = (a) => baseName(a.path).replace(/^F-\d+_/, '').toLowerCase();
  // 한글 등이 섞인 이름은 저장할 때 글자가 빠져(그림2.png → 2.png) 다른 그림과 맞을 수 있으므로 저장된 이름으로 비교하지 않는다
  const wantSafe = safeName(want).toLowerCase();
  const safeOk = /^[\x20-\x7e]+$/.test(want);
  const arts = (state.index?.artifacts || []).filter((a) => a.path && (!image || a.kind === 'image'));
  const pick = (same) => arts.filter((a) => (a.filename ? same(a.filename.toLowerCase(), want) : safeOk && same(stored(a), wantSafe)));
  let cands = pick((x, y) => x === y);
  if (!cands.length && image) cands = pick((x, y) => stemOf(x) === stemOf(y));
  if (!cands.length) return null;
  const related = new Set(linksOf(tid).map((x) => x.id));
  const rank = (a) => (a.task_id === tid ? 0 : related.has(a.task_id) ? 1 : 2);
  const a = cands.sort((x, y) => rank(x) - rank(y) || String(y.created_at || '').localeCompare(String(x.created_at || '')))[0];
  return { url: artifactUrl(a.task_id, a), title: `${a.title} (${a.task_id} · ${a.id})`, href: `#/artifact/${a.task_id}/${a.id}` };
}

/** \includegraphics{figs/fig4_1.pdf} → 같은 이름(확장자 무관)으로 올라온 그림 결과물. 같은 작업 > 연결된 작업 > 그 외 순 */
function resolveFigure(tid, ref) {
  const stemOf = (p) => baseName(p).replace(/^F-\d+_/, '').replace(/\.[A-Za-z0-9]+$/, '').toLowerCase();
  const want = stemOf(ref);
  if (!want) return null;
  const cands = (state.index?.artifacts || []).filter((a) => a.path && ['image', 'pdf'].includes(a.kind) && stemOf(a.path) === want);
  if (!cands.length) return null;
  const related = new Set(linksOf(tid).map((x) => x.id));
  const rank = (a) => (a.task_id === tid ? 0 : related.has(a.task_id) ? 1 : 2) * 2 + (a.kind === 'image' ? 0 : 1);
  const a = cands.sort((x, y) => rank(x) - rank(y))[0];
  return { url: artifactUrl(a.task_id, a), kind: a.kind, title: `${a.title} (${a.task_id})`, href: `#/artifact/${a.task_id}/${a.id}` };
}

function saveDetails(root) { $$('details[data-key]', root).forEach((d) => state.details.set(d.dataset.key, d.open)); }
function restoreDetails(root) {
  $$('details[data-key]', root).forEach((d) => { if (state.details.has(d.dataset.key)) d.open = state.details.get(d.dataset.key); });
}

/** 지금 다시 그리면 사용자가 하던 일이 끊기는가 — 입력 칸에 커서가 있음(한글 조합 중일 수 있음) · 누르는 중 ·
 *  보내는 중 · 승인 선택지를 고름 · 새 작업 지시를 쓰기 시작함. 써 두기만 한 글은 다시 그려도 남으므로(saveDrafts) 막지 않는다 */
function isBusy() {
  if (state.pointerDown || state.writes > 0) return true;
  const main = $('#main');
  const a = document.activeElement;
  if (a && main.contains(a) && /^(TEXTAREA|INPUT|SELECT)$/.test(a.tagName)) return true;
  if ($('.choice-box[data-dirty]', main)) return true;
  return newTaskTouched();
}

/** 새 작업 지시를 쓰기 시작했는가 (고르기만 한 항목 포함 — 폼 항목은 다시 그리면 사라진다) */
function newTaskTouched() {
  const form = $('#new-task-form', $('#main'));
  return !!form && (!!form.dataset.dirty || $$('textarea, input[type="text"]', form).some((t) => t.value.trim()));
}

function isRelevant(changed, prev, idx) {
  if (!prev) return true;
  const r = parseRoute();
  if (r.name === 'guide') return false;
  if (r.name === 'new') return !newTaskTouched(); // 쓰던 지시를 '새 업데이트 보기' 로 날리지 않게 — 이 화면은 기록과 거의 무관
  if (r.name === 'task' || r.name === 'artifact') return changed.has(r.rest[0]);
  if (r.name === 'reviews') { // 리포트 뷰어(PDF)를 괜히 다시 불러오지 않게 — 이 화면의 작업이 바뀔 때만
    const ids = (x) => codeReviewTasks(x).map((t) => t.id);
    const cur = ids(idx);
    return ids(prev).join() !== cur.join() || cur.some((id) => changed.has(id));
  }
  return true;
}

// ====================================================================== 웹 지시를 기다리는 AI
// devtrack inbox --wait (대기 모드) · devtrack watch 가 실행 중일 때만 "기다리는 중"으로 본다.
// 로컬 서버 모드에서만 알 수 있다 (정적 모드 · 이 기능이 없는 서버면 null 이고 아무것도 표시하지 않는다).
const LISTENER_VIEWS = ['task', 'dashboard', 'new'];

async function refreshListeners() {
  let next = null;
  let live = null;
  if (state.mode === 'live') {
    try {
      const r = await fetch('api/agents', { cache: 'no-store' });
      if (r.ok) {
        const j = await r.json();
        next = j.listeners || [];
        live = j.live || null;
      }
    } catch { /* 서버 연결 끊김 */ }
  } else {
    try { live = await getJSON('data/live.json'); } catch { /* 아직 없음 (예전 버전의 실행기) */ }
  }
  state.live = live;
  const key = (ls) => (ls ? JSON.stringify(ls.map((l) => [l.kind, l.agent, l.task, l.state, l.running, l.model, l.effort, l.seen_tasks])) : 'null');
  const changed = key(next) !== key(state.listeners);
  state.listeners = next;
  return changed;
}

// ---------------------------------------------------------------------- 지금 정말 일하는 AI (devtrack/live.py)
// '진행 중' 은 끝나지 않은 작업이라는 뜻일 뿐이라, AI 가 지금 움직이는 작업은 live.json 으로 따로 안다.
const LIVE_STALE = 3 * 60 * 1000; // 이보다 오래된 live.json 은 믿지 않는다 (실행기가 꺼짐 — store.LIVE_EVERY 보다 넉넉히)
const liveFresh = () => !!state.live && Date.now() - tsNum(state.live.generated_at) < LIVE_STALE;
/** 화면에 보이는 내용이 바뀌었는지 가리는 값 (갱신 시각은 빼고, 오래됐는지는 넣고) */
const liveKey = () => (state.live ? JSON.stringify([liveFresh(), state.live.working, state.live.runners]) : 'null');

/** 지금 AI 가 일하는 작업: 작업 ID → { t, agent, via: 'watch' | 'chat' | 'card', since, cards } */
function workingNow() {
  const byId = new Map((state.index?.tasks || []).map((t) => [t.id, t]));
  const out = new Map();
  for (const w of (liveFresh() && state.live.working) || []) {
    const t = byId.get(w.task);
    // 직접 대화는 마지막으로 기록한 작업으로 짐작하므로, 이미 끝난 작업이면 다른 이야기를 하는 것
    if (!t || (w.via === 'chat' && ['done', 'cancelled'].includes(t.status))) continue;
    out.set(t.id, { ...w, t, agent: w.agent || aiName(t), cards: 0 });
  }
  for (const t of byId.values()) {
    if (!t.cards_running) continue;
    if (out.has(t.id)) out.get(t.id).cards = t.cards_running;
    else out.set(t.id, { t, agent: aiName(t), via: 'card', since: null, cards: t.cards_running });
  }
  return out;
}

const workingBadge = () => html`<span class="live-badge" title="${L('AI 가 지금 이 작업을 하고 있습니다')}"><span class="live-dot on"></span>Working</span>`;
/** 대시보드의 작업 카드 · 줄에 붙이는 Working 표시 */
const workMark = (t) => (state.workSet.has(t.id) && parseRoute().name === 'dashboard' ? workingBadge() : '');

function workingItem(w) {
  const { t } = w;
  const how = w.via === 'watch' ? L('실행기') : w.via === 'chat' ? L('직접 대화') : L('카드를 맡은 AI');
  const spec = specLabel(t.model, t.effort);
  return html`<a class="live-item" href="#/task/${t.id}">
    ${workingBadge()}
    <div class="body">
      <div class="title"><span class="tl-id">${t.id}</span>${t.title}</div>
      <div class="step">${t.current_step || t.last_log?.message || L('시작하는 중')}</div>
      <div class="meta"><span>${w.agent}${spec ? ` · ${spec}` : ''}</span><span>${how}</span>
        ${w.cards ? html`<span>${L('카드 {n}개 실행 중', { n: w.cards })}</span>` : ''}
        ${w.since ? html`<span>${L('일 시작')} ${ago(w.since)}</span>` : ''}<span>${L('마지막 기록')} ${ago(t.updated_at)}</span></div>
    </div>
    <div class="live-prog">${progressBar(t)}<span class="pct">${t.progress || 0}%</span></div>
  </a>`;
}

/** 켜진 전용 대화 한 줄: 일하는 중 · 토큰 한도로 쉬는 중 · 사용자 승인 대기 · 입력 대기 */
function dedicatedRow({ r, t }, working) {
  const [tone, text] = working.has(t.id) ? ['on', L('일하는 중')]
    : r.paused_until ? ['wait', L('토큰 한도 — {t} 이후 이어 감', { t: fmtAbs(r.paused_until) })]
      : t.pending_approvals ? ['wait', L('승인 대기')]
        : ['idle', L('입력 기다리는 중')];
  return html`<a class="ded-row" href="#/task/${t.id}" title="${t.title}">
    <span class="live-dot ${tone}"></span><span class="tl-id">${t.id}</span><span class="name">${t.title}</span>
    <span class="st ${tone}">${text}</span></a>`;
}

/** 대시보드 맨 위: 지금 일하는 중 (Working) · 켜진 전용 대화 */
function livePanel() {
  const working = workingNow();
  const items = [...working.values()];
  const fresh = liveFresh();
  state.liveShown = liveKey();
  state.workSet = new Set(working.keys());
  const tasks = state.index.tasks;
  const runners = fresh ? state.live.runners || [] : [];
  const byId = new Map(tasks.map((t) => [t.id, t]));
  const seen = new Set();
  const on = runners.filter((r) => r.task && byId.has(r.task) && !seen.has(r.task) && seen.add(r.task))
    .map((r) => ({ r, t: byId.get(r.task) }));
  // 대화가 직접 맡은 전용 작업은 기다리는 기록이 없어도, 그 대화가 일하고 있으면 켜진 것
  for (const w of items) if (w.via === 'chat' && dedicatedInfo(w.t) && !seen.has(w.t.id)) { seen.add(w.t.id); on.push({ r: {}, t: w.t }); }
  const rank = ({ r, t }) => (working.has(t.id) ? 0 : r.paused_until ? 1 : t.pending_approvals ? 2 : 3);
  on.sort((a, b) => rank(a) - rank(b) || tsNum(b.t.updated_at) - tsNum(a.t.updated_at));
  const off = tasks.filter((t) => dedicatedInfo(t) && t.status !== 'cancelled' && !seen.has(t.id));
  const shared = runners.filter((r) => !r.task);
  const paused = runners.filter((r) => r.paused_until && !r.task && byId.has(r.running));
  const runOnly = tasks.filter((t) => t.runs_active && !working.has(t.id));
  const list = foldList('ded', on, { show: DASH_DED });
  const links = (ts) => ts.map((t, i) => html`${i ? ', ' : ''}<a href="#/task/${t.id}" title="${t.title}">${t.id}</a>`);
  const stale = html`<p>${state.live ? html`${L('AI 상태를 확인할 수 없습니다 — 마지막 확인')} ${ago(state.live.generated_at)}`
    : L('AI 상태를 아직 확인할 수 없습니다')}</p><p class="muted">${L('실행기(devtrack watch)나 대기 모드가 켜져 있어야 알 수 있습니다. 켜 둔 실행기가 예전 버전이면 다시 켜세요.')}</p>`;
  return html`<section class="card live-card ${items.length ? 'has-work' : ''}">
      <div class="card-head"><h2>${icon('activity')} ${L('지금 일하는 중')} <span class="muted">${getLang() === 'en' ? '' : 'Working '}${items.length || ''}</span></h2></div>
      ${items.length ? html`<div class="live-list">${items.map(workingItem)}</div>`
        : html`<div class="live-none">${fresh ? html`<p>${L('지금 일하고 있는 AI 가 없습니다')}</p>` : stale}</div>`}
      ${items.length && !fresh ? html`<div class="live-foot">${icon('alert')} ${L('실행기 상태를 확인할 수 없어, 카드를 맡은 AI 만 표시합니다')}</div>` : ''}
      ${paused.length ? html`<div class="live-foot">${icon('clock')} ${L('토큰 한도로 쉬는 중')}: ${paused.map((r) => html`<a href="#/task/${r.running}">${r.running}</a> (${L('{t} 이후 이어 감', { t: fmtAbs(r.paused_until) })}) `)}</div>` : ''}
      ${runOnly.length ? html`<div class="live-foot">${icon('cpu')} ${L('AI 는 쉬고 명령만 실행 중')}: ${links(runOnly)}</div>` : ''}
    </section>
    ${on.length || off.length || shared.length ? html`<section class="card ded-card">
      <div class="card-head"><h2>${icon('lock')} ${L('켜진 전용 대화')} <span class="muted">${fresh ? on.length : '?'}</span></h2>
        ${shared.length ? html`<span class="muted ded-shared">${L('공용 실행기')}: ${shared.map((r) => `${r.agent || L('모든 AI')} ${r.running ? `(${r.running})` : L('대기 중')}`).join(' · ')}</span>` : ''}</div>
      ${on.length ? html`<div class="ded-list">${list.shown.map((x) => dedicatedRow(x, working))}</div>${list.toggle}`
        : html`<div class="live-none"><p>${fresh ? L('켜진 전용 대화가 없습니다') : L('전용 대화가 켜져 있는지 확인할 수 없습니다')}</p></div>`}
      ${fresh && off.length ? html`<div class="live-foot">${icon('lock')} ${L('전용으로 정했지만 켜진 것이 확인되지 않음')}: ${links(off)}</div>` : ''}
    </section>` : ''}`;
}

const sameAgent = (a, b) => String(a ?? '').trim().toLowerCase() === String(b ?? '').trim().toLowerCase();

/** 이 작업의 담당 AI 로 지금 기다리는 AI (모델은 따지지 않음). 전용 대화로 정한 작업은 그 작업만 기다리는 대화 · 실행기만 */
const agentListeners = (t) => state.listeners.filter((l) => (dedicatedInfo(t) ? l.task === t.id : (!l.task || l.task === t.id))
  && (isUnassigned(t.agent) || !l.agent || sameAgent(l.agent, t.agent)));

/** 이 작업을 가져갈 수 있는, 지금 기다리는 AI 목록 (null = 알 수 없음). 작업에 모델 · 강도가 지정되어 있으면
 *  다른 모델로 기다리는 대화는 빠진다 (모델을 모르는 대화 · 작업마다 지정 모델로 띄우는 실행기는 포함) */
/** 기다리는 AI 가 이미 본 새 작업 키 (store.inbox_key 와 같은 모양 — 재개한 작업은 새 입력) */
function seenKey(t) {
  const at = t.status === 'queued' ? (t.resumed_at || t.resumed?.at) : null;
  return at ? `${t.id}:resumed:${at}` : t.id;
}
function listenersFor(t) {
  if (!state.listeners) return null;
  return agentListeners(t).filter((l) => specMatches(t, l) !== false);
}
/** 담당 AI 는 맞지만 모델 · 강도가 달라 이 작업을 받지 않는, 기다리는 대화 */
const listenersOtherModel = (t) => (state.listeners ? agentListeners(t).filter((l) => specMatches(t, l) === false) : []);

function listenerText(l) {
  const how = l.kind === 'watch' ? L('실행기') : L('대기 모드');
  const model = l.model === '*' ? L('지정 모델로 실행') : specLabel(l.model, l.effort);
  return `${l.agent || L('모든 AI')} (${how}${model ? ` · ${model}` : ''}${l.state === 'running' && l.running ? L(', {id} 처리 중', { id: l.running }) : ''})`;
}
const listenersText = (ls) => ls.map(listenerText).join(', ');

const copyBtn = (text) => html`<button class="btn btn-sm" data-action="copy" data-copy="${text}">${icon('copy')} ${L('복사')}</button>`;

/** 이 작업의 AI 를 깨우는 방법 */
function wakeHow(t) {
  const a = String(t.agent ?? '').trim();
  const any = isUnassigned(a);
  const claude = html`<li>${any ? L('Claude: 채팅에서') : L('Claude 채팅에서')} <b>"${L('웹 지시 기다려줘')}"</b> ${copyBtn(L('웹 지시 기다려줘'))}
    — ${LH('대기 모드를 켜면 앞으로 웹 지시를 바로 받습니다. 한 번만 하려면 <b>"devtrack inbox 확인하고 진행해줘"</b>')}</li>`;
  const watch = (name, cmd) => html`<li>${name ? `${name}: ` : ''}${L('터미널에서 실행기를 켜 두세요')} — <code>${cmd}</code> ${copyBtn(cmd)}
    (<a href="#/guide/s11">${L('사용 방법 11단계')}</a>)</li>`;
  // 모델이 지정된 작업은 실행기가 그 모델로 띄우므로 Claude 에도 실행기를 먼저 안내한다
  const pinned = !!(t.model || t.effort);
  if (any) return html`<ul class="how">${claude}${watch('Claude', 'devtrack watch --claude')}${watch('Codex', 'devtrack watch --codex')}${watch('Muse', 'devtrack watch --muse')}</ul>`;
  if (sameAgent(a, 'Claude')) return html`<ul class="how">${pinned ? html`${watch('', 'devtrack watch --claude')}${claude}` : html`${claude}${watch('', 'devtrack watch --claude')}`}</ul>`;
  if (sameAgent(a, 'Codex')) return html`<ul class="how">${watch('', 'devtrack watch --codex')}</ul>`;
  if (sameAgent(a, 'Muse')) return html`<ul class="how">${watch('', 'devtrack watch --muse')}</ul>`;
  return html`<ul class="how">${watch('', `devtrack watch --agent ${a} -- ${L('<AI 실행 명령>')}`)}</ul>`;
}

/** 대기(queued) 작업 화면: 이 작업을 가져갈 AI 가 지금 기다리고 있는지 */
function waitingBox(t) {
  if (dedicatedInfo(t)) return dedicatedWaitBox(t);
  const ls = listenersFor(t);
  if (!ls) return '';
  const who = aiName(t);
  if (ls.length) {
    const mine = ls.find((l) => l.state === 'running' && l.running === t.id);
    if (mine) {
      return html`<div class="alert alert-ok">${icon('check-circle')}<div class="alert-body">
        <b>${L('{agent} 실행기가 지금 이 작업을 처리하고 있습니다', { agent: mine.agent })}</b><p>${L('곧 진행 기록이 나타납니다.')}</p></div></div>`;
    }
    // 이미 본 지시로는 다시 깨어나지 않는다 (예: 실행기가 실행했지만 시작하지 못한 작업, 확인만 하고 두고 간 작업)
    const fresh = ls.filter((l) => !(l.seen_tasks || []).includes(seenKey(t)));
    if (fresh.length) {
      const busy = fresh.every((l) => l.state === 'running');
      return html`<div class="alert alert-ok">${icon('check-circle')}<div class="alert-body">
        <b>${L('{who}가 웹 지시를 기다리고 있습니다', { who })}</b>
        <p>${listenersText(fresh)} — ${busy ? L('지금 다른 작업을 처리하고 있어, 끝나면 이 작업을 시작합니다.') : L('몇 초 안에 이 작업을 시작합니다.')}</p></div></div>`;
    }
    const ask = L('{id} 진행해줘', { id: t.id });
    return html`<div class="alert alert-amber">${icon('alert')}<div class="alert-body">
      <b>${L('{who}가 기다리고 있지만, 이 작업은 이미 확인하고 시작하지 않았습니다', { who })}</b>
      <p>${listenersText(ls)} — ${L('같은 지시로는 다시 깨어나지 않습니다.')}</p>
      <ul class="how">
        ${ls.some((l) => l.kind === 'wait') ? html`<li>${L('채팅에서 직접 요청하세요')} — <b>"${ask}"</b> ${copyBtn(ask)}</li>` : ''}
        ${ls.some((l) => l.kind === 'watch') ? html`<li>${L('실행기가 실행했지만 시작되지 않았다면 진행 기록의 경고를 확인한 뒤 실행기를 다시 켜세요 — 다시 켜면 남은 지시를 다시 처리합니다')}</li>` : ''}
      </ul></div></div>`;
  }
  const other = listenersOtherModel(t);
  if (other.length) {
    const spec = specLabel(t.model, t.effort);
    const ask = L('{id} 진행해줘', { id: t.id });
    const cmds = [t.model ? `/model ${t.model}` : '', t.effort ? `/effort ${t.effort}` : ''].filter(Boolean);
    const watchCmd = sameAgent(t.agent, 'Codex') ? 'devtrack watch --codex' : sameAgent(t.agent, 'Muse') ? 'devtrack watch --muse' : 'devtrack watch --claude';
    return html`<div class="alert alert-amber">${icon('alert')}<div class="alert-body">
      <b>${L('{who}가 기다리고 있지만, 지정한 모델과 달라 이 작업을 받지 않습니다', { who })}</b>
      <p>${L('이 작업: {spec}', { spec })} · ${L('기다리는 AI')}: ${listenersText(other)}</p>
      <ul class="how">
        <li>${L('터미널에서 실행기를 켜 두면 지정한 모델로 실행합니다')} — <code>${watchCmd}</code> ${copyBtn(watchCmd)}</li>
        ${other.some((l) => l.kind === 'wait') ? html`<li>${LH('또는 그 대화에서 {cmds} 로 모델을 바꾼 뒤 채팅에서 요청하세요', { cmds: raw(cmds.map((c) => String(html`<code>${c}</code>`)).join(' · ')) })} — <b>"${ask}"</b> ${copyBtn(ask)}</li>` : ''}
        <li>${L('또는 위의 모델 표시를 눌러 지정을 바꾸거나 해제하세요')}</li>
      </ul></div></div>`;
  }
  return html`<div class="alert alert-amber">${icon('alert')}<div class="alert-body">
    <b>${L('지금 웹 지시를 기다리는 {who}가 없습니다', { who })}</b>
    <p>${L('이 작업은 {who}가 받은 편지함을 확인해야 시작됩니다. 대화 중인 AI 는 작업 단계 사이에만 확인하므로, 지금 다른 일을 하고 있지 않다면 직접 깨워 주세요.', { who })}</p>
    ${wakeHow(t)}</div></div>`;
}

/** 전용 대화로 정한 대기 작업: 다른 대화 · 기본 실행기는 받지 않으므로, 이 작업 전용으로 기다리는 AI 가 있는지와 여는 방법 */
function dedicatedWaitBox(t) {
  const d = dedicatedInfo(t);
  const how = dedicatedHow(t);
  const ls = state.listeners ? agentListeners(t) : null;
  const running = ls?.some((l) => l.state === 'running' && l.running === t.id);
  const fresh = ls?.filter((l) => !(l.seen_tasks || []).includes(seenKey(t))) || [];
  if (running || fresh.length) {
    return html`<div class="alert alert-ok">${icon('lock')}<div class="alert-body">
      <b>${running ? L('전용 실행기가 지금 이 작업을 처리하고 있습니다') : L('이 작업 전용으로 기다리는 AI 가 있습니다')}</b>
      <p>${listenersText(running ? ls : fresh)} — ${running ? L('곧 진행 기록이 나타납니다.') : L('몇 초 안에 이 작업을 시작합니다.')}</p></div></div>`;
  }
  if (ls?.length) { // 이미 본 지시로는 다시 깨어나지 않는다
    const ask = L('{id} 진행해줘', { id: t.id });
    return html`<div class="alert alert-amber">${icon('alert')}<div class="alert-body">
      <b>${L('{who}가 기다리고 있지만, 이 작업은 이미 확인하고 시작하지 않았습니다', { who: aiName(t) })}</b>
      <p>${listenersText(ls)} — ${L('같은 지시로는 다시 깨어나지 않습니다.')}</p>
      <ul class="how"><li>${L('채팅에서 직접 요청하세요')} — <b>"${ask}"</b> ${copyBtn(ask)}</li></ul></div></div>`;
  }
  const items = [];
  if (d.bound) items.push(html`<li>${L('그 대화에서 요청하세요')} — <b>"${L('{id} 진행해줘', { id: t.id })}"</b> ${copyBtn(L('{id} 진행해줘', { id: t.id }))}</li>`);
  if (!how.codex) {
    items.push(html`<li>${d.bound ? L('그 대화가 닫혔다면 새 대화를 열어 보내세요 (그 대화로 옮김)') : L('새 대화를 열어 보내세요')} — <b>"${how.ask}"</b> ${copyBtn(how.ask)}${how.plain ? '' : html`<br><span class="muted">${LH('담당이 <b>{ai}</b> 이므로 그 이름으로 켠 대화여야 합니다 — 터미널에서', { ai: t.agent })} <code>${how.term}</code> ${copyBtn(how.term)}</span>`}</li>`);
  }
  if (!d.bound) items.push(html`<li>${L('사람 없이 돌리려면 터미널에서 전용 실행기를 켜 두세요')} — <code>${how.watchCmd}</code> ${copyBtn(how.watchCmd)}</li>`);
  return html`<div class="alert alert-amber">${icon('lock')}<div class="alert-body">
    <b>${d.bound ? L('이 작업을 맡은 전용 대화({ai})가 지금 웹 지시를 기다리고 있지 않습니다', { ai: d.ai }) : L('전용 대화로 진행하는 작업입니다 — 맡을 대화를 열어 주세요')}</b>
    <p>${L('대기 모드로 기다리는 다른 대화와 기본 실행기는 이 작업을 받지 않습니다 (다른 작업과 섞이지 않게).')}</p>
    <ul class="how">${items}</ul></div></div>`;
}

/** 새 작업 지시 화면: 지금 기다리는 AI 요약 */
function listenersSummary() {
  if (!state.listeners) return '';
  if (!state.listeners.length) {
    return html`<p class="form-note">${icon('alert')} ${L('지금 웹 지시를 기다리는 AI 가 없습니다. 등록한 뒤 AI 를 깨워야 시작됩니다 (작업 화면에 방법이 나옵니다).')}</p>`;
  }
  return html`<p class="form-note ok">${icon('check-circle')} ${L('지금 웹 지시를 기다리는 AI:')} ${listenersText(state.listeners)}</p>`;
}

// ====================================================================== 폴링 / 알림
let polling = null;
let pollAgain = null;
/** 한 번에 하나만 — 늦게 온 예전 응답이 새 기록을 덮거나 같은 알림이 두 번 뜨지 않게. force 는 도는 것이 끝난 뒤 한 번 더 */
function poll({ force = false } = {}) {
  if (polling) {
    if (!force) return polling;
    pollAgain ||= polling.then(() => { pollAgain = null; return poll({ force: true }); });
    return pollAgain;
  }
  polling = pollOnce(force).finally(() => { polling = null; });
  return polling;
}

async function pollOnce(force) {
  if (isLocked()) return;
  const btn = $('#refresh-btn');
  try {
    // 로컬 서버는 바뀐 때를 초 단위로만 알려 주므로(1초 안에 두 번 바뀌면 놓침) 늘 새로 받는다
    const [idx, listenersChanged] = await Promise.all([getJSON('data/index.json', { revalidate: state.mode !== 'live' }), refreshListeners()]);
    const prev = state.index;
    const changed = new Set();
    if (prev) {
      const before = new Map(prev.tasks.map((t) => [t.id, t.updated_at]));
      for (const t of idx.tasks) if (before.get(t.id) !== t.updated_at) changed.add(t.id);
      for (const id of before.keys()) if (!idx.tasks.some((t) => t.id === id)) changed.add(id);
    }
    changed.forEach((id) => state.stale.add(id));
    state.index = idx;
    setModelCatalog(idx.models);
    const hadError = !!state.loadError;
    state.loadError = null;
    processNotifications(idx);
    const dataChanged = !prev || idx.generated_at !== prev.generated_at;
    // 미뤄 둔 갱신(state.pendingRender)도 여기서 다시 시도 — state.index 는 이미 새것이라 dataChanged 로는 다시 잡히지 않는다
    // 지난번에 작업을 받지 못해 옛 내용(또는 오류)을 보이는 화면도 — 색인의 변경은 이미 썼으므로 여기서 보지 않으면 다음 변경까지 그대로다
    const behind = parseRoute().name !== 'new' && [...state.used].some((id) => state.stale.has(id));
    if (force || hadError || state.pendingRender || behind || (dataChanged && isRelevant(changed, prev, idx))) {
      if (!force && prev && isBusy()) deferRender();
      else await render({ keepScroll: !!prev, auto: !force && !!prev });
    } else if (state.liveShown !== liveKey() && parseRoute().name === 'dashboard' && !isBusy()) {
      await render({ keepScroll: true, auto: true });
    } else if (listenersChanged && LISTENER_VIEWS.includes(parseRoute().name) && !isBusy()) {
      await render({ keepScroll: true, auto: true }); // 기다리는 AI 표시만 바뀜 — 입력 중이면 다음 폴링에
    } else {
      updateChrome();
    }
  } catch (e) {
    if (e.status === 401 || e.status === 403) {
      // 비밀번호를 새로 걸었거나 바꿨거나, 이 브라우저의 쿠키가 지워짐 — 비밀번호를 묻는다
      const a = await checkAccess();
      if (a.state === 'locked') return showLock(a.auth);
    }
    state.loadError = e;
    if (!state.index) await render();
    else updateChrome();
  }
  if (btn && force) { btn.classList.remove('spin'); void btn.offsetWidth; btn.classList.add('spin'); }
}

const EVENT_TONE = { issue: 'orange', error: 'red', commit: 'green', artifact: '', status: 'green' };

function processNotifications(idx) {
  const pending = new Map(idx.notifications.map((n) => [`${n.task_id}/${n.approval_id}`, n]));
  const latest = Math.max(0, ...idx.events.map((e) => tsNum(e.ts)));
  if (state.knownPending) {
    let shown = 0;
    for (const [k, n] of pending) {
      if (state.knownPending.has(k) || shown >= 3) continue;
      shown++;
      notify({
        title: `${L('승인 요청§하나')}: ${n.title}`, meta: `${n.task_id} · ${n.task_title}`, tone: 'amber',
        href: `#/task/${n.task_id}/approvals`, sticky: true,
      });
    }
    idx.events
      .filter((e) => tsNum(e.ts) > state.lastEventTs && e.kind !== 'approval')
      .slice(0, 3)
      .forEach((e) => {
        const tone = e.kind === 'status' && e.meta?.to === 'blocked' ? 'red' : EVENT_TONE[e.kind] ?? '';
        notify({ title: e.message, meta: `${e.task_id} · ${e.task_title}`, tone, href: `#/task/${e.task_id}` });
      });
  }
  state.knownPending = new Set(pending.keys());
  state.lastEventTs = Math.max(state.lastEventTs, latest);
}

function notify(opts) {
  toast(opts);
  if (LS.get('desktopNotify', false) && 'Notification' in window && Notification.permission === 'granted') {
    try {
      const n = new Notification(opts.title, { body: opts.meta || '', tag: opts.href || opts.title });
      n.onclick = () => { window.focus(); if (opts.href) location.hash = opts.href; n.close(); };
    } catch { /* 일부 브라우저는 페이지에서 직접 생성 불가 */ }
  }
}

function toast({ title, meta, tone = '', href, sticky = false }) {
  const box = $('#toasts');
  const el = document.createElement('div');
  el.className = `toast ${tone}`;
  el.setAttribute('role', 'status');
  el.innerHTML = html`<div class="body"><div class="title">${title}</div>${meta ? html`<div class="meta">${meta}</div>` : ''}${href ? html`<a class="go" href="${href}">${L('확인하기')} →</a>` : ''}</div><button class="x" aria-label="${L('닫기')}">${icon('x')}</button>`.s;
  el.querySelector('.x').onclick = () => el.remove();
  el.querySelector('.go')?.addEventListener('click', () => el.remove());
  box.appendChild(el);
  setTimeout(() => el.remove(), sticky ? 20000 : 6000);
  while (box.children.length > 4) box.firstChild.remove();
}

// ====================================================================== 상단바 / 사이드바
/** 작업이 속한 분야 화면 주소 (브레인스토밍 · 문서 리뷰는 그 작업을 고른 채로) */
function sectionHref(t) {
  const sec = SECTION_OF_TYPE[t.type] || 'tasks';
  return PER_TASK_SECTIONS.includes(sec) ? `#/${sec}/${t.id}` : `#/${sec}`;
}

function sectionOfTask(id) {
  const t = state.index?.tasks.find((x) => x.id === id);
  return t ? SECTION_OF_TYPE[t.type] : null;
}

function updateChrome(route = parseRoute()) {
  let navName = { new: 'new' }[route.name] || route.name;
  if (route.name === 'task') navName = sectionOfTask(route.rest[0]) || 'tasks';
  if (route.name === 'artifact') navName = sectionOfTask(route.rest[0]) || 'artifacts';
  $$('.nav-item').forEach((a) => a.classList.toggle('active', a.dataset.nav === navName));
  const idx = state.index;
  const pending = idx ? idx.notifications.length : 0;
  const setCount = (sel, n) => { const el = $(sel); el.textContent = n; el.hidden = !n; };
  setCount('#nav-approvals-count', pending);
  // 분야별 메뉴에는 그 분야의 승인 대기 수
  const pendIn = (sec) => (idx ? idx.notifications.filter((n) => sectionOfTask(n.task_id) === sec).length : 0);
  setCount('#nav-code-count', pendIn('code'));
  setCount('#nav-papers-count', pendIn('papers'));
  setCount('#nav-analysis-count', pendIn('analysis'));
  setCount('#nav-brainstorm-count', pendIn('brainstorm'));
  setCount('#nav-docreview-count', pendIn('docreview'));
  setCount('#nav-slides-count', pendIn('slides'));
  setCount('#nav-posters-count', pendIn('posters'));
  setCount('#nav-visuals-count', pendIn('visuals'));
  const seen = LS.get('seenTs', 0);
  const unseen = idx ? idx.events.filter((e) => e.kind !== 'approval' && tsNum(e.ts) > seen).length : 0;
  $('#bell-count').textContent = pending;
  $('#bell-count').hidden = !pending;
  $('#bell-dot').hidden = !!pending || !unseen;
  document.title = `${pending ? `(${pending}) ` : ''}DevTrack · ${L('AI 협업 작업 관리')}`;

  const chip = $('#mode-chip');
  if (state.loadError && idx) {
    chip.className = 'mode-chip error';
    chip.innerHTML = `<span class="dot"></span><span>${L('연결 끊김')}</span>`;
    chip.title = `${L('데이터를 새로 불러오지 못했습니다')}: ${state.loadError.message}`;
  } else if (state.mode === 'live') {
    chip.className = 'mode-chip live';
    chip.innerHTML = `<span class="dot"></span><span>${L('실시간')}<span class="label-long"> · ${L('로컬 서버')}</span></span>`;
    chip.title = L('로컬 서버에 연결됨: 웹에서 승인·피드백·작업 지시가 바로 저장됩니다');
  } else {
    chip.className = 'mode-chip';
    chip.innerHTML = `<span class="dot"></span><span>${L('정적')}<span class="label-long"> · ${L('읽기 전용')}</span></span>`;
    chip.title = L('정적 호스팅 모드: 데이터는 자동 갱신되지만, 승인/피드백은 담당 AI 에게 전달할 메시지로 표시됩니다');
  }
  const guard = state.access?.state === 'unprotected'
    ? html`<div class="lock-warn" title="${L('data/ 폴더를 누구나 읽을 수 있습니다 — .htaccess 를 읽는 Apache 서버에 올리거나 devtrack serve 로 여세요')}">${icon('alert')} ${L('비밀번호 보호가 동작하지 않음')}</div>`
    : state.access?.auth ? html`<button class="lock-btn" data-action="lock" title="${L('이 브라우저에서 비밀번호를 지우고 잠급니다')}">${icon('lock')} ${L('잠그기')}</button>` : '';
  $('#sync-info').innerHTML = html`${idx
    ? html`${L('데이터 갱신')} <b>${ago(idx.generated_at)}</b><br>${L('{n}초마다 자동 확인', { n: POLL_MS / 1000 })}`
    : L('데이터 없음')}${guard}`.s;
  if ($('#notif-dd').classList.contains('open')) renderDropdown();
}

function renderDropdown() {
  const idx = state.index;
  const dd = $('#notif-dd');
  if (!idx) { dd.innerHTML = `<div class="empty">${L('데이터 없음')}</div>`; return; }
  const seen = LS.get('seenTs', 0);
  const pend = idx.notifications;
  const evs = idx.events.filter((e) => e.kind !== 'approval').slice(0, 15);
  const perm = 'Notification' in window ? Notification.permission : 'unsupported';
  const on = LS.get('desktopNotify', false) && perm === 'granted';
  dd.innerHTML = html`
    <div class="dd-head"><b>${L('알림')}</b><a href="#/approvals" data-close-dd>${L('승인 요청 보기')}</a></div>
    <div class="dd-sec">${L('결정 대기')} · ${pend.length}</div>
    ${pend.length ? pend.map((n) => html`
      <a class="dd-item" href="#/task/${n.task_id}/approvals" data-close-dd>
        <span class="ic tone-amber">${icon(pick(APPROVAL_KIND, n.kind, 'general').icon)}</span>
        <div class="body"><div class="title">${n.title}</div><div class="meta">${n.task_id} · ${n.task_title} · ${ago(n.created_at)}</div></div>
      </a>`) : html`<div class="dd-item muted">${L('대기 중인 승인 요청이 없습니다')}</div>`}
    <div class="dd-sec">${L('최근 소식')}</div>
    ${evs.length ? evs.map((e) => {
      const k = pick(LOG_KIND, e.kind, 'info');
      return html`<a class="dd-item ${tsNum(e.ts) > seen ? 'unseen' : ''}" href="#/task/${e.task_id}" data-close-dd>
        <span class="ic tone-${k.tone}">${icon(k.icon)}</span>
        <div class="body"><div class="title">${e.message}</div><div class="meta">${e.task_id} · ${authorName(e.author)} · ${ago(e.ts)}</div></div>
      </a>`;
    }) : html`<div class="dd-item muted">${L('새 소식이 없습니다')}</div>`}
    <div class="dd-foot">
      <span>${perm === 'unsupported' ? L('이 브라우저는 데스크톱 알림을 지원하지 않습니다') : perm === 'denied' ? L('브라우저에서 알림이 차단됨') : on ? L('데스크톱 알림 켜짐') : L('데스크톱 알림 꺼짐')}</span>
      ${perm !== 'unsupported' && perm !== 'denied' ? html`<button class="btn btn-sm" data-action="desktop-notify">${on ? L('끄기') : L('켜기')}</button>` : ''}
    </div>`.s;
}

// ====================================================================== 공통 컴포넌트
const statusBadge = (s) => badge(STATUS, s, { dot: true });
const typeBadge = (t) => badge(TYPES, t, { withIcon: true });

function repoLabel(repo = {}) {
  if (repo.url) {
    const m = /github\.com[:/](.+?)(?:\.git)?$/.exec(repo.url);
    if (m) return { text: m[1], href: `https://github.com/${m[1]}` };
    return { text: repo.url, href: /^https?:/.test(repo.url) ? repo.url : null };
  }
  return repo.path ? { text: repo.path, href: null } : null;
}

const shortPath = (p) => {
  const s = String(p || '').split('/').filter(Boolean);
  return s.length > 2 ? `…/${s.slice(-2).join('/')}` : String(p || '');
};

function commitLink(remoteUrl, sha) {
  const short = (sha || '').slice(0, 8);
  const m = /github\.com[:/](.+?)(?:\.git)?$/.exec(remoteUrl || '');
  return m ? html`<a class="mono" href="https://github.com/${m[1]}/commit/${sha}" target="_blank" rel="noopener">${short}</a>` : html`<code>${short}</code>`;
}

function progressBar(t, lg = false) {
  return html`<div class="progress ${lg ? 'lg' : ''} s-${t.status}"><span style="width:${Math.max(0, Math.min(100, t.progress || 0))}%"></span></div>`;
}

/** 작업의 '지금 상태'를 한 줄로: 진행 중이면 현재 단계, 승인 대기면 무엇을 기다리는지 */
function taskNow(t) {
  if (t.status === 'awaiting_approval') {
    const n = state.index?.notifications.find((x) => x.task_id === t.id);
    if (n) return { label: L('승인 대기'), text: n.title };
  }
  if (t.status === 'in_progress' && t.current_step) return { label: L('지금'), text: t.current_step };
  return { label: L('최근'), text: t.last_log?.message || t.current_step || '' };
}

/** 연결된 작업 (양방향: 내가 연결한 것 + 나를 연결한 것) */
function linksOf(id) {
  const tasks = state.index?.tasks || [];
  const me = tasks.find((t) => t.id === id);
  const ids = new Set(me?.related || []);
  tasks.forEach((t) => { if ((t.related || []).includes(id)) ids.add(t.id); });
  return [...ids].map((rid) => tasks.find((t) => t.id === rid)).filter(Boolean);
}
const artsOf = (id) => (state.index?.artifacts || []).filter((a) => a.task_id === id);
const figuresOf = (id) => artsOf(id).filter((a) => a.kind === 'image' && a.path);

function taskCard(t, { thumbs = false, links = false, repo = false, fresh = false } = {}) {
  const now = taskNow(t);
  const rl = repo ? repoLabel(t.repo) : null;
  // 로컬 경로는 앞부분이 길어 잘리므로 끝의 두 단계만 (전체 경로는 마우스를 올리면)
  const repoText = rl && !t.repo?.url ? shortPath(rl.text) : rl?.text;
  const figs = thumbs ? figuresOf(t.id).slice(0, 4) : [];
  const papers = links ? linksOf(t.id).filter((x) => x.type === 'paper') : [];
  const inner = html`
    <div class="tc-top">${typeBadge(t.type)}${statusBadge(t.status)}${workMark(t)}<span class="tc-id">${t.id}</span></div>
    <div class="tc-title">${t.title}</div>
    ${papers.length ? html`<div class="tc-link">${icon('book')} ${L('논문용')} · ${papers.map((p) => `${p.id} ${p.title}`).join(', ')}</div>` : ''}
    ${rl ? html`<div class="tc-link tc-repo" title="${rl.text}">${icon('git')} ${repoText}${t.repo?.branch ? ` · ${t.repo.branch}` : ''}</div>` : ''}
    <div class="tc-step">${now.text ? html`<span class="lbl">${now.label}</span>${now.text}` : html`<span class="muted">${L('기록 없음')}</span>`}</div>
    ${figs.length ? html`<div class="tc-thumbs">${figs.map((a) => html`<img src="${artifactUrl(a.task_id, a)}" alt="" loading="lazy" title="${a.title}">`)}</div>` : ''}
    <div class="tc-prog">${progressBar(t)}<span class="pct">${t.progress || 0}%</span></div>
    <div class="tc-meta">
      <span>${agentLabel(t)}${dedicatedInfo(t) ? html` <span class="tc-ded" title="${dedicatedInfo(t).title}">${icon('lock')}${L('전용')}</span>` : ''}${t.orchestrate ? html` <span class="tc-ded" title="${L('담당 AI 가 감독이 되어 일을 나눠 맡기고 합칩니다')}">${icon('branch')}${L('감독')}</span>` : ''}</span><span>${ago(t.updated_at)}</span>
      ${t.pending_approvals ? html`<span class="flag amber">${icon('bell')}${L('승인§개수')} ${t.pending_approvals}</span>` : ''}
      ${t.open_issues ? html`<span class="flag ${t.max_severity >= 2 ? 'red' : 'orange'}">${icon('alert')}${L('문제')} ${t.open_issues}</span>` : ''}
    </div>`;
  // 분야 목록의 진행 중 작업은 카드 아래에 '다음 입력은 새 대화로' — 링크 안에는 단추를 넣을 수 없어 카드를 div 로 감싼다
  const foot = fresh ? freshMini(t) : '';
  if (foot) return html`<div class="task-card has-foot"><a class="tc-main" href="#/task/${t.id}">${inner}</a>${foot}</div>`;
  return html`<a class="task-card" href="#/task/${t.id}">${inner}</a>`;
}

/** 작업 한 줄 — 대시보드 '진행 중인 작업' 의 목록 보기. 카드와 같은 내용을 두 줄로 (제목 · 배지 / 지금 하는 일 · 진행률 · 담당 AI) */
function taskRow(t) {
  const now = taskNow(t);
  const ded = dedicatedInfo(t);
  return html`<a class="tl-row" href="#/task/${t.id}">
    <div class="tl-title" title="${t.title}"><span class="tl-id">${t.id}</span>${t.title}</div>
    <div class="tl-badges">${workMark(t)}${typeBadge(t.type)}${statusBadge(t.status)}
      ${t.pending_approvals ? html`<span class="flag amber">${icon('bell')}${L('승인§개수')} ${t.pending_approvals}</span>` : ''}
      ${t.open_issues ? html`<span class="flag ${t.max_severity >= 2 ? 'red' : 'orange'}">${icon('alert')}${L('문제')} ${t.open_issues}</span>` : ''}</div>
    <div class="tl-step">${now.text ? html`<span class="lbl">${now.label}</span>${now.text}` : html`<span class="muted">${L('기록 없음')}</span>`}</div>
    <div class="tl-side">
      <div class="tl-prog">${progressBar(t)}<span class="pct">${t.progress || 0}%</span></div>
      <span>${agentLabel(t)}${ded ? html` <span class="tc-ded" title="${ded.title}">${icon('lock')}${L('전용')}</span>` : ''}${t.orchestrate ? html` <span class="tc-ded" title="${L('담당 AI 가 감독이 되어 일을 나눠 맡기고 합칩니다')}">${icon('branch')}${L('감독')}</span>` : ''}</span><span>${ago(t.updated_at)}</span>
    </div>
  </a>`;
}

/** 최근 활동에 붙이는 작업 제목 — 앞부분만: 한글 FEED_TITLE 자 너비 (영문 · 숫자는 그 두 배 글자),
 *  넘으면 띄어쓰기에서 잘라 … (전체 제목은 마우스를 올리면) */
const FEED_TITLE = 14;
function shortTitle(s, n = FEED_TITLE) {
  const ch = Array.from(String(s || '').trim());
  let w = 0;
  const cut = ch.findIndex((c) => (w += c.codePointAt(0) >= 0x1100 ? 2 : 1) > n * 2);
  if (cut < 0) return ch.join('');
  let head = ch.slice(0, cut).join('');
  const sp = head.lastIndexOf(' ');
  if (ch[cut] !== ' ' && sp >= head.length * 0.6) head = head.slice(0, sp); // 낱말 가운데서 자르지 않음 (너무 많이 줄지 않을 때만)
  return `${head.replace(/[\s([{<·:,;/—–-]+$/, '')}…`;
}

function feedItem(e) {
  const k = pick(LOG_KIND, e.kind, 'info');
  return html`<li>
    <span class="ic tone-${k.tone}">${icon(k.icon)}</span>
    <div class="body">
      <div class="msg">${e.kind === 'user' ? html`<b>${L('사용자')}:</b> ${e.message}` : e.message}</div>
      <div class="meta"><a href="#/task/${e.task_id}">${e.task_id}</a>${e.task_title
        ? html`<a class="feed-task" href="#/task/${e.task_id}" title="${e.task_title}">${shortTitle(e.task_title)}</a>`
        : html`<span>${authorName(e.author)}</span>`}${ago(e.ts)}</div>
    </div>
  </li>`;
}

/** 사용자 메시지가 AI 에게 전달됐는지 (받은 편지함에서 --ack 로 처리 표시했는지) */
const ackBadge = (e) => (e.ack === true ? html`<span class="badge tone-green">${icon('check')} ${L('AI 확인함')}</span>`
  : e.ack === false ? html`<span class="badge tone-amber">${icon('clock')} ${L('AI 확인 전')}</span>` : '');

/** 결과물 화면에서 보낸 메시지가 가리키는 결과물 */
function msgArtifactLink(e, tid) {
  const fid = e.meta?.artifact;
  if (!fid) return '';
  const v = e.meta.version > 1 ? ` (v${e.meta.version})` : '';
  const label = html`${icon('file')} ${L('결과물§하나')} ${fid}${e.meta.artifact_title ? ` · ${e.meta.artifact_title}` : ''}${v}`;
  return tid ? html`<a class="msg-art" href="#/artifact/${tid}/${fid}">${label}</a>` : html`<span class="msg-art">${label}</span>`;
}

function timelineItem(e, { taskLink = false, tid = e.task_id } = {}) {
  const k = pick(LOG_KIND, e.kind, 'info');
  const isUser = e.author === 'user';
  const commit = e.kind === 'commit' && e.meta?.commit ? html` · ${commitLink(e.meta.remote_url, e.meta.commit)}` : '';
  return html`<li class="kind-${e.kind} ${isUser ? 'user' : ''}">
    <span class="ic tone-${k.tone}">${icon(k.icon)}</span>
    <div class="body">
      ${e.kind === 'user'
        ? html`<div class="head"><span class="msg">${L('사용자 메시지')}</span>${msgArtifactLink(e, tid)}${ackBadge(e)}</div><div class="msg-box markdown-body compact">${raw(renderMarkdown(e.message))}</div>`
        : e.kind === 'agent'
          ? html`<div class="head"><span class="msg">${L('{from} → {to} AI 메시지', { from: authorName(e.author), to: e.meta?.to || 'AI' })}</span></div><div class="msg-box agent-msg">${e.message}</div>`
          : html`<div class="head"><span class="msg">${e.message}</span></div>`}
      <div class="meta">${authorName(e.author)} · ${ago(e.ts)}${e.ref ? ` · ${e.ref}` : ''}${commit}${taskLink ? html` · <a href="#/task/${e.task_id}">${e.task_id} ${e.task_title}</a>` : ''}</div>
      ${e.detail ? html`<div class="detail markdown-body compact">${raw(renderMarkdown(e.detail))}</div>` : ''}
    </div>
  </li>`;
}

function issueItem(i) {
  const sev = pick(SEVERITY, i.severity, 'medium');
  return html`<div class="issue ${i.status}">
    <span class="sev sev-${i.severity}"></span>
    <div class="body">
      <div class="title">${i.title} <span class="badge tone-${sev.tone}">${sev.label}</span>${i.status === 'resolved' ? html`<span class="badge tone-green">${icon('check')}${L('해결됨')}</span>` : ''}</div>
      <div class="meta">${i.id} · ${authorName(i.author)} · ${ago(i.created_at)}${i.resolved_at ? html` · ${L('해결')} ${ago(i.resolved_at)}` : ''}</div>
      ${i.detail ? html`<div class="detail markdown-body compact">${raw(renderMarkdown(i.detail))}</div>` : ''}
      ${i.resolution ? html`<div class="resolution"><b>${L('해결')}:</b> ${i.resolution}</div>` : ''}
    </div>
  </div>`;
}

// ---- 결과물 묶음: 연관 결과물(parent 가 있는 것 — 리포트가 가리키는 그림 · 표 · 스크립트, 같은 이름의 PDF 판)은
// 결과물 목록에 따로 두지 않고 묶은 결과물(리포트) 화면 아래에 나열한다 (store.GROUP_CATEGORIES · devtrack group).
// 그림 · 데이터처럼 종류를 골라 보는 곳(필터 · 그림 모음)에는 그대로 나오고 '↳ F-3' 으로 묶은 결과물을 알린다
const topArts = (items) => items.filter((a) => !a.parent);
let kidMemo = null;
/** 결과물의 연관 결과물 수 (index 기준) */
function kidCount(tid, a) {
  const all = state.index?.artifacts || [];
  if (!kidMemo || kidMemo.all !== all) {
    const m = new Map();
    for (const x of all) if (x.parent) m.set(`${x.task_id}/${x.parent}`, (m.get(`${x.task_id}/${x.parent}`) || 0) + 1);
    kidMemo = { all, m };
  }
  return kidMemo.m.get(`${tid}/${a.id}`) || 0;
}
/** 목록에서 빠진 연관 결과물 안내 (몇 개가 리포트 아래에 있는지) */
const kidsNote = (n) => (n ? html`<span class="art-note">${icon('clip')} ${L('연관 결과물 {n}개는 묶은 결과물(리포트)을 열면 아래에 나옵니다', { n })}</span>` : '');

function artRow(tid, a, { showTask = false, thumb = false, inGroup = false } = {}) {
  const k = pick(ART_KIND, a.kind, 'file');
  const img = thumb && a.kind === 'image' && a.path ? artifactUrl(tid, a) : null;
  const kids = kidCount(tid, a);
  return html`<a class="art-row" href="#/artifact/${tid}/${a.id}">
    <span class="ic ${img ? 'has-img' : ''}">${img ? html`<img src="${img}" alt="" loading="lazy">` : icon(k.icon)}</span>
    <div class="body"><div class="title">${a.title}</div><div class="meta">${showTask ? `${tid} · ` : `${a.id} · `}${k.label}${a.category === 'review' ? ` · ${L('리뷰')}` : a.category === 'source' ? ` · ${sourceLabel(a)}` : a.category === 'visual' ? ` · ${L('시각화')}` : ''}${a.version > 1 ? ` · v${a.version}` : ''} · ${ago(a.updated_at || a.created_at)}${a.size ? ` · ${fmtBytes(a.size)}` : ''}${kids ? ` · ${L('연관 결과물 {n}개', { n: kids })}` : ''}${a.parent && !inGroup ? ` · ${L('{id} 의 연관 결과물', { id: a.parent })}` : ''}${showTask && a.task_title ? ` · ${a.task_title}` : ''}</div></div>
    ${icon('chev')}
  </a>`;
}

/** 결과물 분류 표시: 리뷰 리포트 · 검토할 문서(문서 리뷰의 원본) · 리뷰할 변경(AI 리뷰의 diff) */
const sourceLabel = (a) => (a.sent ? L('보낸 파일') : a.kind === 'diff' ? L('리뷰할 변경') : L('검토할 문서'));
function catBadge(a) {
  if (a.category === 'review') return html`<span class="badge tone-violet">${L('리뷰')}</span>`;
  if (a.category === 'visual') return html`<span class="badge tone-pink">${L('시각화')}</span>`;
  if (a.category === 'source') return html`<span class="badge tone-orange">${sourceLabel(a)}</span>`;
  return '';
}

/** 카드의 묶음 표시: 묶은 결과물이면 📎 연관 결과물 수, 연관 결과물이면 ↳ 묶은 결과물 ID */
function kidBadge(a) {
  const n = kidCount(a.task_id, a);
  if (n) return html`<span class="badge tone-teal kid-badge" title="${L('연관 결과물 {n}개 — 열면 아래에 나옵니다', { n })}">${icon('clip')}${n}</span>`;
  if (a.parent) return html`<span class="badge" title="${L('{id} 의 연관 결과물', { id: a.parent })}">↳ ${a.parent}</span>`;
  return '';
}

function artCard(a) {
  const k = pick(ART_KIND, a.kind, 'file');
  const url = a.path ? artifactUrl(a.task_id, a) : null;
  return html`<a class="art-card" href="#/artifact/${a.task_id}/${a.id}">
    <div class="thumb">${a.kind === 'image' && url ? html`<img src="${url}" alt="" loading="lazy">` : icon(k.icon)}</div>
    <div class="info">
      <div class="title" title="${a.title}">${a.title}</div>
      <div class="meta"><span class="badge">${k.label}</span>${catBadge(a)}${a.version > 1 ? html`<span class="badge tone-accent" title="${L('이전 버전 {n}개 보관', { n: a.version - 1 })}">v${a.version}</span>` : ''}${kidBadge(a)}<span>${a.task_id}</span>${ago(a.updated_at || a.created_at)}</div>
    </div>
  </a>`;
}

// 결과물 보기 방식: 카드 격자(grid) 또는 세로 목록(list). 보는 사람의 브라우저에 기억한다
const artView = () => (LS.get('artView', 'grid') === 'list' ? 'list' : 'grid');

/** 카드 · 목록 보기 단추 — action 은 고른 값을 기억하는 동작 (결과물 art-view · 대시보드 dash-view) */
function viewToggle(v, action) {
  const b = (key, ic, label) => html`<button type="button" class="${v === key ? 'on' : ''}" data-action="${action}" data-view="${key}"
    aria-pressed="${v === key ? 'true' : 'false'}" title="${label}" aria-label="${label}">${icon(ic)}</button>`;
  return html`<div class="seg view-toggle" role="group" aria-label="${L('보기 방식')}">${b('grid', 'grid', L('카드로 보기'))}${b('list', 'list', L('목록으로 보기'))}</div>`;
}
const artViewToggle = () => viewToggle(artView(), 'art-view');

// 결과물 순서: 최신순(마지막으로 올리거나 새 버전이 된 것이 위 — 기본) 또는 작업별(작업 번호가 큰 작업부터 묶고,
// 작업 안에서는 만든 순서 F-1, F-2 …). 한 작업의 결과물 탭에서는 작업별 = 만든 순서. 보는 사람의 브라우저에 기억한다
const artSort = () => (LS.get('artSort', 'time') === 'task' ? 'task' : 'time');
const idNum = (id) => parseInt(String(id ?? '').replace(/^\D*-?/, ''), 10) || 0;
const artTime = (a) => tsNum(a.updated_at || a.created_at);

function sortArtifacts(items) {
  const out = [...items];
  if (artSort() === 'task') out.sort((x, y) => idNum(y.task_id) - idNum(x.task_id) || idNum(x.id) - idNum(y.id));
  else out.sort((x, y) => artTime(y) - artTime(x) || idNum(y.task_id) - idNum(x.task_id) || idNum(y.id) - idNum(x.id));
  return out;
}

function artSortToggle({ single = false } = {}) {
  const v = artSort();
  const b = (key, ic, label, tip) => html`<button type="button" class="${v === key ? 'on' : ''}" data-action="art-sort" data-sort="${key}"
    aria-pressed="${v === key ? 'true' : 'false'}" title="${tip}">${icon(ic)} ${label}</button>`;
  return html`<div class="seg sort-toggle" role="group" aria-label="${L('순서')}">${b('time', 'clock', L('최신순'), L('최근에 올리거나 새 버전이 된 결과물부터'))}${single
    ? b('task', 'list', L('만든 순서'), L('만든 순서대로 (F-1, F-2 …)'))
    : b('task', 'folder', L('작업별'), L('작업별로 묶어서, 작업 안에서는 만든 순서대로'))}</div>`;
}

const artTools = (opts) => html`<div class="art-toggles">${artSortToggle(opts)}${artViewToggle()}</div>`;

/** 결과물 모음 — 고른 순서와 보기 방식대로. 여러 작업의 결과물을 작업별로 보면 작업마다 제목 줄을 단다 */
function artCollection(items, { showTask = true } = {}) {
  const sorted = sortArtifacts(items);
  if (!showTask || artSort() !== 'task') return artItems(sorted, { showTask });
  const groups = [];
  for (const a of sorted) {
    const g = groups[groups.length - 1];
    if (g && g.id === a.task_id) g.items.push(a);
    else groups.push({ id: a.task_id, title: a.task_title, items: [a] });
  }
  return html`${groups.map((g) => html`<section class="art-group">
    <h3 class="art-group-head"><a href="#/task/${g.id}/artifacts"><span class="mono">${g.id}</span> ${g.title || ''}</a><span class="n">${g.items.length}</span></h3>
    ${artItems(g.items, { showTask: false })}</section>`)}`;
}

function artItems(items, { showTask }) {
  if (artView() === 'list') {
    return html`<div class="card art-list">${items.map((a) => artRow(a.task_id, a, { showTask, thumb: true }))}</div>`;
  }
  return html`<div class="art-grid">${items.map(artCard)}</div>`;
}

function planList(t) {
  const plan = t.plan || [];
  if (!plan.length) return html`<div class="muted">${L('아직 계획이 등록되지 않았습니다')}</div>`;
  const cur = t.status === 'done' ? -1 : plan.findIndex((p) => !p.done);
  return html`<ol class="plan">${plan.map((p, i) => html`
    <li class="${p.done ? 'done' : ''} ${i === cur ? 'current' : ''}">
      <span class="num">${i + 1}</span><span class="box">${p.done ? icon('check') : ''}</span><span class="txt">${p.text}</span>
    </li>`)}</ol>`;
}

function feedbackHint(t) {
  const ai = aiName(t);
  if (state.mode !== 'live') return L('정적 모드: 보내기를 누르면 {ai}에게 전달할 내용이 표시됩니다', { ai });
  const ls = listenersFor(t);
  if (!ls) return L('{ai}에게 devtrack inbox 로 전달됩니다', { ai });
  if (ls.length) return L('{ai}가 웹 지시를 기다리는 중 — 바로 전달됩니다', { ai });
  return L('지금 기다리는 {ai}가 없어, {ai}가 다음에 받은 편지함을 확인할 때 전달됩니다', { ai });
}

/** 결과물 화면: 이 결과물에 보낸 메시지와 그 뒤의 새 버전 (오래된 것부터) — 보낸 적이 없으면 비움 */
function artifactThread(t, art) {
  const items = (t.log || []).filter((e) => e.ref === art.id && (e.kind === 'user' || e.kind === 'artifact'));
  if (!items.some((e) => e.kind === 'user')) return '';
  return html`<div class="fb-thread">
    <div class="fb-thread-head">${L('이 결과물에 보낸 요청과 새 버전')}</div>
    <ul class="timeline">${items.slice(-12).map((e) => timelineItem(e, { tid: t.id }))}</ul>
  </div>`;
}

/** 작업의 담당 AI 에게 메시지 보내기. artifact 를 주면 결과물 화면의 '수정 요청 · 추가 지시' 칸 (그 결과물을 가리키는 메시지) */
// 시각화 요청 버튼을 두는 작업 유형 — 보낸 메시지는 AI 의 inbox 에서 /visualize-doc 스킬로 안내된다 (cli.VISUAL_TYPES)
const VISUAL_TYPES = ['paper', 'docreview', 'visualization', 'visual'];
// 사용자가 고쳐 보낼 메시지라 화면 언어로
const VISUAL_REQUEST = {
  ko: '이 문서를 시각화해 주세요 (/visualize-doc) — 짜임새 있는 요약과 핵심 모식도 · 문서 구조 도식.\n초점 (선택): ',
  en: 'Please visualize this document (/visualize-doc): a structured summary with the main schematic and a diagram of the document structure.\nFocus (optional): ',
};

function fillVisualRequest(task) {
  const ta = document.getElementById(feedbackId(task));
  if (!ta) return;
  const req = VISUAL_REQUEST[getLang() === 'en' ? 'en' : 'ko'];
  if (!ta.value.includes('/visualize-doc')) ta.value = ta.value.trim() ? `${ta.value.trim()}\n\n${req}` : req;
  ta.focus();
  ta.setSelectionRange(ta.value.length, ta.value.length);
}

/** 메시지 칸의 id — 써 둔 글(state.drafts)의 이름이기도 하므로, 결과물마다 · 작업 메시지마다 달라야 다른 칸에 나타나지 않는다 */
const feedbackId = (task, artifact) => `fb-${task}${artifact ? `-${artifact}` : ''}`;

function feedbackBox(t, title = L('{ai}에게 메시지', { ai: aiName(t) }), { artifact = null } = {}) {
  const ai = aiName(t);
  return html`<section class="card feedback-card">
    <div class="card-head"><h2>${icon('message')} ${title}</h2></div>
    <div class="card-body">
      ${artifact ? html`${artifactThread(t, artifact)}<p class="fb-note">${L('보낸 내용은 결과물 {id} 에 대한 메시지로 {ai}에게 전달됩니다. 고친 결과물은 이 화면에 새 버전으로 올라옵니다.', { id: artifact.id, ai })}</p>` : ''}
      <textarea id="${feedbackId(t.id, artifact?.id)}" placeholder="${artifact ? L('이 결과물에서 고칠 부분이나 추가로 할 일을 적어 주세요 (markdown 지원)') : L('추가 지시, 질문, 수정 요청 등을 입력하세요 (markdown 지원)')}"></textarea>
      <div class="actions">
        <span class="hint">${feedbackHint(t)}</span>
        ${!artifact && VISUAL_TYPES.includes(t.type) ? html`<button class="btn" data-action="visual-request" data-task="${t.id}" title="${L('문서를 요약하고 도식으로 그려 달라는 메시지를 채웁니다 — 보내기 전에 고칠 수 있습니다')}">${icon('image')} ${L('시각화 요청')}</button>` : ''}
        ${state.mode === 'live' && freshOpen(t) ? freshPickInline(t) : ''}
        <button class="btn btn-primary" data-action="comment" data-task="${t.id}" data-artifact="${artifact?.id || ''}" title="${L('단축키: {key}', { key: SEND_KEY })}">${icon('send')} ${L('보내기')}${kbdHint()}</button>
      </div>
    </div>
  </section>`;
}

// ---------------------------------------------------------------------- 메시지를 새 대화에서 (watch --fresh + 메시지)
// 정적: 보내기 창의 체크박스 → 메시지 끝 문단(mailbox.FRESH_TRAILER 와 같은 첫머리 — 우편함이 표시를 먼저 남기고 메시지를 넣음)
// 실시간: 메시지 칸의 체크박스 → api/tasks/<T>/comments 의 fresh
const FRESH_TRAILER = '이 메시지는 새 대화에서 처리합니다';
const freshOpen = (t) => !!t && !['done', 'cancelled'].includes(t.status);
const FRESH_PICK_HINT = () => L('실행기(devtrack watch)가 인계 메모를 먼저 최신으로 고치고, 그 메모부터 읽는 새 대화에서 이 메시지를 처리합니다 — 긴 작업의 단계가 바뀔 때 토큰 절약');

function freshPickInline(t) {
  const on = !!t.fresh || state.freshPick.has(t.id);
  return html`<label class="fresh-pick" title="${t.fresh ? L('이미 예약됨 — 다음 입력은 새 대화로 시작합니다') : FRESH_PICK_HINT()}"><input type="checkbox" data-fresh-pick="${t.id}" ${on ? raw('checked') : ''} ${t.fresh ? raw('disabled') : ''}>${icon('refresh')} ${L('새 대화로')}</label>`;
}

/** 정적 모드 보내기 창의 메시지 · 명령 (fresh = 새 대화에서 처리) */
function commentTexts({ task, fid, art, message }, fresh) {
  const base = `[DevTrack 메시지] ${task}${fid ? ` · 결과물 ${fid} "${art?.title || ''}" 에 대해` : ''}\n${message}`;
  const comment = `devtrack comment ${task}${fid ? ` --artifact ${fid}` : ''} ${shellQuote(message)}`;
  return {
    // AI 에게 가는 글이라 한국어 그대로
    msg: fresh ? `${base}\n\n${FRESH_TRAILER} — 먼저 인계 메모를 최신으로 쓰고(devtrack note ${task} -, 특히 '결정 · 사용자 지시' · '주의할 점' · '남은 일') devtrack watch --fresh ${task} 로 기록한 뒤 메시지를 남겨 주세요 (실행기가 이전 대화를 이어 가지 않고 인계 메모부터 읽음).` : base,
    cmd: fresh ? `devtrack watch --fresh ${task} && ${comment}` : comment,
    title: `${task} 메시지${fid ? ` (${fid})` : ''}${fresh ? ' · 새 대화' : ''}`,
  };
}
let commentModal = null; // 열린 보내기 창의 메시지 (체크박스를 바꾸면 다시 만듦)

/** 보내기 창의 '새 대화로' 체크 → GitHub 이슈 단추 · 복사 칸의 글을 바꾼다 (파일 올리기 폴더는 그대로) */
function syncFreshPick(on) {
  if (!commentModal) return;
  const tx = commentTexts(commentModal, on);
  const root = $('#modal-root');
  $$('[data-action="gh-issue"]', root).forEach((b) => { b.dataset.body = tx.msg; b.dataset.title = tx.title; });
  for (const [role, text] of [['msg', tx.msg], ['cmd', tx.cmd]]) {
    const box = $(`.copy-block[data-role="${role}"]`, root);
    if (!box) continue;
    $('pre', box).textContent = text;
    $('button', box).dataset.copy = text;
  }
}

const aheadCount = (act) => act.ahead_count ?? act.ahead.length; // 이름은 앞의 몇 개만 적혀 있다

function commitBox(act) {
  const st = act.stat || {};
  const repo = repoLabel({ url: act.remote_url, path: act.repo });
  return html`<div class="commit-box">
    <div class="cb-head">${icon('git')} ${act.push ? L('승인하면 커밋 후 푸시') : L('승인하면 커밋')}
      ${act.branch ? html`<span class="badge">${icon('branch')}${act.branch}</span>` : ''}
      <span class="stat">${L('{n}개 파일', { n: st.files ?? '?' })} <span class="add">+${st.additions ?? 0}</span> <span class="del">−${st.deletions ?? 0}</span></span>
    </div>
    <div class="cb-msg">${act.message}</div>
    <dl class="kv">
      <dt>${L('저장소')}</dt><dd class="mono">${repo?.href ? html`<a href="${repo.href}" target="_blank" rel="noopener">${repo.text}</a>` : repo?.text || act.repo}</dd>
      ${act.remote_url ? html`<dt>${L('경로')}</dt><dd class="mono">${act.repo}</dd>` : ''}
      ${act.files?.length ? html`<dt>${L('대상 파일')}</dt><dd class="mono">${act.files.join(', ')}</dd>` : ''}
      ${act.excluded?.length ? html`<dt>${L('뺀 파일')}</dt><dd>${excludedText(act.excluded)}</dd>` : ''}
      ${act.ahead?.length ? html`<dt>${L('함께 푸시될 앞선 커밋')}</dt><dd>${act.ahead_unknown ? html`${L('원격 저장소의 상태를 몰라 모두 셌습니다 (이미 올라간 것도 있을 수 있음)')}<br>` : ''}${act.ahead.slice(0, 8).map((c, i) => html`${i ? ' · ' : ''}<span class="mono">${c.commit.slice(0, 8)}</span> ${c.subject}`)}${aheadCount(act) > 8 ? ` · ${L('외 {n}개', { n: (aheadCount(act) - 8).toLocaleString() })}` : ''}</dd>` : ''}
      ${act.merge?.length ? html`<dt>${L('합치는 커밋')}</dt><dd class="mono">${act.merge.map((c) => c.slice(0, 8)).join(' · ')}</dd>` : ''}
    </dl>
  </div>`;
}

/** diff · 커밋에서 뺀 파일(빌드 결과물 · 비밀이 든 것 같은 파일): 'build/ (CMake 빌드 폴더) 1,234개 · *.o (컴파일 결과물) 3개' */
function excludedText(list, limit = 6) {
  const parts = list.slice(0, limit).map((e) => `${e.path} (${L(e.reason)})${e.count > 1 ? ' ' + L('{n}개', { n: e.count.toLocaleString() }) : ''}`);
  if (list.length > limit) parts.push(L('외 {n}곳', { n: list.length - limit }));
  return parts.join(' · ');
}

/** 커밋 승인 요청에 붙은 리뷰 요약 (리뷰받기로 한 작업) */
function approvalReview(rv) {
  if (!rv) return '';
  const st = pick(REVIEW_STATE, rv.state, 'planned');
  const who = `${rv.reviewer}${rv.model || rv.effort ? ` (${specLabel(rv.model, rv.effort)})` : ''}`;
  if (rv.kind === 'doc') {
    const j = JOURNAL_VERDICT[rv.verdict];
    return html`<div class="ap-review tone-${j?.tone || st.tone}">${icon(j?.icon || st.icon)} <span>${j ? L('{who} 의 {n}차 심사: {v}', { who, n: rv.round, v: j.label }) : loopStateLabel(rv, st)}</span>${rv.task ? html` <a href="#/task/${rv.task}">${rv.task}</a>` : ''}</div>`;
  }
  const text = rv.skipped ? L('리뷰 없이 요청 (사용자가 리뷰를 건너뛰라고 함)')
    : rv.state === 'approved' ? L('{who} 의 {n}차 리뷰를 통과한 코드입니다', { who, n: rv.round })
      : rv.state === 'exhausted' ? L('{who} 의 리뷰를 {n}번 받았지만 아직 수정 필요 — 남은 항목 {ids}', { who, n: rv.round, ids: (rv.open || []).join(', ') || '-' })
        : st.label;
  return html`<div class="ap-review tone-${rv.skipped ? 'amber' : st.tone}">${icon(rv.skipped ? 'alert' : st.icon)} <span>${text}</span>${rv.task ? html` <a href="#/task/${rv.task}">${rv.task}</a>` : ''}</div>`;
}

// ---------------------------------------------------------------------- 코드 리뷰 검토 항목 (R1, R2…)
const safeHttp = (u) => (/^https?:\/\//i.test(String(u || '')) ? String(u) : null);

function sevBadge(sev) {
  const m = pick(FINDING_SEV, sev, 'minor');
  return html`<span class="badge tone-${m.tone}" title="${m.en} — ${m.hint}">${m.label}</span>`;
}

/** 검토 항목의 GitHub 위치 링크: PR URL + 리뷰한 커밋(head_sha) + 파일:줄 */
function findingHref(pr = {}, f) {
  if (safeHttp(f.url)) return f.url;
  const m = /^https:\/\/github\.com\/([^/]+\/[^/]+)\/pull\/\d+/.exec(pr.url || '');
  if (!m || !pr.head_sha || !f.file) return null;
  const [a, b] = String(f.line ?? '').split('-');
  const anchor = /^\d+$/.test(a || '') ? `#L${a}${/^\d+$/.test(b || '') ? `-L${b}` : ''}` : '';
  return `https://github.com/${m[1]}/blob/${encodeURIComponent(pr.head_sha)}/${String(f.file).split('/').map(encodeURIComponent).join('/')}${anchor}`;
}

/** 교차 리뷰: 누가 찾았나 (둘 다 · 한쪽만), 심각도가 달랐으면 각각, 상대의 판정과 근거 */
const foundBy = (f) => [...new Set((f.found || []).map((x) => x.by))];

function crossBadges(f) {
  const by = foundBy(f);
  if (!by.length) return '';
  return html`<span class="badge tone-${by.length > 1 ? 'violet' : 'gray'}">${by.length > 1 ? L('둘 다 찾음') : L('{who} 만', { who: by[0] })}</span>${f.split ? html`<span class="badge tone-red">${icon('alert')} ${L('의견 갈림')}</span>` : ''}`;
}

function crossLine(f) {
  const sevs = (f.found || []).filter((x) => x.severity);
  const differ = new Set(sevs.map((x) => x.severity)).size > 1;
  if (!differ && !(f.checks || []).length) return '';
  return html`<div class="f-cross">
    ${differ ? html`<div>${L('처음 매긴 중요도')}: ${sevs.map((x) => `${x.by} ${pick(FINDING_SEV, x.severity, 'minor').label}`).join(' · ')}</div>` : ''}
    ${(f.checks || []).map((c) => { const m = pick(CROSS_VERDICT, c.verdict, 'partial'); return html`<div><span class="badge tone-${m.tone}">${L('{who} 확인', { who: c.by })}: ${m.label}</span> ${c.note}</div>`; })}
  </div>`;
}

const crossedOut = (f) => f.status === 'dismissed' && !f.split && (f.checks || []).some((c) => c.verdict === 'wrong');

function crossSummary(rv) {
  const all = (rv.findings || []).filter((f) => foundBy(f).length);
  if (!all.length) return '';
  const names = [...new Set([...(rv.reviewers || []).map((r) => r.by), ...all.flatMap(foundBy)])];
  const kept = all.filter((f) => !crossedOut(f));
  const only = names.map((who) => [who, kept.filter((f) => foundBy(f).length === 1 && foundBy(f)[0] === who).length]);
  const split = kept.filter((f) => f.split).length;
  return html`<div class="sev-row"><span class="lbl">${L('교차 리뷰')}</span>
    ${(rv.reviewers || []).map((r) => html`<span class="badge" title="${r.model || ''}">${r.count != null ? L('{who} 지적 {n}개', { who: r.by, n: r.count }) : r.by}</span>`)}
    <span class="muted">→</span><span class="badge tone-violet">${L('둘 다 찾음')} ${kept.filter((f) => foundBy(f).length > 1).length}</span>
    ${only.map(([who, n]) => html`<span class="badge tone-gray">${L('{who} 만', { who })} ${n}</span>`)}
    ${split ? html`<span class="badge tone-red">${L('의견 갈림')} ${split}</span>` : ''}</div>`;
}

function findingItem(pr, f) {
  const loc = f.file ? `${f.file}${f.line ? `:${f.line}` : ''}` : '';
  const href = loc ? findingHref(pr, f) : null;
  return html`<li class="finding s-${f.status}">
    <span class="fid">${f.id}</span>
    <div class="f-body">
      <div class="f-head">${sevBadge(f.severity)}<span class="f-title">${f.title}</span>${crossBadges(f)}${f.status !== 'open' ? badge(FINDING_STATUS, f.status) : ''}</div>
      ${f.plain ? html`<div class="f-plain">${f.plain}</div>` : ''}
      ${crossLine(f)}
      <div class="f-meta">${loc ? (href ? html`<a class="mono" href="${href}" target="_blank" rel="noopener">${loc}</a>` : html`<span class="mono">${loc}</span>`) : ''}${f.category ? html`<span>${f.category}</span>` : ''}${f.confidence ? html`<span>${L('확신도')} ${CONFIDENCE[f.confidence] || f.confidence}</span>` : ''}${safeHttp(f.comment_url) ? html`<a href="${f.comment_url}" target="_blank" rel="noopener">${icon('message')} ${L('게시된 코멘트')}</a>` : ''}</div>
    </div>
  </li>`;
}

/** 남은(열린) 항목 수를 심각도별 칩으로 */
function sevChips(by = {}, { empty = '' } = {}) {
  const chips = Object.keys(FINDING_SEV).filter((k) => by[k]).map((k) => {
    const m = FINDING_SEV[k];
    return html`<span class="badge tone-${m.tone}" title="${m.hint}">${m.label} ${by[k]}</span>`;
  });
  return chips.length ? html`${chips}` : empty;
}

function prMeta(pr = {}) {
  const bits = [];
  if (pr.author) bits.push(html`<span>${icon('user')} ${pr.author}</span>`);
  if (pr.base || pr.head) bits.push(html`<span class="mono">${pr.base || '?'} ← ${pr.head || '?'}</span>`);
  if (pr.head_sha) bits.push(html`<span class="mono" title="${L('리뷰한 커밋')}">${icon('git')} ${String(pr.head_sha).slice(0, 8)}</span>`);
  if (pr.files != null || pr.additions != null) bits.push(html`<span>${L('{n}개 파일', { n: pr.files ?? '?' })} <span class="add">+${pr.additions ?? 0}</span> <span class="del">−${pr.deletions ?? 0}</span></span>`);
  if (pr.ci) bits.push(html`<span>CI ${pr.ci}</span>`);
  return bits.length ? html`<div class="pr-meta">${bits}</div>` : '';
}

function reviewPanel(t) {
  const rv = t.review;
  if (!rv) return '';
  const pr = rv.pr || {};
  const all = rv.findings || [];
  const open = all.filter((f) => f.status === 'open');
  const out = all.filter(crossedOut);
  const shown = all.filter((f) => !crossedOut(f));
  const by = {};
  open.forEach((f) => { by[f.severity] = (by[f.severity] || 0) + 1; });
  const v = rv.verdict ? pick(VERDICT, rv.verdict) : null;
  const prHref = safeHttp(pr.url);
  const prTitle = pr.number ? `PR #${pr.number}${pr.title ? ` · ${pr.title}` : ''}` : pr.title;
  const settled = all.length - open.length;
  return html`<section class="card review-sum">
    <div class="card-head"><h2>${icon('eye')} ${L('리뷰 결과 한눈에 보기')}</h2><span class="muted" style="font-size:12.5px">${ago(rv.updated_at)}</span></div>
    <div class="card-body">
      ${prTitle ? html`<div class="pr-title">${prHref ? html`<a href="${prHref}" target="_blank" rel="noopener">${prTitle} ${icon('external')}</a>` : prTitle}</div>` : ''}
      ${prMeta(pr)}
      ${v || rv.summary ? html`<div class="rv-verdict">
        ${v ? html`<div class="rv-v"><span class="badge tone-${v.tone}">${icon(v.icon)} ${L('리뷰 의견')}: ${v.label}</span></div>` : ''}
        ${rv.summary ? html`<div class="markdown-body compact">${raw(renderMarkdown(rv.summary))}</div>` : ''}
      </div>` : ''}
      <div class="sev-row"><span class="lbl">${L('남은 항목 {n}개', { n: open.length })}</span>${sevChips(by, { empty: html`<span class="badge tone-green">${icon('check')} ${L('모두 처리됨')}</span>` })}${settled ? html`<span class="muted">· ${L('처리됨')} ${settled}</span>` : ''}</div>
      ${crossSummary(rv)}
      ${shown.length ? html`<ul class="finding-list">${shown.map((f) => findingItem(pr, f))}</ul>` : ''}
      ${out.length ? html`<details class="f-out"><summary>${L('상대 AI 가 확인해 빠진 지적 {n}개', { n: out.length })}</summary><ul class="finding-list">${out.map((f) => findingItem(pr, f))}</ul></details>` : ''}
    </div>
  </section>`;
}

function choiceBox(t, ap) {
  const n = ap.choices.filter((c) => c.default).length;
  return html`<fieldset class="choice-box" data-choices="${t.id}/${ap.id}">
    <legend>${ap.choices_label || L('진행할 항목 선택')}</legend>
    <div class="choice-tools"><span class="muted" data-choice-count>${L('{n}/{total}개 선택', { n, total: ap.choices.length })}</span>
      <button type="button" class="btn btn-ghost btn-sm" data-action="choices" data-mode="all">${L('전체 선택')}</button>
      <button type="button" class="btn btn-ghost btn-sm" data-action="choices" data-mode="none">${L('모두 해제')}</button></div>
    ${ap.choices.map((c) => html`<label class="choice">
      <input type="checkbox" value="${c.id}" ${c.default ? raw('checked') : ''}>
      <span class="fid">${c.id}</span>
      <span class="c-body"><span class="c-head">${c.severity ? sevBadge(c.severity) : ''}<span class="c-label">${c.label}</span>${c.split ? html`<span class="badge tone-red">${L('의견 갈림')}</span>` : ''}</span>${c.plain ? html`<span class="c-plain" title="${c.plain}">${c.plain}</span>` : ''}</span>
    </label>`)}
  </fieldset>`;
}

function syncChoiceCount(box) {
  const all = $$('input[type="checkbox"]', box);
  const n = all.filter((i) => i.checked).length;
  const el = $('[data-choice-count]', box);
  if (el) el.textContent = L('{n}/{total}개 선택', { n, total: all.length });
}

function approvalCard(t, ap, { showTask = false, skip = [], open = true } = {}) {
  const kind = pick(APPROVAL_KIND, ap.kind, 'general');
  const st = pick(APPROVAL_STATUS, ap.status, 'pending');
  const linked = (ap.artifacts || []).filter((id) => !skip.includes(id))
    .map((id) => t.artifacts.find((a) => a.id === id)).filter(Boolean);
  return html`<article class="approval ${ap.status}" id="ap-${t.id}-${ap.id}">
    <header>
      <span class="ic tone-${st.tone}">${icon(kind.icon)}</span>
      <div class="hd">
        <div class="th-badges" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:5px"><span class="badge">${kind.label}</span>${badge(APPROVAL_STATUS, ap.status, { dot: true })}</div>
        <h3>${ap.title}</h3>
        <div class="meta"><span class="mono">${ap.id}</span>${showTask ? html`<a href="#/task/${t.id}">${t.id} · ${t.title}</a>` : ''}<span>${L('{who} 요청', { who: authorName(ap.author) })} · ${ago(ap.created_at)}</span></div>
      </div>
    </header>
    <div class="ap-body">
      ${ap.description ? html`<div class="ap-desc markdown-body compact">${raw(renderMarkdown(ap.description))}</div>` : ''}
      ${approvalReview(ap.review)}
      ${ap.action ? commitBox(ap.action) : ''}
      ${linked.length ? html`<div class="ap-linked">${linked.map((a, i) => html`
        <details data-key="ap:${t.id}:${ap.id}:${a.id}" ${open && ap.status === 'pending' && i === 0 ? raw('open') : ''}>
          <summary><span class="s-title">${icon(pick(ART_KIND, a.kind, 'file').icon)} ${a.title} <span class="muted">${pick(ART_KIND, a.kind, 'file').label}</span></span>
            <a class="btn btn-ghost btn-sm" href="#/artifact/${t.id}/${a.id}">${icon('external')} ${L('크게 보기')}</a>${icon('chev', 'chev')}</summary>
          <div data-av="${t.id}/${a.id}"></div>
        </details>`)}</div>` : ''}
    </div>
    ${ap.status === 'pending' ? decisionForm(t, ap) : decisionResult(ap, t.id)}
  </article>`;
}

function decisionForm(t, ap) {
  const btn = (d, cls, ic, label) => html`<button class="btn ${cls}" data-action="decide" data-task="${t.id}" data-ap="${ap.id}" data-decision="${d}">${icon(ic)} ${label}</button>`;
  return html`<div class="decision-form">
    ${ap.choices?.length ? choiceBox(t, ap) : ''}
    <textarea id="cm-${t.id}-${ap.id}" placeholder="${L('코멘트 (선택) — 수정 요청이라면 무엇을 고쳐야 하는지 적어주세요')}"></textarea>
    <div class="actions">
      ${btn('approve', 'btn-approve', 'check', ap.action ? L('승인 (커밋·푸시 진행)') : ap.choices?.length ? L('선택한 항목으로 진행') : L('승인'))}
      ${btn('changes', 'btn-changes', 'edit', L('수정 요청'))}
      ${btn('reject', 'btn-reject', 'x', L('거절'))}
      <span class="hint">${state.mode === 'live' ? L('결정은 즉시 저장되어 {ai}에게 전달됩니다', { ai: aiName(t) }) : L('정적 모드: {ai}에게 전달할 메시지가 표시됩니다', { ai: aiName(t) })}</span>
    </div>
  </div>`;
}

function decisionResult(ap, tid) {
  const st = pick(APPROVAL_STATUS, ap.status, 'pending');
  let applied = '';
  if (ap.applied) {
    const a = ap.applied;
    applied = html`<div class="applied">${icon('git')} ${L('커밋')} ${commitLink(ap.action?.remote_url, a.commit)} · ${a.pushed ? L('푸시 완료') : a.push_error ? html`<span class="del">${L('푸시 실패')}</span>` : L('푸시 안 함')} · ${ago(a.at)}${a.forced ? html` · <span class="del">${L('승인한 변경과 다른 내용이 커밋됨')}</span>${a.diff && tid ? html` <a href="#/artifact/${tid}/${a.diff}">${L('실제 변경 보기')}</a>` : ''}` : ''}</div>`;
  } else if (ap.status === 'approved' && ap.action) {
    applied = html`<div class="applied">${icon('clock')} ${L('에이전트가 커밋/푸시를 실행하기를 기다리는 중')}</div>`;
  }
  const label = (id) => ap.choices?.find((c) => c.id === id)?.label || id;
  const picked = ap.selected?.length ? html`<div class="picked">${L('선택')}: ${ap.selected.map((id) => html`<span class="fid" title="${label(id)}">${id}</span>`)}</div>` : '';
  return html`<div class="decision-result ${ap.status}">${icon(st.icon)}
    <div><b>${st.label}</b> · ${authorName(ap.decided_by)} · ${ago(ap.decided_at)}
      ${picked}${ap.comment ? html`<div class="comment">${ap.comment}</div>` : ''}${applied}</div>
  </div>`;
}

function staticBanner() {
  if (state.mode === 'live') return '';
  return html`<div class="alert alert-info">${icon('info')}<div class="alert-body"><b>${L('정적 모드 (읽기 전용)')}</b>
    <p>${LH('승인·피드백 버튼을 누르면 담당 AI(Claude · Codex 등) 세션에 붙여넣을 메시지가 표시됩니다. 웹에서 바로 저장하려면 <code>devtrack serve</code> 로 실행한 주소로 여세요.')}</p></div></div>`;
}

function attnApproval(n) {
  const k = pick(APPROVAL_KIND, n.kind, 'general');
  return html`<a class="attn-item" href="#/task/${n.task_id}/approvals">
    <span class="ic tone-amber">${icon(k.icon)}</span>
    <div class="body"><div class="title">${n.title}</div><div class="meta">${L('승인 요청§하나')} · ${k.label} · ${n.task_id} ${n.task_title} · ${ago(n.created_at)}</div></div>
    <span class="btn btn-sm">${L('확인')}</span></a>`;
}

function kpi(label, value, ic, tone, href, sub, attention = false) {
  return html`<a class="kpi ${attention ? 'attention' : ''}" href="${href}">
    <div class="kpi-label"><span class="ic tone-${tone}">${icon(ic)}</span>${label}</div>
    <div class="kpi-value">${value}</div><div class="kpi-sub">${sub}</div>
  </a>`;
}

// ====================================================================== 화면: 대시보드
// '확인이 필요한 항목' · '진행 중인 작업' · '최근 활동' 은 처음 DASH_SHOW 개(진행 중인 작업의 카드 보기는 DASH_CARDS 개 —
// 카드가 커서 2 · 3열에 맞게)만 보이고 나머지는 펼쳐서 본다. 펼친 상태는 다시 그려도 남고(state.dashMore) 페이지를 새로 열면 접힌다.
// 최근 활동은 작업마다 마지막 활동 하나(index.json 의 last_activity — 실행 요약 · 인계 메모 저장 · 결과물 묶음은 건너뛴 것)를
// 처음 DASH_FEED 개 — 한 작업의 기록이 목록을 채우지 않게. 모든 기록은 '전체 보기'(#/activity)
const DASH_SHOW = 10;
const DASH_CARDS = 6;
const DASH_FEED = 15;
const DASH_DED = 12; // 켜진 전용 대화 (좁은 화면이 아니면 2 · 3열)
// 진행 중인 작업 보기 방식: 카드(grid) 또는 목록(list). 보는 사람의 브라우저에 기억한다
const dashView = () => (LS.get('dashView', 'grid') === 'list' ? 'list' : 'grid');

/** 앞의 show 개 + 펼치기 단추. max 를 주면 펼쳐도 그만큼까지. solo: 카드 밖에 따로 놓는 단추 (카드 격자 아래) */
function foldList(key, items, { max = items.length, show = DASH_SHOW, solo = false } = {}) {
  const all = Math.min(items.length, max);
  if (all <= show) return { shown: items.slice(0, all), toggle: '' };
  const open = state.dashMore.has(key);
  const toggle = html`<button type="button" class="more-toggle ${solo ? 'solo' : ''}" data-action="dash-more" data-key="${key}" aria-expanded="${open ? 'true' : 'false'}">
    ${open ? L('접기') : L('{n}개 더 보기', { n: all - show })}${icon('chev')}</button>`;
  return { shown: items.slice(0, open ? all : show), toggle };
}

function viewDashboard() {
  const idx = state.index;
  if (!idx.tasks.length) return viewWelcome();
  const tasks = idx.tasks;
  const c = idx.counts || {};
  const active = tasks.filter((t) => ACTIVE.includes(t.status));
  const openIssues = tasks.reduce((s, t) => s + (t.open_issues || 0), 0);
  const pend = idx.notifications;

  const attention = [
    ...pend.map(attnApproval),
    ...tasks.filter((t) => t.status === 'blocked').map((t) => html`<a class="attn-item" href="#/task/${t.id}/issues">
      <span class="ic tone-red">${icon('slash')}</span>
      <div class="body"><div class="title">${t.title}</div><div class="meta">${L('작업이 막혔습니다')} · ${t.id} · ${t.current_step || t.last_log?.message || ''}</div></div>
      <span class="go">${icon('chev')}</span></a>`),
    ...tasks.filter((t) => t.status !== 'blocked' && t.max_severity >= 2 && ACTIVE.includes(t.status)).map((t) => html`<a class="attn-item" href="#/task/${t.id}/issues">
      <span class="ic tone-orange">${icon('alert')}</span>
      <div class="body"><div class="title">${t.title}</div><div class="meta">${L('심각도 높은 문제 {n}건', { n: t.open_issues })} · ${t.id}</div></div>
      <span class="go">${icon('chev')}</span></a>`),
    ...tasks.filter((t) => t.status === 'queued').map((t) => {
      const ls = listenersFor(t);
      const fresh = ls && ls.filter((l) => !(l.seen_tasks || []).includes(seenKey(t)));
      const wait = !ls ? '' : fresh.length ? ` · ${L('{ai} 대기 중', { ai: aiName(t) })}`
        : dedicatedInfo(t) && !ls.length ? ` · ${dedicatedInfo(t).bound ? L('전용 대화가 기다리지 않음') : L('맡을 전용 대화 없음')}`
          : ` · ${L('기다리는 {ai} 없음', { ai: aiName(t) })}`;
      return html`<a class="attn-item" href="#/task/${t.id}">
      <span class="ic tone-${ls && !fresh.length ? 'amber' : 'gray'}">${icon('inbox')}</span>
      <div class="body"><div class="title">${t.title}</div><div class="meta">${L('에이전트가 아직 시작하지 않은 지시')} · ${t.id} · ${ago(t.created_at)}${wait}</div></div>
      <span class="go">${icon('chev')}</span></a>`;
    }),
  ];
  const working = active.filter((t) => t.status !== 'queued');
  const recentDone = tasks.filter((t) => t.status === 'done').slice(0, 3);
  const attn = foldList('attn', attention);
  const lastActs = tasks.map((t) => { const e = t.last_activity || t.last_log; return e && { ...e, task_id: t.id, task_title: t.title }; })
    .filter(Boolean).sort((a, b) => tsNum(b.ts) - tsNum(a.ts) || b.task_id.localeCompare(a.task_id)); // 같은 초면 나중 작업 먼저
  const feed = foldList('feed', lastActs, { show: DASH_FEED });
  const asList = dashView() === 'list';
  const work = foldList('work', working, asList ? {} : { show: DASH_CARDS, solo: true });

  return html`
    <div class="page-head">
      <div><h1>${L('대시보드')}</h1><p class="sub">${L('AI 에이전트가 진행 중인 작업과 확인이 필요한 항목')}</p></div>
      <a class="btn btn-primary" href="#/new">${icon('plus')} ${L('새 작업 지시')}</a>
    </div>
    ${livePanel()}
    <div class="kpis">
      ${kpi(L('진행 중'), working.length, 'play', 'blue', '#/tasks?status=active', `${L('대기')} ${c.queued || 0} · ${L('막힘')} ${c.blocked || 0}`)}
      ${kpi(L('승인 대기'), pend.length, 'bell', 'amber', '#/approvals', pend.length ? L('확인이 필요합니다') : L('대기 중인 요청 없음'), pend.length > 0)}
      ${kpi(L('열린 문제'), openIssues, 'alert', 'red', '#/tasks?filter=issues', L('{n}개 작업', { n: tasks.filter((t) => t.open_issues).length }))}
      ${kpi(L('완료'), c.done || 0, 'check-circle', 'green', '#/tasks?status=done', L('전체 작업 {n}', { n: tasks.length }))}
    </div>
    <div class="dash-grid">
      <div>
        <section class="card">
          <div class="card-head"><h2>${icon('bell')} ${L('확인이 필요한 항목')}</h2>${pend.length ? html`<a href="#/approvals">${L('승인 요청 전체')}</a>` : ''}</div>
          ${attention.length ? html`<div class="attn-list">${attn.shown}</div>${attn.toggle}` : html`<div class="empty">${icon('check-circle')}<p>${L('지금 확인할 항목이 없습니다')}</p></div>`}
        </section>
        <section class="section">
          <div class="section-head">
            <h2 class="section-title">${L('진행 중인 작업')} <span class="muted">${working.length}</span></h2>
            ${working.length ? viewToggle(dashView(), 'dash-view') : ''}
          </div>
          ${!working.length ? html`<div class="card empty">${L('진행 중인 작업이 없습니다')}</div>`
            : asList ? html`<div class="card task-list">${work.shown.map(taskRow)}${work.toggle}</div>`
              : html`<div class="task-grid">${work.shown.map(taskCard)}</div>${work.toggle}`}
        </section>
        ${recentDone.length ? html`<section class="section">
          <h2 class="section-title">${L('최근 완료')} <span class="muted"><a href="#/tasks?status=done">${L('전체 보기')}</a></span></h2>
          <div class="task-grid">${recentDone.map(taskCard)}</div>
        </section>` : ''}
      </div>
      <section class="card">
        <div class="card-head"><h2>${icon('activity')} ${L('최근 활동')}</h2><a href="#/activity">${L('전체 보기')}</a></div>
        <ul class="feed">${feed.shown.map(feedItem)}</ul>${feed.toggle}
      </section>
    </div>`;
}

function viewWelcome() {
  return html`
    <div class="page-head"><div><h1>${L('대시보드')}</h1><p class="sub">${L('AI 에이전트의 작업 진행 현황')}</p></div>
      <a class="btn btn-primary" href="#/new">${icon('plus')} ${L('새 작업 지시')}</a></div>
    <section class="card welcome">
      <h2>${L('아직 기록된 작업이 없습니다')}</h2>
      <p class="muted">${L('Claude · Codex 같은 AI 에게 일을 맡기면, 무엇을 하고 있는지 · 문제 · 결과물 · 승인 요청이 이 화면에 실시간으로 표시됩니다.')}</p>
      <ol>
        <li>${LH('<b>처음 한 번:</b> AI 가 DevTrack 에 기록하도록 설정합니다 — <a href="#/guide/s5">사용 방법 5단계</a> (Codex 는 <a href="#/guide/s11">11단계</a>)')}</li>
        <li>${LH('<b>작업 맡기기:</b> AI 채팅으로 지시하거나, <a href="#/new">새 작업 지시</a> 로 웹에서 지시합니다 — <a href="#/guide/s6">6단계</a>')}</li>
        <li>${LH('<b>확인 · 승인:</b> 진행 상황을 보고, 승인 요청에 승인 / 수정 요청 / 거절로 답합니다 — <a href="#/guide/s8">8단계</a>')}</li>
      </ol>
      <div class="welcome-actions">
        <a class="btn btn-primary" href="#/guide">${icon('book')} ${L('사용 방법 보기 (처음부터 따라 하기)')}</a>
        <a class="btn" href="#/new">${icon('plus')} ${L('새 작업 지시')}</a>
      </div>
    </section>`;
}

// ====================================================================== 화면: 사용 방법
async function loadGuide(file) {
  if (state.guides[file] == null) {
    const r = await fetch(file, { cache: 'no-cache' });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    state.guides[file] = await r.text();
  }
  return state.guides[file];
}

async function viewGuide({ rest }) {
  // 영어 화면이면 영어판(guide.en.md). 없거나 못 읽으면 한국어판으로
  let file = getLang() === 'en' ? 'guide.en.md' : 'guide.md';
  let text;
  try {
    text = await loadGuide(file);
  } catch (e) {
    if (file !== 'guide.md') {
      try { file = 'guide.md'; text = await loadGuide(file); } catch { /* 아래에서 오류 표시 */ }
    }
    if (text == null) {
      return html`<div class="page-head"><div><h1>${L('사용 방법')}</h1></div></div>
        <div class="card empty">${icon('alert')}<p>${L('사용 방법 문서(guide.md)를 불러오지 못했습니다')} — ${e.message}</p></div>`;
    }
  }
  const body = text.replace(/^# [^\n]*\n/, ''); // 문서 제목은 페이지 제목으로
  const modeNote = state.mode === 'live'
    ? html`<div class="alert alert-ok">${icon('check-circle')}<div class="alert-body"><b>${L('지금 이 화면은 실시간 · 로컬 서버 모드입니다.')}</b>
        <p>${L('웹에서 누른 승인 · 메시지 · 새 작업 지시가 바로 저장됩니다. 대시보드가 이미 실행 중이니(1 · 2 · 4단계 완료), 3단계(PATH)와 5단계부터 확인하세요.')}</p></div></div>`
    : html`<div class="alert alert-info">${icon('info')}<div class="alert-body"><b>${L('지금 이 화면은 정적 · 읽기 전용 모드입니다.')}</b>
        <p>${L('버튼을 누르면 담당 AI 에게 보낼 메시지가 만들어집니다 (10단계 참고).')}</p></div></div>`;
  return html`
    <div class="page-head"><div><h1>${L('사용 방법')}</h1><p class="sub">${L('처음 쓰는 분을 위한 단계별 안내 — 위에서부터 차례로 따라 하세요')}</p></div>
      <a class="btn" href="${file}" target="_blank" rel="noopener">${icon('file-text')} ${L('원문 (Markdown)')}</a></div>
    <div class="guide-layout">
      <details class="card guide-toc" open><summary>${L('목차')}</summary><div class="toc-list"></div></details>
      <div style="min-width:0">
        ${modeNote}
        <article class="card guide-body markdown-body" data-target="${rest[0] || ''}">${raw(renderMarkdown(body))}</article>
      </div>
    </div>`;
}

function guideHeadingId(text, used) {
  const t = text.trim();
  const m = /^(\d+(?:-\d+)*)\./.exec(t);
  let id = m ? `s${m[1]}` : `s-${t.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '-').replace(/^-+|-+$/g, '')}`;
  while (used.has(id)) id += '_';
  used.add(id);
  return id;
}

/** 렌더된 사용 방법 문서에 목차 · 명령 복사 버튼 · 외부 링크 처리를 붙인다 */
function setupGuide(body, toc) {
  const used = new Set();
  const items = $$('h2, h3', body).map((h) => {
    h.id = guideHeadingId(h.textContent, used);
    return { id: h.id, text: h.textContent.trim(), level: h.tagName === 'H2' ? 2 : 3 };
  });
  const list = $('.toc-list', toc);
  list.innerHTML = String(html`${items.map((it) => html`<a class="toc-l${it.level}" href="#/guide/${it.id}" data-toc="${it.id}">${it.text}</a>`)}`);
  if (window.matchMedia('(max-width: 900px)').matches) toc.open = false;
  $$('pre', body).forEach((pre) => {
    if (pre.querySelector('code.language-text')) return; // 그림 · 흐름도는 복사 버튼 없이
    const wrap = document.createElement('div');
    wrap.className = 'code-wrap';
    pre.replaceWith(wrap);
    wrap.appendChild(pre);
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'btn btn-sm code-copy';
    b.dataset.action = 'copy';
    b.dataset.copy = pre.textContent.replace(/\n+$/, '');
    b.innerHTML = `${icon('copy')} ${L('복사')}`;
    wrap.appendChild(b);
  });
  $$('a[href^="http"]', body).forEach((a) => { a.target = '_blank'; a.rel = 'noopener'; });
  const target = body.dataset.target && document.getElementById(body.dataset.target);
  // render() 가 끝에 스크롤을 맨 위로 돌리므로 그 다음 프레임에 이동
  if (target) requestAnimationFrame(() => { target.scrollIntoView({ block: 'start' }); syncGuideToc(); });
  syncGuideToc();
}

function syncGuideToc() {
  const toc = $('.guide-toc');
  if (!toc) return;
  const heads = $$('.guide-body h2, .guide-body h3');
  let cur = heads[0];
  for (const h of heads) { if (h.getBoundingClientRect().top < 120) cur = h; else break; }
  $$('[data-toc]', toc).forEach((a) => a.classList.toggle('active', a.dataset.toc === cur?.id));
}

// ====================================================================== 화면: 작업 목록
function tasksHref(q) {
  const p = new URLSearchParams(Object.entries(q).filter(([, v]) => v && v !== 'all'));
  const s = p.toString();
  return `#/tasks${s ? '?' + s : ''}`;
}

function viewTasks({ q }) {
  const idx = state.index;
  const status = q.status || 'all';
  const type = q.type || 'all';
  let tasks = idx.tasks;
  if (status === 'active') tasks = tasks.filter((t) => ACTIVE.includes(t.status));
  else if (status !== 'all') tasks = tasks.filter((t) => t.status === status);
  if (type !== 'all') tasks = tasks.filter((t) => t.type === type);
  if (q.filter === 'issues') tasks = tasks.filter((t) => t.open_issues > 0);
  const count = (fn) => idx.tasks.filter(fn).length;
  const chip = (key, label, n) => html`<a class="chip ${status === key ? 'active' : ''}" href="${tasksHref({ ...q, status: key })}">${label}${n != null ? html` <span class="n">${n}</span>` : ''}</a>`;
  return html`
    <div class="page-head">
      <div><h1>${L('작업')}</h1><p class="sub">${L('지시된 모든 작업과 진행 상태')}</p></div>
      <a class="btn btn-primary" href="#/new">${icon('plus')} ${L('새 작업 지시')}</a>
    </div>
    <div class="filter-bar">
      <div class="chips">
        ${chip('all', L('전체'), idx.tasks.length)}
        ${chip('active', L('활성'), count((t) => ACTIVE.includes(t.status)))}
        ${['in_progress', 'awaiting_approval', 'changes_requested', 'blocked', 'queued', 'done', 'cancelled'].map((s) => chip(s, STATUS[s].label, count((t) => t.status === s)))}
      </div>
    </div>
    <div class="toolbar">
      <label class="search"><span class="sr-only">${L('검색')}</span>${icon('search')}<input id="task-search" type="search" placeholder="${L('제목, ID, 담당 AI 검색')}"></label>
      <select data-change="type-filter" style="width:auto" aria-label="${L('유형')}">
        <option value="all">${L('모든 유형')}</option>
        ${Object.entries(TYPES).map(([k, v]) => html`<option value="${k}" ${type === k ? raw('selected') : ''}>${v.label}</option>`)}
      </select>
      ${q.filter === 'issues' ? html`<a class="chip active" href="${tasksHref({ ...q, filter: '' })}">${L('열린 문제 있음')} ${icon('x')}</a>` : ''}
    </div>
    ${tasks.length ? html`<div class="table-wrap"><table class="data">
      <thead><tr><th>${L('작업')}</th><th>${L('유형')}</th><th>${L('상태')}</th><th>${L('진행률')}</th><th>${L('담당 AI')}</th><th>${L('확인 필요')}</th><th>${L('업데이트')}</th></tr></thead>
      <tbody>${tasks.map((t) => html`<tr data-href="#/task/${t.id}" data-search="${[t.id, t.title, agentLabel(t), TYPES[t.type]?.label, t.current_step, (t.tags || []).join(' ')].filter(Boolean).join(' ').toLowerCase()}">
        <td><div class="t-title"><a href="#/task/${t.id}"><span class="muted mono" style="font-weight:500;margin-right:6px">${t.id}</span>${t.title}</a></div><div class="t-step">${taskNow(t).text}</div></td>
        <td class="t-type">${typeBadge(t.type)}</td>
        <td>${statusBadge(t.status)}</td>
        <td><div class="t-prog">${progressBar(t)}<span>${t.progress || 0}%</span></div></td>
        <td class="nowrap t-agent">${agentLabel(t)}</td>
        <td class="nowrap">${t.pending_approvals ? html`<span class="flag amber" style="font-weight:600">${icon('bell')} ${L('승인§개수')} ${t.pending_approvals}</span> ` : ''}${t.open_issues ? html`<span class="flag ${t.max_severity >= 2 ? 'red' : 'orange'}" style="font-weight:600">${icon('alert')} ${L('문제')} ${t.open_issues}</span>` : ''}${!t.pending_approvals && !t.open_issues ? html`<span class="muted">—</span>` : ''}</td>
        <td class="nowrap muted">${ago(t.updated_at)}</td>
      </tr>`)}</tbody></table></div>
      <div id="no-match" class="empty" hidden>${L('검색 결과가 없습니다')}</div>`
    : html`<div class="card empty">${icon('inbox')}<p>${L('조건에 맞는 작업이 없습니다')}</p></div>`}`;
}

function filterTasks() {
  const q = state.taskSearch.trim().toLowerCase();
  let shown = 0;
  $$('tr[data-search]').forEach((tr) => {
    const ok = !q || tr.dataset.search.includes(q);
    tr.hidden = !ok;
    if (ok) shown++;
  });
  const nm = $('#no-match');
  if (nm) nm.hidden = shown > 0;
}

// ====================================================================== 화면: 작업 상세
function nowCard(t) {
  const lastMsg = [...(t.log || [])].reverse().find((e) => e.kind !== 'user')?.message || '';
  const cfg = {
    in_progress: { label: L('지금 하는 일'), pulse: true },
    awaiting_approval: { label: L('사용자 승인 대기 중'), pulse: false },
    changes_requested: { label: L('수정 요청 반영 대기'), pulse: false },
    blocked: { label: L('막힘 — 확인 필요'), pulse: false },
    queued: { label: L('에이전트가 아직 시작하지 않음'), pulse: false },
    done: { label: L('완료'), pulse: false },
    cancelled: { label: L('취소됨'), pulse: false },
  }[t.status] || { label: L('현재 상태') };
  const pending = (t.approvals || []).filter((a) => a.status === 'pending');
  let text = t.status === 'done' ? (lastMsg || L('작업이 완료되었습니다')) : (t.current_step || lastMsg || '—');
  if (t.status === 'awaiting_approval' && pending.length) text = pending[0].title + (pending.length > 1 ? L(' 외 {n}건', { n: pending.length - 1 }) : '');
  const plan = t.plan || [];
  return html`<section class="card now-card">
    <div><div class="now-label">${cfg.pulse ? raw('<span class="pulse"></span>') : icon(STATUS[t.status]?.icon || 'circle')} ${cfg.label}</div><div class="now-text">${text}</div></div>
    <div class="now-prog"><div class="row"><span>${plan.length ? L('계획 {d}/{n}단계', { d: plan.filter((p) => p.done).length, n: plan.length }) : L('진행률')}</span><b>${t.progress || 0}%</b></div>${progressBar(t, true)}</div>
  </section>`;
}

/** 작업 머리말의 담당 AI 표시 (전용 대화면 함께) — 끝나지 않은 작업은 눌러서 담당 AI · 전용 대화를 바꾼다 */
function agentChip(t) {
  const d = dedicatedInfo(t);
  const inner = html`${icon('cpu')} ${agentLabel(t)}${d ? html`<span class="th-dedicated ${d.bound ? 'bound' : ''}" title="${d.title}">${icon('lock')} ${d.label}</span>` : ''}${t.orchestrate ? html`<span class="th-dedicated bound" title="${L('담당 AI 가 감독이 되어 일을 나눠 맡기고 합칩니다')}">${icon('branch')} ${L('감독 모드')}</span>` : ''}`;
  if (!ACTIVE.includes(t.status)) return html`<span title="${L('담당 AI')}">${inner}</span>`;
  return html`<button type="button" class="th-model set" data-action="task-agent" data-task="${t.id}" title="${L('담당 AI · 전용 대화')}">${inner}<span class="th-model-edit">${L('변경§버튼')}</span></button>`;
}

/** 작업 머리말의 모델 표시 — 진행 중인 작업은 눌러서 바꾼다 */
function modelChip(t) {
  const spec = specLabel(t.model, t.effort);
  if (!ACTIVE.includes(t.status)) return spec ? html`<span title="${L('모델 · 추론 강도')}">${icon('sliders')} ${spec}</span>` : '';
  return html`<button type="button" class="th-model ${spec ? 'set' : ''}" data-action="task-model" data-task="${t.id}" title="${L('이 작업을 처리할 AI 모델 · 추론 강도')}">${icon('sliders')} ${spec || L('모델 지정 안 함')}<span class="th-model-edit">${L('변경§버튼')}</span></button>`;
}

async function viewTask({ rest }) {
  const [id, tabArg] = rest;
  const t = await loadTask(id);
  const pend = t.approvals.filter((a) => a.status === 'pending');
  const openIssues = t.issues.filter((i) => i.status === 'open');
  const tab = tabArg || 'overview';
  const repo = repoLabel(t.repo);
  const tabs = [
    ['overview', L('개요')],
    ['log', L('진행 기록'), t.log.length],
    ['issues', L('문제점'), openIssues.length || null, openIssues.length > 0],
    ['artifacts', L('결과물'), topArts(t.artifacts).length],
    ...(t.builds?.length ? [['builds', L('빌드§탭'), t.builds.length, t.builds[t.builds.length - 1].status !== 'ok']] : []),
    ['approvals', L('승인§탭'), pend.length || t.approvals.length || null, pend.length > 0],
  ];
  let body;
  switch (tab) {
    case 'log': body = taskLog(t); break;
    case 'builds': body = html`<div class="card">${[...(t.builds || [])].reverse().map((b) => buildRow(t, b))}</div>`; break;
    case 'issues': body = taskIssues(t); break;
    case 'artifacts': body = taskArtifacts(t); break;
    case 'approvals': body = taskApprovals(t); break;
    default: body = taskOverview(t, openIssues);
  }
  const sec = SECTION_OF_TYPE[t.type] || 'tasks';
  const links = linksOf(t.id);
  return html`
    <div class="crumbs"><a href="${sectionHref(t)}">${SECTION_LABEL[sec]}</a><span>/</span><span class="mono">${t.id}</span></div>
    <div class="task-head"><div style="min-width:0;flex:1">
      <div class="th-badges">${typeBadge(t.type)}${statusBadge(t.status)}${runsBadge(t)}${t.priority === 'high' ? html`<span class="badge tone-red">${L('우선순위 높음')}</span>` : ''}${(t.tags || []).map((g) => html`<span class="badge">#${g}</span>`)}</div>
      <h1><span class="th-id">${t.id}</span>${t.title}</h1>
      <div class="th-meta">
        ${agentChip(t)}
        ${modelChip(t)}
        ${repo ? html`<span>${icon('folder')} ${repo.href ? html`<a href="${repo.href}" target="_blank" rel="noopener">${repo.text}</a>` : repo.text}</span>` : ''}
        ${t.repo?.branch ? html`<span>${icon('branch')} ${t.repo.branch}</span>` : ''}
        <span>${icon('clock')} ${L('시작')} ${fmtAbs(t.created_at)}</span>
        <span>${L('업데이트')} ${ago(t.updated_at)}</span>
      </div>
      ${links.length ? html`<div class="th-links">${icon('link')} ${L('관련 작업')} ${links.map((l) => html`<a class="link-chip" href="#/task/${l.id}"><span class="sdot tone-${pick(STATUS, l.status, 'queued').tone}"></span>${l.id} · ${pick(TYPES, l.type).label} · ${l.title}</a>`)}</div>` : ''}
    </div>
    <div class="th-actions">
      ${ACTIVE.includes(t.status) ? html`<button class="btn btn-sm" data-action="task-complete" data-task="${t.id}" title="${L('끝나지 않았어도 이 작업을 완료로 넘깁니다')}">${icon('check-circle')} ${L('완료로 처리')}</button>
        <button class="btn btn-sm" data-action="task-cancel" data-task="${t.id}">${icon('x-circle')} ${L('작업 취소')}</button>` : ''}
      ${t.status === 'cancelled' ? html`<button class="btn btn-sm" data-action="task-resume" data-task="${t.id}" title="${L('취소한 작업을 다시 시작합니다 — AI 가 지난 기록에 이어서 합니다')}">${icon('play')} ${L('작업 재개')}</button>` : ''}
      <button class="btn btn-sm btn-ghost btn-danger-ghost" data-action="task-delete" data-task="${t.id}">${icon('trash')} ${L('삭제')}</button>
    </div></div>
    ${t.status === 'done' && t.completed?.by_user ? html`<div class="alert alert-ok">${icon('check-circle')}<div class="alert-body"><b>${L('사용자가 완료로 처리한 작업입니다')}</b> · ${authorName(t.completed.by)} · ${ago(t.completed.at)}${t.completed.was && STATUS[t.completed.was] ? ` · ${L('처리 전 상태')}: ${STATUS[t.completed.was].label}` : ''}${t.completed.note ? html`<p>${L('메모')}: ${t.completed.note}</p>` : ''}</div></div>` : ''}
    ${t.status === 'queued' && t.resumed ? html`<div class="alert alert-info">${icon('play')}<div class="alert-body"><b>${L('취소했다가 재개한 작업입니다')}</b> · ${authorName(t.resumed.by)} · ${ago(t.resumed.at)}${t.resumed.note ? html`<p>${L('메모')}: ${t.resumed.note}</p>` : ''}<p>${L('담당 AI 가 받으면 지난 기록 · 결과물 · 인계 메모를 보고 이어서 합니다.')}</p></div></div>` : ''}
    ${t.status === 'cancelled' && t.cancelled ? html`<div class="alert alert-gray">${icon('slash')}<div class="alert-body"><b>${L('취소된 작업입니다')}</b> · ${authorName(t.cancelled.by)} · ${ago(t.cancelled.at)}${t.cancelled.reason ? html`<p>${L('사유')}: ${t.cancelled.reason}</p>` : ''}</div></div>` : ''}
    ${pend.length && tab !== 'approvals' ? html`<div class="alert alert-amber">${icon('bell')}<div class="alert-body"><b>${L('승인이 필요한 항목 {n}건', { n: pend.length })}</b><p>${pend.map((a) => a.title).join(' · ')}</p></div><a class="btn btn-sm" href="#/task/${t.id}/approvals">${L('확인하기')}</a></div>` : ''}
    ${t.status === 'queued' ? waitingBox(t) : ''}
    ${nowCard(t)}
    <nav class="tabs">${tabs.map(([k, label, n, hot]) => html`<a class="${tab === k ? 'active' : ''}" href="#/task/${t.id}${k === 'overview' ? '' : '/' + k}">${label}${n != null ? html`<span class="n ${hot ? 'hot' : ''}">${n}</span>` : ''}</a>`)}</nav>
    ${body}`;
}

// ---------------------------------------------------------------------- AI 끼리 리뷰 반복
/** 논문 · 문서 심사의 판정 (store.JOURNAL_VERDICT_LABEL) */
const JOURNAL_VERDICT = translated({
  ready: { label: '게재 가능', tone: 'green', icon: 'check' },
  minor_revision: { label: '소폭 수정', tone: 'amber', icon: 'edit' },
  major_revision: { label: '대폭 수정', tone: 'orange', icon: 'edit' },
  rework: { label: '게재 불가', tone: 'red', icon: 'x' },
});
const verdictBadge = (v, doc = false) => {
  const j = JOURNAL_VERDICT[v];
  if (j) return html`<span class="badge tone-${j.tone}">${icon(j.icon)} ${j.label}</span>`;
  return v === 'approve' ? html`<span class="badge tone-green">${icon('check')} ${L('통과')}</span>`
    : v === 'request_changes' ? html`<span class="badge tone-amber">${icon('edit')} ${L('수정 필요§리뷰')}</span>`
      : html`<span class="badge tone-blue">${icon('eye')} ${doc ? L('심사 중') : L('리뷰 중')}</span>`;
};
/** 리뷰 반복의 상태 이름 — 논문 심사는 '심사' 로 */
function loopStateLabel(loop, st) {
  if (loop.kind !== 'doc') return st.label;
  return { planned: L('심사 전'), reviewing: L('심사 중'), exhausted: L('심사 횟수 다 씀') }[loop.state] || st.label;
}

/** 심사 차례의 결과물: 원고 · 원문 · 지난 심사 이후 바뀐 부분 · 답변서 */
function docRoundLinks(h) {
  const links = [[h.file, L('원고')], [h.manuscript, L('원문')], [h.since, L('지난 심사 이후')], [h.response, L('답변서')]]
    .filter(([id]) => id);
  return links.map(([id, label], i) => html`${i ? ' · ' : ''}<a href="#/artifact/${h.task}/${id}">${label}</a>`);
}

/** 개발 작업: 누가 리뷰하는지, 차례마다 결과, 지금 누구 차례인지 */
function reviewLoopPanel(t) {
  const loop = t.review_loop;
  if (!loop?.reviewer) return '';
  const st = pick(REVIEW_STATE, loop.state, 'planned');
  const hist = loop.history || [];
  const used = hist.length - (loop.cycle_start || 0);
  const spec = specLabel(loop.model, loop.effort);
  const dev = aiName(t);
  const doc = loop.kind === 'doc';
  const next = doc ? ({
    planned: L('원고를 다 쓰면 {dev} 가 {who} 에게 심사를 요청합니다.', { dev, who: loop.reviewer }),
    reviewing: L('{who} 가 심사하는 중입니다. {who} 가 켜져 있어야 이어집니다 (실행기 devtrack watch 또는 대기 모드).', { who: loop.reviewer }),
    changes: L('{dev} 가 원고를 고치고 답변서(response to reviewers)를 써서 다시 심사를 요청합니다.', { dev }),
    approved: L('게재 가능 판정을 받았습니다. {dev} 가 결과를 알려 드립니다.', { dev }),
    exhausted: L('심사를 정한 횟수만큼 받았지만 아직 수정이 필요합니다. {dev} 가 남은 지적과 함께 결정을 요청합니다.', { dev }),
    rejected: L('게재 불가 판정입니다. {dev} 가 다음에 어떻게 할지 결정을 요청합니다.', { dev }),
  }[loop.state] || '') : {
    planned: L('개발이 끝나면 {dev} 가 {who} 에게 리뷰를 요청합니다.', { dev, who: loop.reviewer }),
    reviewing: L('{who} 가 리뷰하는 중입니다. {who} 가 켜져 있어야 이어집니다 (실행기 devtrack watch 또는 대기 모드).', { who: loop.reviewer }),
    changes: L('{dev} 가 지적을 고친 뒤 다시 리뷰를 요청합니다.', { dev }),
    approved: L('리뷰를 통과했습니다. {dev} 가 커밋 승인을 요청합니다 — 커밋 · 푸시는 승인해야만 진행됩니다.', { dev }),
    exhausted: L('리뷰를 정한 횟수만큼 받았지만 아직 수정이 필요합니다. {dev} 가 남은 지적과 함께 결정을 요청합니다.', { dev }),
  }[loop.state] || '';
  return html`<section class="card review-loop">
    <div class="card-head"><h2>${icon('eye')} ${doc ? L('AI 심사') : L('AI 리뷰')}</h2><span class="badge tone-${st.tone}">${icon(st.icon)} ${loopStateLabel(loop, st)}</span></div>
    <div class="card-body">
      <div class="rl-who">${doc ? L('심사위원') : L('리뷰어')} <b>${loop.reviewer}</b>${spec ? html` <span class="muted">· ${spec}</span>` : ''} · ${L('최대 {n}번', { n: loop.rounds })}${hist.length ? html` · ${L('{n}번 받음', { n: used })}` : ''}${loop.task ? html` · <a href="#/task/${loop.task}">${doc ? L('심사 작업') : L('리뷰 작업')} ${loop.task}</a>` : ''}</div>
      ${doc ? html`<div class="rl-doc muted">${icon('file-text')} ${loop.doc || L('원고 파일은 심사를 요청할 때 정합니다')}${loop.venue ? html` · ${L('투고처')} <b>${loop.venue}</b>` : ''}${loop.record ? html` · <a href="#/artifact/${t.id}/${loop.record}">${L('심사 · 답변 기록')}</a>` : ''}</div>` : ''}
      ${hist.length ? html`<ol class="rl-rounds">${hist.map((h) => html`<li>
        <span class="rl-n">${L('{n}차', { n: h.round })}</span>${verdictBadge(h.verdict, doc)}
        ${doc ? (h.stat ? html`<span class="muted">${L('바뀐 부분')} <span class="add">+${h.stat.additions}</span> <span class="del">−${h.stat.deletions}</span></span>` : '')
    : html`<span class="muted">${L('{n}개 파일', { n: h.stat?.files ?? '?' })} <span class="add">+${h.stat?.additions ?? 0}</span> <span class="del">−${h.stat?.deletions ?? 0}</span></span>`}
        ${h.open?.length ? html`<span class="rl-open">${L('열린 항목')} ${h.open.map((id) => html`<span class="fid">${id}</span>`)}</span>` : ''}
        <span class="rl-links">${doc ? docRoundLinks(h)
    : html`${h.diff ? html`<a href="#/artifact/${h.task}/${h.diff}">${L('변경 내용')}</a>` : ''}${h.since ? html` · <a href="#/artifact/${h.task}/${h.since}">${L('지난 리뷰 이후')}</a>` : ''}`}</span>
        ${h.summary ? html`<div class="rl-sum">${h.summary}</div>` : ''}
        ${h.excluded?.length ? html`<div class="rl-ex muted">${L('뺀 파일')}: ${excludedText(h.excluded, 3)}</div>` : ''}
      </li>`)}</ol>` : ''}
      <p class="rl-next muted">${next}</p>
    </div>
  </section>`;
}

/** 시각화 결과물(분류 visual — /visualize-doc 의 요약 · 도식): 요약 리포트는 바로 열고, 도식은 그림으로 */
function visualPanel(t) {
  const arts = (t.artifacts || []).filter((a) => a.category === 'visual');
  if (!arts.length) return '';
  const figs = arts.filter((a) => a.kind === 'image' && a.path);
  const docs = arts.filter((a) => !(a.kind === 'image' && a.path));
  const ver = (a) => (a.version > 1 ? html` <span class="badge tone-accent">v${a.version}</span>` : '');
  return html`<section class="card visual-panel">
    <div class="card-head"><h2>${icon('image')} ${L('시각화')}</h2><span class="muted">${L('요약 {d}개 · 도식 {f}개', { d: docs.length, f: figs.length })}</span></div>
    <div class="card-body">
      ${docs.length ? html`<div class="vp-docs">${docs.map((a) => html`<a class="btn btn-sm" href="#/artifact/${t.id}/${a.id}">${icon(pick(ART_KIND, a.kind, 'file').icon)} ${a.title}${ver(a)}</a>`)}</div>` : ''}
      ${figs.length ? html`<div class="vp-figs">${figs.map((a) => html`<a class="vp-fig" href="#/artifact/${t.id}/${a.id}" title="${a.title}"><img src="${artifactUrl(t.id, a)}" alt="${a.title}" loading="lazy"><span>${a.title}${ver(a)}</span></a>`)}</div>` : ''}
    </div>
  </section>`;
}

/** 리뷰 작업: 무엇을 리뷰하는지 (개발 작업 · 차례) */
function reviewOfPanel(t) {
  const of = t.review_of;
  if (!of?.task) return '';
  const rounds = t.review_rounds || [];
  return html`<section class="card review-loop">
    <div class="card-head"><h2>${icon('eye')} ${of.kind === 'doc' ? L('심사 대상') : L('리뷰 대상')}</h2><span class="muted">${L('{n}차', { n: t.review_round || 1 })}</span></div>
    <div class="card-body">
      <div class="rl-who"><a href="#/task/${of.task}">${of.task} · ${of.title || ''}</a> · ${of.kind === 'doc' ? L('저자') : L('개발')} <b>${of.agent || 'AI'}</b>${of.model || of.effort ? html` <span class="muted">(${specLabel(of.model, of.effort)})</span>` : ''}</div>
      ${rounds.length ? html`<ol class="rl-rounds">${rounds.map((r) => html`<li><span class="rl-n">${L('{n}차', { n: r.round })}</span>${verdictBadge(r.verdict, of.kind === 'doc')}${r.open?.length ? html`<span class="rl-open">${L('열린 항목')} ${r.open.map((id) => html`<span class="fid">${id}</span>`)}</span>` : ''}${r.summary ? html`<div class="rl-sum">${r.summary}</div>` : ''}</li>`)}</ol>` : ''}
    </div>
  </section>`;
}

function taskOverview(t, openIssues) {
  const plan = t.plan || [];
  const recent = [...t.log].reverse().slice(0, 8);
  const tops = topArts(t.artifacts);
  const arts = [...tops].reverse().slice(0, 6);
  // 실행 중인 명령이 있으면 실행 칸을 본문 맨 위에 (좁은 화면에서 오른쪽 칸은 맨 아래로 내려간다)
  const runningNow = (t.runs || []).some((r) => RUN_ACTIVE.includes(r.status) && !r.card);
  return html`<div class="detail-grid">
    <div>
      ${runningNow ? runsCard(t) : ''}${cardsBoard(t)}
      ${reviewLoopPanel(t)}${reviewOfPanel(t)}${visualPanel(t)}
      ${t.type === 'docreview' || t.review?.doc ? (t.review ? docReviewPanel(t) : '') : reviewPanel(t)}
      <section class="card">
        <div class="card-head"><h2>${icon('message')} ${L('작업 지시')}</h2><span class="muted" style="font-size:12.5px">${authorName(t.created_by)} · ${fmtAbs(t.created_at)}</span></div>
        <div class="card-body">${t.instruction ? html`<div class="markdown-body">${raw(renderMarkdown(t.instruction))}</div>` : html`<div class="muted">${L('지시 내용이 기록되지 않았습니다')}</div>`}</div>
      </section>
      ${noteCard(t)}
      <section class="card">
        <div class="card-head"><h2>${icon('activity')} ${L('최근 진행 기록')}</h2><a href="#/task/${t.id}/log">${L('전체 {n}건', { n: t.log.length })}</a></div>
        <div class="card-body"><ul class="timeline">${recent.map((e) => timelineItem(e, { tid: t.id }))}</ul></div>
      </section>
      ${feedbackBox(t)}
    </div>
    <div>
      ${runningNow ? '' : runsCard(t)}
      ${t.builds?.length ? html`<section class="card">
        <div class="card-head"><h2>${icon('file-text')} ${L('컴파일된 PDF')}</h2><a href="#/task/${t.id}/builds">${L('빌드 기록')} ${t.builds.length}</a></div>
        <div class="card-body">${buildBox(t)}</div>
      </section>` : ''}
      <section class="card">
        <div class="card-head"><h2>${icon('list')} ${L('작업 계획')}</h2><span class="muted">${plan.filter((p) => p.done).length}/${plan.length}</span></div>
        <div class="card-body">${planList(t)}</div>
      </section>
      <section class="card">
        <div class="card-head"><h2>${icon('alert')} ${L('열린 문제')}</h2><a href="#/task/${t.id}/issues">${L('전체 {n}건', { n: t.issues.length })}</a></div>
        ${openIssues.length ? openIssues.map(issueItem) : html`<div class="empty inline" style="padding:14px 18px">${L('열린 문제가 없습니다')}</div>`}
      </section>
      <section class="card">
        <div class="card-head"><h2>${icon('package')} ${L('결과물')}</h2><a href="#/task/${t.id}/artifacts">${L('전체 {n}개', { n: tops.length })}</a></div>
        ${arts.length ? arts.map((a) => artRow(t.id, a)) : html`<div class="empty inline" style="padding:14px 18px">${L('아직 결과물이 없습니다')}</div>`}
      </section>
      ${usageCard(t)}
    </div>
  </div>`;
}

// ---------------------------------------------------------------------- AI 토큰 사용량 (devtrack usage --save — usage.py)
// 진행 방식 이름은 usage.py 의 MODE_LABELS · ENTRY_LABELS 와 같게
const USAGE_MODE = { chat: '직접 대화', wait: '대기 모드', watch: 'watch 실행기', ask: '자문', card: '카드§맡김' };
const USAGE_ENTRY = { 'claude-vscode': 'VS Code', vscode: 'VS Code', codex_vscode: 'VS Code', cli: '터미널', 'sdk-cli': 'claude -p', exec: 'codex exec', muse: 'muse exec', ask: 'devtrack ask', card: 'devtrack delegate' };

/** 토큰 수 (1234 → 1.2k, 2345678 → 2.35M) */
function fmtTok(n) {
  const v = Number(n) || 0;
  if (v >= 1e6) return `${(v / 1e6).toFixed(2)}M`;
  if (v >= 1e3) return `${(v / 1e3).toFixed(1)}k`;
  return String(Math.round(v));
}

function usageWay(s) {
  const entry = USAGE_ENTRY[s.entry] ? L(USAGE_ENTRY[s.entry]) : s.entry || '?';
  return `${entry} · ${USAGE_MODE[s.mode] ? L(USAGE_MODE[s.mode]) : s.mode || '?'}`;
}

/** 작업에 남긴 토큰 사용량 — 합계(입력 토큰 환산)와 대화별 (진행 방식 · 모델 · 호출 · 캐시 다시 쓰기) */
function usageCard(t) {
  const u = t.usage;
  if (!u?.sessions?.length) return '';
  const tot = u.total || {};
  return html`<section class="card usage-card">
    <div class="card-head"><h2>${icon('bar')} ${L('AI 토큰 사용량')}</h2><span class="muted">${L('호출 {n}회', { n: (tot.calls || 0).toLocaleString() })}</span></div>
    <div class="card-body">
      <div class="usage-total"><b>${fmtTok(tot.weighted)}</b> <span class="muted">${L('입력 토큰 환산')}</span></div>
      <div class="usage-split muted">${L('입력')} ${fmtTok(tot.input)} · ${L('캐시 쓰기')} ${fmtTok(tot.cache_write)} · ${L('캐시 읽기')} ${fmtTok(tot.cache_read)} · ${L('출력')} ${fmtTok(tot.output)}${tot.max_ctx ? html` · ${L('최대 문맥')} ${fmtTok(tot.max_ctx)}` : ''}</div>
      <ul class="usage-sessions">${u.sessions.map((s) => html`<li>
        <div class="us-head"><b>${usageWay(s)}</b><span class="mono">${fmtTok(s.weighted)}</span></div>
        <div class="us-meta muted">${s.agent || 'AI'}${s.model || s.effort ? ` · ${specLabel(s.model, s.effort)}` : ''} · ${fmtAbs(s.first)} · ${L('호출 {n}회', { n: s.calls || 0 })}${s.rewrites ? ` · ${L('캐시 다시 쓰기 {n}회', { n: s.rewrites })}` : ''}${(s.tasks || 0) > 1 ? ` · ${L('이 대화가 한 작업 {n}개 중 하나', { n: s.tasks })}` : ''}</div>
      </li>`)}</ul>
      <div class="hint">${L('환산 = 입력 1 · 캐시 쓰기 1.25–2 · 캐시 읽기 0.1 · 출력 5 (Claude, Codex · Muse 는 캐시 입력 0.1 · 출력 8, Muse 는 임시값) — API 가격 비율로 더한 값입니다. 캐시 다시 쓰기는 쉬었다 깨어나 캐시가 식었거나 압축한 뒤 문맥을 새로 읽은 호출입니다.')}</div>
      <div class="hint">${L('측정')} ${fmtAbs(u.measured_at)} · ${L('갱신')}: <code>devtrack usage --save</code></div>
    </div>
  </section>`;
}

// ---------------------------------------------------------------------- 오래 걸리는 실행 (devtrack run — runs.py)
/** 걸린 시간 (초 → 35초 · 42분 · 1시간 5분) */
function fmtDur(sec) {
  const s = Math.max(0, Math.round(sec || 0));
  if (s < 60) return L('{n}초', { n: s });
  const m = Math.round(s / 60);
  if (m < 60) return L('{n}분', { n: m });
  const h = Math.floor(m / 60);
  return m % 60 ? L('{h}시간 {m}분', { h, m: m % 60 }) : L('{h}시간', { h });
}

// ---------------------------------------------------------------------- 카드 게시판 (devtrack delegate — cards.py)
/** 다른 AI 에게 나눠 맡긴 카드 — 묶음마다 상태 · 담당 · 사용량 · 결과 (결과 보고는 누르면 펼침) */
function cardsBoard(t) {
  const cards = t.cards || [];
  if (!cards.length && !t.budget?.limit) return '';
  const act = cards.filter((c) => CARD_ACTIVE.includes(c.status)).length;
  const waves = [...new Set(cards.map((c) => c.wave))].sort((a, b) => b - a);
  return html`<section class="card cards-board">
    <div class="card-head"><h2>${icon('grid')} ${L('카드 게시판')}</h2><span class="muted">${act ? `${L('실행 중 {n}개', { n: act })} · ` : ''}${L('전체 {n}개', { n: cards.length })}</span></div>
    ${budgetLine(t)}
    ${waves.map((w) => html`<div class="cb-wave">${L('묶음 {n}', { n: w })}</div>${cards.filter((c) => c.wave === w).map((c) => cardRow(t, c))}`)}
  </section>`;
}

/** 작업 예산 (devtrack budget) — routing.balance 와 같은 셈: 카드 · 자문이 쓴 것 + 도는 카드의 예산 */
function budgetLine(t) {
  const limit = t.budget?.limit;
  if (!limit) return '';
  const sum = (list) => (list || []).reduce((n, a) => n + (a.usage?.weighted || 0), 0);
  const spent = (t.cards || []).reduce((n, c) => n + sum(c.attempts), 0) + (t.asks || []).reduce((n, q) => n + sum(q.answers), 0);
  const held = (t.cards || []).filter((c) => CARD_ACTIVE.includes(c.status)).reduce((n, c) => n + c.budget, 0)
    + Object.values(t.budget.holds || {}).reduce((n, h) => n + (h.until * 1000 > Date.now() ? h.n : 0), 0);
  const left = limit - spent - held;
  return html`<div class="run-check ${left < 0 ? 'stale' : ''}">${icon(left < 0 ? 'alert' : 'activity')} <span>${L('작업 예산 {n}', { n: fmtTok(limit) })} · ${L('쓴 것 {n}', { n: fmtTok(spent) })}${held ? ` · ${L('도는 몫 {n}', { n: fmtTok(held) })}` : ''} · ${left < 0 ? L('{n} 넘음', { n: fmtTok(-left) }) : L('남은 것 {n}', { n: fmtTok(left) })}${t.budget.enforce ?? state.index?.budget_enforce ? ` · ${L('넘으면 막음')}` : ''}</span></div>`;
}

function cardRow(t, c) {
  const tries = c.attempts || [];
  const last = tries[tries.length - 1] || {};
  const running = c.status === 'running';
  const tokens = tries.filter((a) => a.usage).reduce((n, a) => n + (a.usage.weighted || 0), 0);
  const secs = running ? (Date.now() - tsNum(last.started_at || c.created_at)) / 1000 : last.seconds;
  const key = `${t.id}/${c.id}@${c.ended_at || ''}`;
  const files = c.files || [];
  const open = (c.result || files.length) && state.openCards.has(key);
  const dir = `data/tasks/${t.id}/cards/${c.id}`;
  const run = (t.runs || []).find((r) => r.id === last.run);
  const stop = `devtrack cards ${t.id} ${c.id} --stop`;
  // 이 카드의 지금 결과를 본 검증 (cards.verdicts 와 같은 규칙 — 다시 돌린 카드의 예전 판정은 빠짐)
  const checks = (['done', 'over_budget'].includes(c.status) ? t.cards : []).filter((v) => v.verify === c.id && v.verdict && v.of === tries.length).sort((a, b) => tsNum(a.ended_at) - tsNum(b.ended_at));
  const bits = [];
  if (c.verify) bits.push(L('{id} 검증', { id: c.verify }));
  if (secs != null) bits.push(running ? L('{d}째', { d: fmtDur(secs) }) : fmtDur(secs));
  if (tries.length > 1) bits.push(L('시도 {n}번', { n: tries.length }));
  return html`<div class="cb-row">
    <div class="cb-id"><b class="mono">${c.id}</b>${badge(CARD_STATE, c.status, { withIcon: true })}${c.verdict ? badge(CARD_VERDICT, c.verdict, { withIcon: true }) : ''}</div>
    <div class="cb-main">
      <div class="cb-goal" title="${c.goal}">${c.goal}</div>
      <div class="run-meta">${c.agent}${c.model || c.effort ? ` · ${specLabel(c.model, c.effort)}` : ''}${bits.length ? ` · ${bits.join(' · ')}` : ''}${c.task ? html` · <a href="#/task/${c.task}">${c.task}</a>` : ''}</div>
      ${c.error ? html`<div class="run-check stale">${icon('alert')} <span>${pick(CARD_ERROR, c.error).label || c.error}${c.message ? `: ${c.message}` : ''}</span></div>` : ''}
      ${checks.length ? html`<div class="cb-checks">${icon('eye')} <span>${L('검증')}</span>${checks.map((v) => html`<span class="cb-check"><b class="mono">${v.id}</b> ${v.agent} ${badge(CARD_VERDICT, v.verdict)}</span>`)}</div>` : ''}
      ${c.verdict && c.unsure?.length ? html`<div class="run-check">${icon('alert')} <span>${L('만들 때와 같은 입력인지 다 확인하지 못했습니다')}: ${c.unsure.join(', ')}</span></div>` : ''}
      ${['done', 'over_budget'].includes(c.status) && c.checked == null && !c.task && !c.verify ? html`<div class="run-check">${icon('alert')} <span>${L('일꾼이 완료 여부를 적지 않았습니다')}</span></div>` : ''}
    </div>
    <div class="cb-use">${tokens ? html`<b>${fmtTok(tokens)}</b>` : html`<span class="muted">–</span>`}${c.task ? '' : html` <span class="muted">/ ${fmtTok(c.budget)}</span>`}</div>
    <div class="cb-links">
      ${c.result || files.length ? html`<button class="btn btn-sm" data-action="card-result" data-key="${key}" aria-expanded="${open ? 'true' : 'false'}">${icon('file-text')} ${L('결과§카드')}</button>` : ''}
      ${c.answer ? html`<a class="btn btn-sm btn-ghost" href="${dir}/answer.md?v=${tries.length}" target="_blank" rel="noopener">${L('답 전문')}</a>` : ''}
      ${c.task ? '' : html`<a class="btn btn-sm btn-ghost" href="${dir}/card.md?v=${tries.length}" target="_blank" rel="noopener">${L('지시서')}</a>`}
      ${(running && run && !run.stop_requested) || (c.status === 'queued' && !c.task) ? (state.mode === 'live'
        ? html`<button class="btn btn-sm btn-reject" data-action="card-stop" data-task="${t.id}" data-card="${c.id}">${icon('pause')} ${L('중지')}</button>`
        : html`<button class="btn btn-sm btn-ghost" data-action="copy" data-copy="${stop}" title="${stop}">${icon('copy')} ${L('중지 명령')}</button>`) : ''}
    </div>
    ${open ? html`<div class="cb-result">${c.result ? html`<div class="markdown-body compact" data-card-result="data/tasks/${t.id}/${c.result}?v=${encodeURIComponent(c.ended_at || '')}">${L('불러오는 중…')}</div>` : ''}
      ${files.length ? html`<div class="cb-files"><span class="muted">${L('결과 파일')}</span> ${files.map((f, i) => html`<a href="${dir}/files/${i + 1}.bin?v=${tries.length}" download="${f.split('/').pop()}">${f}</a>`)}</div>` : ''}</div>` : ''}
  </div>`;
}

async function loadCardResult(el) {
  if (el.dataset.loaded) return;
  el.dataset.loaded = '1';
  try {
    const r = await fetch(el.dataset.cardResult);
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
    el.innerHTML = renderMarkdown(await r.text(), { breaks: true });
    enhance(el);
  } catch (e) {
    el.textContent = `${L('결과를 불러오지 못했습니다')}: ${e.message}`;
  }
}

function runsBadge(t) {
  const cards = (t.cards || []).filter((c) => CARD_ACTIVE.includes(c.status)).length;
  const act = (t.runs || []).filter((r) => RUN_ACTIVE.includes(r.status) && !r.card);
  const cardBadge = cards ? html`<a class="badge tone-blue" href="#/task/${t.id}" title="${L('다른 AI 에게 맡겨 도는 카드')}">${icon('grid')}${L('카드§맡김')} ${cards}</a>` : '';
  if (!act.length) return cardBadge;
  const stalled = act.some((r) => r.status === 'stalled');
  return html`${cardBadge}<a class="badge tone-${stalled ? 'amber' : 'blue'}" href="#/task/${t.id}" title="${L('devtrack run 으로 실행 중인 명령')}">${icon(stalled ? 'alert' : 'play')}${stalled ? L('멈춤 의심') : L('실행 중§실행')} ${act.length}</a>`;
}

/** 실행 칸: 실행 중인 것 전부와 끝난 것 최근 3개 — 상태 · 명령 · 경과 · 진행률 · 마지막 확인 · 마지막 출력 · 중지 */
function runsCard(t) {
  const runs = (t.runs || []).filter((r) => !r.card).reverse(); // 카드의 실행은 카드 게시판에
  if (!runs.length) return '';
  const act = runs.filter((r) => RUN_ACTIVE.includes(r.status));
  const ended = runs.filter((r) => !RUN_ACTIVE.includes(r.status));
  const shown = [...act, ...ended.slice(0, Math.max(0, 3 - Math.min(act.length, 3)) || (act.length ? 1 : 3))];
  const more = runs.length - shown.length;
  return html`<section class="card runs-card">
    <div class="card-head"><h2>${icon('play')} ${L('실행')}</h2><span class="muted">${act.length ? L('실행 중 {n}개', { n: act.length }) : L('전체 {n}개', { n: runs.length })}</span></div>
    ${shown.map((r) => runRow(t, r))}
    ${more > 0 ? html`<div class="run-more muted">${L('이전 실행 {n}개는 진행 기록에 있습니다', { n: more })}</div>` : ''}
  </section>`;
}

function runRow(t, r) {
  const active = RUN_ACTIVE.includes(r.status);
  const now = Date.now();
  const started = tsNum(r.started_at);
  const elapsed = active ? (now - started) / 1000 : r.duration;
  const checkedAgo = r.checked_at ? (now - tsNum(r.checked_at)) / 1000 : null;
  // 실행기가 정한 간격보다 한참 오래 확인이 없으면 실행기가 끝났을 수 있다 (다른 컴퓨터 · 정적 화면에서는 이것으로만 안다)
  const stale = active && checkedAgo != null && checkedAgo > (r.every || 600) * 1.5 + 120;
  const bits = [];
  if (active) bits.push(L('{d}째', { d: fmtDur(elapsed) }));
  else if (elapsed != null) bits.push(fmtDur(elapsed));
  if (r.exit_code != null) bits.push(L('종료 코드 {n}', { n: r.exit_code }));
  if (r.lines) bits.push(L('출력 {n}줄', { n: r.lines.toLocaleString() }));
  if (active && r.cpu_cores != null) bits.push(r.cpu_cores >= 0.05 ? L('CPU 약 {n}코어', { n: r.cpu_cores }) : L('CPU 쉼'));
  if (r.slurm?.state) bits.push(`Slurm ${r.slurm.state}${r.slurm.state === 'PENDING' && r.slurm.reason ? ` (${r.slurm.reason})` : ''}`);
  const pct = r.progress != null ? Math.round(r.progress * 10) / 10 : null;
  const tail = r.tail || [];
  const cmd = `devtrack runs ${t.id} ${r.id} --stop`;
  return html`<div class="run-row s-${r.status}">
    <div class="run-head">${badge(RUN_STATE, r.status, { withIcon: true })}<b class="mono">${r.id}</b><span class="run-name">${r.name || ''}</span></div>
    <code class="run-cmd" title="${r.command || ''}">${r.mode === 'slurm' ? `Slurm ${r.job}` : r.mode === 'pid' ? `PID ${r.pid} · ${r.command || ''}` : r.command || ''}</code>
    <div class="run-meta">${L('시작')} ${fmtAbs(r.started_at)}${bits.length ? ` · ${bits.join(' · ')}` : ''}</div>
    ${pct != null ? html`<div class="run-prog"><div class="progress s-${r.status === 'done' ? 'done' : ['failed', 'lost'].includes(r.status) ? 'blocked' : r.status === 'stalled' ? 'awaiting_approval' : 'in_progress'}"><span style="width:${Math.max(0, Math.min(100, pct))}%"></span></div><span>${pct}%${active && r.eta ? ` · ${L('남은 시간 약 {d}', { d: fmtDur(r.eta) })}` : ''}</span></div>` : ''}
    ${active ? html`<div class="run-check ${stale ? 'stale' : ''}">${icon(stale ? 'alert' : 'clock')} ${r.checked_at ? html`${L('마지막 확인')} ${ago(r.checked_at)}` : L('아직 확인 전')}${stale ? ` — ${L('확인이 끊겼습니다. 실행기가 끝났을 수 있습니다 (devtrack runs 로 확인)')}` : ` · ${L('{d}마다 확인', { d: fmtDur(r.every || 600) })}`}</div>` : ''}
    ${tail.length ? html`<details class="run-tail" ${active ? 'open' : ''}><summary>${L('마지막 출력')} <span class="muted">${L('{n}줄', { n: tail.length })}</span></summary><pre>${tail.join('\n')}</pre></details>` : ''}
    ${active && !r.stop_requested ? (state.mode === 'live'
      ? html`<div class="run-actions"><button class="btn btn-sm btn-reject" data-action="run-stop" data-task="${t.id}" data-run="${r.id}">${icon('pause')} ${L('중지')}</button></div>`
      : html`<div class="run-actions static"><span class="hint">${L('멈추려면 터미널에서')}</span> <code>${cmd}</code> <button class="btn btn-sm btn-ghost" data-action="copy" data-copy="${cmd}">${icon('copy')}</button></div>`) : ''}
    ${active && r.stop_requested ? html`<div class="run-check">${icon('pause')} ${L('중지 요청함 — 실행기가 곧 멈춥니다')}</div>` : ''}
  </div>`;
}

async function actRunStop(el) {
  const { task, run } = el.dataset;
  const t = state.tasks.get(task);
  const r = (t?.runs || []).find((x) => x.id === run);
  if (!confirm(L('{run} 실행을 멈출까요? 실행 중인 명령이 종료됩니다 (Slurm 작업은 scancel).', { run: `${run}${r?.name ? ` '${r.name}'` : ''}` }))) return;
  el.disabled = true;
  try {
    await api(`api/tasks/${task}/runs/${run}/stop`, {});
    toast({ title: L('중지를 요청했습니다'), meta: `${task} ${run}`, tone: 'green' });
    await poll({ force: true });
  } catch (e) {
    toast({ title: L('중지하지 못했습니다'), meta: e.message, tone: 'red' });
    el.disabled = false;
  }
}

async function actCardStop(el) {
  const { task, card } = el.dataset;
  if (!confirm(L('{card} 카드를 멈출까요? 시작 전이면 시작하지 않고, 도는 중이면 맡은 AI 가 종료됩니다.', { card }))) return;
  el.disabled = true;
  try {
    await api(`api/tasks/${task}/cards/${card}/stop`, {});
    toast({ title: L('중지를 요청했습니다'), meta: `${task} ${card}`, tone: 'green' });
    await poll({ force: true });
  } catch (e) {
    toast({ title: L('중지하지 못했습니다'), meta: e.message, tone: 'red' });
    el.disabled = false;
  }
}

// ---------------------------------------------------------------------- 인계 메모 (devtrack note — tasks/<T>/notes.md)
/** 이 작업에서 알아낸 것을 짧게. 다른 작업 · 다음 대화가 이 작업을 참고할 때 기록 전체 대신 먼저 읽는다 (devtrack show --brief) */
function noteCard(t, { fold = false } = {}) {
  const n = t.note;
  // 리뷰 작업은 보통 메모 없이 끝난다 — 메모가 없으면 새 대화 줄만 (끝난 작업이면 칸을 뺌)
  const bare = !n && ['review', 'docreview'].includes(t.type);
  if (bare && !freshRow(t)) return '';
  const live = state.mode === 'live';
  const editing = live && state.noteEdit?.tid === t.id;
  const meta = n ? `${authorName(n.by)} · ${fmtAbs(n.updated_at)} · ${L('{n}자', { n: (n.chars || 0).toLocaleString() })}` : '';
  const ver = noteVer(n);
  const key = n ? `${t.id}@${ver}` : '';
  const cached = n ? state.noteText.get(key) : null;
  let body;
  if (editing) {
    body = html`<textarea id="note-edit-${t.id}" data-note-edit rows="16" spellcheck="false">${state.noteEdit.text}</textarea>
      <div class="actions"><span class="hint">${L('AI 가 다음에 메모를 고칠 때 이 내용을 바탕으로 합니다. 비우고 저장하면 메모를 지웁니다.')}</span>
        <button class="btn" data-action="note-cancel" data-task="${t.id}">${L('취소§편집')}</button>
        <button class="btn btn-primary" data-action="note-save" data-task="${t.id}">${icon('check')} ${L('저장')}</button></div>`;
  } else if (n) {
    body = html`<div class="markdown-body compact" data-note="${t.id}" data-ver="${ver}">${cached != null ? raw(renderMarkdown(cached, { breaks: false })) : L('불러오는 중…')}</div>
      ${live ? '' : html`<p class="note-hint">${L('틀린 내용은 아래 메시지로 AI 에게 고쳐 달라고 하세요.')}</p>`}`;
  } else if (bare) {
    body = '';
  } else {
    body = html`<p class="muted">${L('아직 인계 메모가 없습니다. AI 가 단계를 마칠 때 이 작업에서 알아낸 것(결론 · 숫자 · 파일 위치 · 명령 · 주의점)을 짧게 남기고, 다른 작업이 이 작업을 참고할 때 기록 전체 대신 이 메모를 먼저 읽습니다.')}</p>`;
  }
  // fold: 분야 화면 — 메모는 높이를 줄여 안에서 넘겨 보고, 새 대화 줄은 늘 보이게
  return html`<section class="card note-card${fold ? ' fold' : ''}">
    <div class="card-head"><h2>${icon('book')} ${L('인계 메모')}</h2>
      <span class="muted note-meta">${meta}</span>
      ${live && !editing ? html`<button class="btn btn-sm" data-action="note-edit" data-task="${t.id}">${icon('edit')} ${n ? L('고치기§메모') : L('쓰기§메모')}</button>` : ''}</div>
    <div class="card-body">${body}${editing ? '' : freshRow(t)}</div>
  </section>`;
}

// ---------------------------------------------------------------------- 새 대화 (devtrack watch --fresh)
/** 실행기(devtrack watch)가 이 작업의 다음 입력을 이전 대화 대신 인계 메모부터 읽는 새 대화로 시작하게 — 긴 작업의 토큰 절약 */
function freshRow(t) {
  if (t.fresh) {
    return html`<div class="fresh-row on">${icon('refresh')}<span>${L('다음 입력은 새 대화로 시작합니다 — 실행기가 이전 대화 대신 이 메모부터 읽습니다')} <span class="muted">${authorName(t.fresh.by)} · ${fmtAbs(t.fresh.at)}</span></span>
      <button class="btn btn-sm btn-ghost" data-action="fresh-off" data-task="${t.id}">${L('취소§새 대화')}</button></div>`;
  }
  if (['done', 'cancelled'].includes(t.status)) return '';
  return html`<div class="fresh-row"><button class="btn btn-sm" data-action="fresh" data-task="${t.id}">${icon('refresh')} ${L('다음 입력은 새 대화로')}</button>
    <span class="hint">${L('긴 작업의 토큰 절약 — 실행기(devtrack watch)가 이전 대화를 이어 가지 않고 이 메모부터 읽는 새 대화를 엽니다. 메모가 최신이 아니면 이전 대화가 먼저 정리합니다.')}</span></div>`;
}

/** 목록 화면(코드 개발 · 데이터 분석 · 논문 작성)의 작업 카드 아래 — 진행 중 작업만 */
function freshMini(t) {
  if (t.fresh) {
    return html`<div class="tc-fresh on">${icon('refresh')}<span>${L('다음 입력은 새 대화로 시작합니다')}</span>
      <button class="btn btn-sm btn-ghost" data-action="fresh-off" data-task="${t.id}">${L('취소§새 대화')}</button></div>`;
  }
  if (!freshOpen(t)) return '';
  return html`<div class="tc-fresh"><button class="btn btn-sm btn-ghost" data-action="fresh" data-task="${t.id}" title="${L('긴 작업의 토큰 절약 — 실행기(devtrack watch)가 이전 대화를 이어 가지 않고 이 메모부터 읽는 새 대화를 엽니다. 메모가 최신이 아니면 이전 대화가 먼저 정리합니다.')}">${icon('refresh')} ${L('다음 입력은 새 대화로')}</button></div>`;
}

async function actFresh(el, on) {
  const id = el.dataset.task;
  const t = state.tasks.get(id) || state.index.tasks.find((x) => x.id === id); // 목록 카드는 작업 상세를 아직 안 불렀을 수 있음
  const ai = aiName(t);
  if (state.mode !== 'live') {
    const cmd = `devtrack watch --fresh ${id}${on ? '' : ' --off'}`;
    const msg = on
      ? `[DevTrack 새 대화] ${id} "${t?.title || ''}"\n\n이 작업의 다음 입력은 새 대화로 시작하도록 기록해 주세요 (${cmd}). 지금 이 작업을 하던 대화라면 먼저 인계 메모의 '결정 · 사용자 지시' · '주의할 점' · '남은 일' 을 최신으로 써 주세요.`
      : `${id} 의 새 대화 예약을 취소해 주세요 (${cmd}).`;
    openModal({
      title: `${on ? L('다음 입력은 새 대화로') : L('새 대화 예약 취소')} — ${id}`,
      body: html`<p>${L('정적 모드에서는 웹에서 직접 저장할 수 없습니다. 아래 메시지를 {ai} 세션에 붙여넣으세요.', { ai })}</p>${on ? ghIssueBlock({ title: `${id} 새 대화`, body: msg, ai }) : ''}${copyBlock(L('{ai}에게 보낼 메시지', { ai }), msg)}${copyBlock(L('또는 터미널에서 직접 기록'), cmd)}`,
    });
    return;
  }
  if (on && !confirm(L('{id} 의 다음 입력을 새 대화로 시작할까요? 실행기(devtrack watch)가 이전 대화를 이어 가지 않고 인계 메모부터 읽는 대화를 엽니다. 메모가 최신이 아니면 먼저 이전 대화에서 메모를 정리합니다 (호출 한 번).', { id }))) return;
  el.disabled = true;
  try {
    await api(`api/tasks/${id}/fresh`, { on });
    toast({ title: on ? L('다음 입력은 새 대화로 시작합니다') : L('새 대화 예약을 취소했습니다'), meta: id, tone: 'green' });
    await poll({ force: true });
  } catch (e) {
    toast({ title: L('바꾸지 못했습니다'), meta: e.message, tone: 'red' });
    el.disabled = false;
  }
}

/** 메모의 판 — 지웠다 다시 쓰면 판 번호가 1부터라, 고친 때를 함께 본다 (예전 메모가 보이지 않게) */
const noteVer = (n) => (n ? `${n.version || 1}-${n.updated_at || ''}` : '');
async function noteText(tid, ver) {
  const key = `${tid}@${ver}`;
  if (!state.noteText.has(key)) {
    const r = await fetch(`data/tasks/${encodeURIComponent(tid)}/notes.md?v=${encodeURIComponent(ver)}`);
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
    state.noteText.set(key, await r.text());
  }
  return state.noteText.get(key);
}

async function loadNote(el) {
  if (el.dataset.loaded) return;
  el.dataset.loaded = '1';
  try {
    el.innerHTML = renderMarkdown(await noteText(el.dataset.note, el.dataset.ver), { breaks: false });
    enhance(el);
  } catch (e) {
    el.innerHTML = html`<span class="muted">${L('인계 메모를 불러오지 못했습니다')}: ${e.message}</span>`.s;
  }
}

async function actNote(el, what) {
  const tid = el.dataset.task;
  if (what === 'edit') {
    const n = state.tasks.get(tid)?.note;
    let text = '';
    try { text = n ? await noteText(tid, noteVer(n)) : ''; } catch { /* 빈 칸에서 시작 */ }
    state.noteEdit = { tid, text };
    await render({ keepScroll: true });
    document.getElementById(`note-edit-${tid}`)?.focus();
    return;
  }
  if (what === 'cancel') {
    state.noteEdit = null;
    await render({ keepScroll: true });
    return;
  }
  const ta = document.getElementById(`note-edit-${tid}`);
  const text = ta ? ta.value : state.noteEdit?.text || '';
  el.disabled = true;
  try {
    await api(`api/tasks/${tid}/note`, { text });
    state.noteEdit = null;
    if (ta) ta.value = ''; // 다시 그릴 때 초안으로 남지 않게 (saveDrafts)
    toast({ title: text.trim() ? L('인계 메모를 저장했습니다') : L('인계 메모를 지웠습니다'), meta: tid, tone: 'green' });
    await poll({ force: true });
  } catch (e) {
    toast({ title: L('저장하지 못했습니다'), meta: e.message, tone: 'red' });
    el.disabled = false;
  }
}

function taskLog(t) {
  const items = [...t.log].reverse();
  return html`<div class="detail-grid log-grid">
    <div><section class="card"><div class="card-body"><ul class="timeline">${items.map((e) => timelineItem(e, { tid: t.id }))}</ul></div></section></div>
    <div>${feedbackBox(t)}</div>
  </div>`;
}

function taskIssues(t) {
  const open = t.issues.filter((i) => i.status === 'open');
  const done = t.issues.filter((i) => i.status !== 'open');
  if (!t.issues.length) return html`<div class="card empty">${icon('check-circle')}<p>${L('기록된 문제가 없습니다')}</p></div>`;
  return html`
    <h2 class="section-title">${L('열린 문제')} <span class="muted">${open.length}</span></h2>
    <div class="card">${open.length ? open.map(issueItem) : html`<div class="empty inline" style="padding:14px 18px">${L('열린 문제가 없습니다')}</div>`}</div>
    ${done.length ? html`<h2 class="section-title" style="margin-top:24px">${L('해결된 문제')} <span class="muted">${done.length}</span></h2><div class="card">${done.map(issueItem)}</div>` : ''}`;
}

function taskArtifacts(t) {
  if (!t.artifacts.length) return html`<div class="card empty">${icon('package')}<p>${L('아직 결과물이 없습니다')}</p></div>`;
  const items = topArts(t.artifacts).map((a) => ({ ...a, task_id: t.id }));
  return html`<div class="art-tools">${kidsNote(t.artifacts.length - items.length)}${artTools({ single: true })}</div>${artCollection(items, { showTask: false })}`;
}

function taskApprovals(t) {
  if (!t.approvals.length) return html`<div class="card empty">${icon('bell')}<p>${L('승인 요청이 없습니다')}</p></div>`;
  const list = [...t.approvals].sort((a, b) => (a.status === 'pending') === (b.status === 'pending') ? tsNum(b.created_at) - tsNum(a.created_at) : a.status === 'pending' ? -1 : 1);
  return html`${staticBanner()}${list.map((ap) => approvalCard(t, ap))}`;
}

// ====================================================================== 화면: 승인 요청
async function viewApprovals() {
  const idx = state.index;
  const pend = idx.notifications;
  await Promise.all([...new Set(pend.map((n) => n.task_id))].map(loadTask));
  const history = (idx.approvals || []).filter((a) => a.status !== 'pending').slice(0, 60);
  return html`
    <div class="page-head"><div><h1>${L('승인 요청')}</h1><p class="sub">${L('에이전트가 다음 단계(커밋·푸시, 계획 진행 등) 전에 확인을 요청한 항목')}</p></div></div>
    ${staticBanner()}
    <h2 class="section-title">${L('결정 대기')} <span class="muted">${pend.length}</span></h2>
    ${pend.length ? pend.map((n) => {
      const t = state.tasks.get(n.task_id);
      const ap = t?.approvals.find((a) => a.id === n.approval_id);
      return ap ? approvalCard(t, ap, { showTask: true, open: pend.length <= 3 }) : ''; // 많으면 접어 둔다 — 모두 펼치면 화면이 수십만 요소가 된다
    }) : html`<div class="card empty">${icon('check-circle')}<p>${L('결정을 기다리는 요청이 없습니다')}</p></div>`}
    <h2 class="section-title" style="margin-top:28px">${L('처리된 요청')} <span class="muted">${history.length}</span></h2>
    ${history.length ? html`<div class="card">${history.map((a) => {
      const st = pick(APPROVAL_STATUS, a.status, 'pending');
      return html`<a class="art-row" href="#/task/${a.task_id}/approvals">
        <span class="ic tone-${st.tone}">${icon(st.icon)}</span>
        <div class="body"><div class="title">${a.title}</div>
          <div class="meta">${st.label} · ${a.task_id} ${a.task_title} · ${ago(a.decided_at)}${a.commit ? ` · ${L('커밋')} ${a.commit.slice(0, 8)}` : ''}${a.comment ? ` · "${a.comment.slice(0, 60)}${a.comment.length > 60 ? '…' : ''}"` : ''}</div></div>
        ${icon('chev')}</a>`;
    })}</div>` : html`<div class="card empty inline" style="padding:16px 18px">${L('아직 처리된 요청이 없습니다')}</div>`}`;
}

// ====================================================================== 화면: 리뷰
function viewerHead(t, art) {
  const k = pick(ART_KIND, art.kind, 'file');
  const url = artifactUrl(t.id, art);
  return html`<div class="viewer-head">
    <div style="min-width:0"><h2>${art.title}</h2>
      <div class="meta"><span class="badge">${icon(k.icon)}${k.label}</span>${catBadge(art)}${art.version > 1 ? html`<span class="badge tone-accent">v${art.version}</span>` : ''}<a href="#/task/${t.id}">${t.id} · ${t.title}</a><span>${authorName(art.updated_by || art.author)} · ${ago(art.updated_at || art.created_at)}</span>${art.size ? html`<span>${fmtBytes(art.size)}</span>` : ''}</div>
      ${art.versions?.length ? html`<div class="versions">${icon('clock')} ${L('이전 버전')} ${[...art.versions].reverse().map((v) => html`<a href="${artifactUrl(t.id, v)}" target="_blank" rel="noopener" title="${fmtAbs(v.created_at)}">v${v.version} · ${fmtRel(v.created_at)}</a>`)}</div>` : ''}
    </div>
    <div class="actions">${url ? html`<a class="btn btn-sm" href="${url}" target="_blank" rel="noopener">${icon('external')} ${L('새 탭')}</a>${art.path ? html`<a class="btn btn-sm" href="${url}" download>${icon('download')} ${L('다운로드')}</a>` : ''}` : ''}</div>
  </div>`;
}

// 코드 리뷰 리포트 — 문서 리뷰는 '문서 리뷰' 화면에, 논문 심사 · 답변 기록은 논문 작업에 (코드 리뷰가 아님)
const NOT_CODE_REVIEW = ['docreview', 'paper'];
const codeReviews = (idx) => idx.reviews.filter((r) => !NOT_CODE_REVIEW.includes(r.task_type));

/** 코드 리뷰 화면의 작업 — 코드 리뷰 작업과 코드 리뷰 리포트가 있는 작업 (진행 중 먼저) */
function codeReviewTasks(idx) {
  const withReport = new Set(codeReviews(idx).map((r) => r.task_id));
  return idx.tasks.filter((t) => t.type === 'review' || withReport.has(t.id))
    .sort((a, b) => Number(!ACTIVE.includes(a.status)) - Number(!ACTIVE.includes(b.status)) || tsNum(b.updated_at) - tsNum(a.updated_at));
}

function crListItem(t, sel) {
  const rs = t.review;
  const v = rs?.verdict ? VERDICT[rs.verdict] : null;
  return html`<a class="review-item ${t.id === sel ? 'active' : ''}" href="#/reviews/${t.id}">
    <div class="title">${t.title}</div>
    <div class="meta">${statusBadge(t.status)}<span>${t.id}</span>${ago(t.updated_at)}
      ${t.pending_approvals ? html`<span class="flag amber">${icon('bell')}${L('승인§개수')} ${t.pending_approvals}</span>` : ''}</div>
    ${t.review_of || v ? html`<div class="meta">${t.review_of ? html`<span>${L('리뷰 대상')} ${t.review_of}</span>` : ''}${v ? html`<span class="badge tone-${v.tone}">${v.label}</span>` : ''}</div>` : ''}
    ${rs?.total ? html`<div class="meta">${rs.open ? sevChips(rs.by_severity) : html`<span class="badge tone-green">${L('모두 처리됨')}</span>`}</div>` : ''}
  </a>`;
}

// 다른 분야 화면(문서 리뷰 · 브레인스토밍)과 같은 틀: 분야 머리말 · 통계 · 왼쪽 작업 목록 · 고른 작업의 카드 · 리뷰 결과 · 리포트
async function viewReviews({ rest }) {
  const idx = state.index;
  const head = sectionHead(L('코드 리뷰'), L('PR · 코드 변경을 AI 가 리뷰한 결과 — 리뷰 리포트(Markdown · PDF), 고칠 항목, PR 코멘트로 올릴 항목 고르기'), '#/new?type=review');
  const all = codeReviewTasks(idx);
  if (!all.length) {
    return html`${head}<div class="card empty">${icon('eye')}<p>${L('아직 코드 리뷰가 없습니다')}</p>
      <p class="muted">${L('리뷰할 PR 주소(/review-pr <주소>)나 변경 내용을 적어 지시하면, AI 가 리뷰 리포트와 고칠 항목을 올립니다.')}</p>
      <p><a href="#/new?type=review">${L('코드 리뷰 맡기기')}</a></p></div>`;
  }
  const [tid, fid] = rest;
  const sel = all.find((t) => t.id === tid) || all[0];
  const t = await loadTask(sel.id);
  // 리포트는 최근 것부터 (예전 주소 #/reviews/<작업>/<결과물> 도 그 리포트를 연다)
  const reports = t.artifacts.filter((a) => a.category === 'review').reverse();
  const cur = reports.find((a) => a.id === fid) || reports[0];
  const pending = t.approvals.filter((a) => a.status === 'pending');
  const now = taskNow(sel);
  const allIds = new Set(all.map((x) => x.id));
  const kind = (a) => pick(ART_KIND, a.kind, 'file');
  return html`${head}
    ${sectionStats(all, idx.artifacts.filter((a) => allIds.has(a.task_id)))}
    <div class="review-layout">
      <aside class="card review-list">${all.map((x) => crListItem(x, sel.id))}</aside>
      <div class="section-col">
        <article class="card work-card" style="margin-bottom:0">
          <div class="wc-head">
            <div class="wc-title">
              <div class="th-badges">${statusBadge(t.status)}${(t.tags || []).map((g) => html`<span class="badge">#${g}</span>`)}</div>
              <h3><a href="#/task/${t.id}"><span class="th-id">${t.id}</span>${t.title}</a></h3>
              ${now.text ? html`<div class="wc-now"><span class="lbl">${now.label}</span>${now.text}</div>` : ''}
              <div class="wc-meta">${agentLabel(t)} · ${L('업데이트')} ${ago(t.updated_at)}</div>
            </div>
            <div class="wc-prog"><div class="row"><span>${L('진행률')}</span><b>${t.progress || 0}%</b></div>${progressBar(t, true)}</div>
          </div>
          <div class="wc-body">
            <div>
              <div class="wc-label"><span>${L('리뷰 요청')}</span><a href="#/task/${t.id}">${L('작업 화면')}</a></div>
              ${t.instruction ? html`<div class="markdown-body compact">${raw(renderMarkdown(t.instruction))}</div>` : html`<div class="muted mini-empty">${L('지시 내용이 기록되지 않았습니다')}</div>`}
            </div>
            <div>
              <div class="wc-label"><span>${L('진행 계획')}</span></div>
              ${planList(t)}
              <div class="wc-label"><span>${L('리뷰 리포트')}</span></div>
              ${reports.length ? reports.map((a) => html`<a class="mini-row" href="#/reviews/${t.id}/${a.id}">${icon(kind(a).icon)}<span class="t">${a.title}</span><span class="badge">${kind(a).label}</span>${a.version > 1 ? html`<span class="badge tone-accent">v${a.version}</span>` : ''}</a>`)
                : html`<div class="muted mini-empty">${L('AI 가 리뷰 리포트를 올리면 여기에 표시됩니다')}</div>`}
            </div>
          </div>
        </article>
        ${pending.map((a) => approvalCard(t, a, { skip: cur ? [cur.id] : [] }))}
        ${reviewOfPanel(t)}
        ${reviewPanel(t)}
        ${cur ? html`<section class="card" style="overflow:hidden">
          ${reports.length > 1 ? html`<div class="chips bs-notes">${reports.map((a) => html`<a class="chip ${a === cur ? 'active' : ''}" href="#/reviews/${t.id}/${a.id}">${a.title} · ${kind(a).label}</a>`)}</div>` : ''}
          ${viewerHead(t, cur)}
          ${cur.description ? html`<div class="card-body markdown-body compact" style="border-bottom:1px solid var(--border)">${raw(renderMarkdown(cur.description))}</div>` : ''}
          <div data-av="${t.id}/${cur.id}"></div>
        </section>` : html`<div class="card empty inline" style="padding:16px 18px">${L('AI 가 리뷰 리포트를 올리면 여기에 표시됩니다')}</div>`}
        ${noteCard(t, { fold: true })}
        ${feedbackBox(t, L('리뷰에 대한 의견 보내기'))}
      </div>
    </div>`;
}

// ====================================================================== 화면: 분야 섹션 (코드 개발 / 논문 작성 / 데이터 분석)
function sectionHead(title, sub, newHref) {
  return html`<div class="page-head"><div><h1>${title}</h1><p class="sub">${sub}</p></div>
    <a class="btn btn-primary" href="${newHref}">${icon('plus')} ${L('새 작업 지시')}</a></div>`;
}

function sectionStats(tasks, arts) {
  const n = (f) => tasks.filter(f).length;
  const pend = tasks.reduce((s, t) => s + (t.pending_approvals || 0), 0);
  const blocked = n((t) => t.status === 'blocked');
  const st = (v, label, cls = '') => html`<div class="st ${cls}"><b>${v}</b><span>${label}</span></div>`;
  return html`<div class="sec-stats">
    ${st(n((t) => ['in_progress', 'changes_requested'].includes(t.status)), L('진행 중'))}
    ${st(pend, L('승인 대기'), pend ? 'hot' : '')}
    ${st(blocked, L('막힘'), blocked ? 'bad' : '')}
    ${st(n((t) => t.status === 'queued'), L('대기'))}
    ${st(n((t) => t.status === 'done'), L('완료'))}
    ${st(arts.length, L('결과물'))}
  </div>`;
}

function sectionAttention(ids) {
  const pend = state.index.notifications.filter((n) => ids.has(n.task_id));
  if (!pend.length) return '';
  return html`<section class="card" style="margin-bottom:20px">
    <div class="card-head"><h2>${icon('bell')} ${L('확인이 필요한 항목')}</h2></div>
    <div class="attn-list">${pend.map(attnApproval)}</div></section>`;
}

/** 작업들의 커밋 (새것부터). 최근 활동은 마지막 300개뿐이라(바쁘면 반나절), 그보다 오래된 커밋은 승인 기록에서 찾는다 */
function commitsOf(ids) {
  const recent = state.index.activity.filter((e) => e.kind === 'commit' && ids.has(e.task_id));
  const seen = new Set(recent.map((e) => e.meta?.commit));
  const tasks = new Map(state.index.tasks.map((t) => [t.id, t]));
  const older = (state.index.approvals || []).filter((a) => a.commit && ids.has(a.task_id) && !seen.has(a.commit)).map((a) => ({
    kind: 'commit', ts: a.decided_at, author: tasks.get(a.task_id)?.agent, message: a.title, ref: a.id,
    task_id: a.task_id, task_title: a.task_title, meta: { commit: a.commit, remote_url: tasks.get(a.task_id)?.repo?.url },
  }));
  return [...recent, ...older].sort((a, b) => tsNum(b.ts) - tsNum(a.ts));
}

function sectionFeed(ids, n = 14) {
  const recent = state.index.activity.filter((e) => ids.has(e.task_id));
  // 최근 활동(마지막 300개)에서 밀려난 작업은 그 작업의 마지막 기록이라도
  const shown = new Set(recent.map((e) => e.task_id));
  const older = state.index.tasks.filter((t) => ids.has(t.id) && !shown.has(t.id))
    .map((t) => { const e = t.last_activity || t.last_log; return e && { ...e, task_id: t.id, task_title: t.title }; }).filter(Boolean);
  const items = [...recent, ...older.sort((a, b) => tsNum(b.ts) - tsNum(a.ts))].slice(0, n);
  return html`<section class="card">
    <div class="card-head"><h2>${icon('activity')} ${L('최근 진행')}</h2><a href="#/activity">${L('전체 기록')}</a></div>
    ${items.length ? html`<ul class="feed">${items.map(feedItem)}</ul>` : html`<div class="empty">${L('아직 기록이 없습니다')}</div>`}
  </section>`;
}

const DRAFT_KINDS = ['latex', 'pdf', 'markdown', 'text'];
const isBuildLog = (a) => !!a.build && a.kind !== 'pdf';
const isDraft = (a) => DRAFT_KINDS.includes(a.kind) && !isBuildLog(a);
const PAPER_GROUPS = translated({
  all: { label: '전체', test: () => true },
  pdf: { label: '컴파일된 PDF', test: (a) => a.kind === 'pdf' && !!a.build },
  draft: { label: '원고', test: isDraft },
  figure: { label: '그림', test: (a) => FIGURE_KINDS.includes(a.kind) },
  data: { label: '표 · 데이터', test: (a) => ['csv', 'notebook'].includes(a.kind) },
  other: { label: '기타', test: (a) => isBuildLog(a) || ![...DRAFT_KINDS, ...FIGURE_KINDS, 'csv', 'notebook'].includes(a.kind) },
});

// ---------------------------------------------------------------- LaTeX 빌드
const bnum = (b) => (b?.id || '').split('-')[1];
const baseName = (p) => String(p || '').split('/').pop();
const warnCount = (w = {}) => (w.undefined_citations?.length || 0) + (w.undefined_references?.length || 0)
  + (w.other?.length || 0) + (w.overfull || 0);

function buildInfo(t) {
  const bs = t?.builds || [];
  if (!bs.length) return null;
  return { last: bs[bs.length - 1], ok: [...bs].reverse().find((b) => b.status === 'ok' && b.pdf) };
}

function buildErrText(b) {
  const e = b.errors?.[0];
  if (!e) return L('컴파일 실패');
  return `${e.message}${e.line ? ` (${e.file || baseName(b.source)}:${e.line})` : ''}`;
}

function warnChips(w = {}) {
  const items = [];
  (w.undefined_citations || []).forEach((c) => items.push(html`<span class="wchip">${L('인용 없음')} <code>${c}</code></span>`));
  (w.undefined_references || []).forEach((r) => items.push(html`<span class="wchip">${L('참조 없음')} <code>${r}</code></span>`));
  if (w.overfull) items.push(html`<span class="wchip">Overfull box ${w.overfull}</span>`);
  (w.other || []).slice(0, 4).forEach((o) => items.push(html`<span class="wchip">${o.replace(/^LaTeX Warning:\s*/, '')}</span>`));
  return html`<div class="wchips">${items.length ? items : html`<span class="wchip ok">${icon('check')} ${L('경고 없음')}</span>`}</div>`;
}

/** 논문 카드 / 작업 개요에 쓰는 '최신 PDF' 상자 */
function buildBox(t) {
  const info = buildInfo(t);
  if (!info) return html`<div class="muted mini-empty">${L('아직 컴파일된 PDF 가 없습니다')} <span class="mono">(devtrack latex)</span></div>`;
  const { last, ok } = info;
  const failed = last.status !== 'ok';
  return html`<div class="build-box">
    ${failed ? html`<a class="build-fail" href="#/task/${t.id}/builds">${icon('x-circle')}<span><b>${L('최근 컴파일 실패')}</b> · ${L('빌드')} #${bnum(last)} · ${buildErrText(last)} · ${ago(last.created_at)}</span></a>` : ''}
    ${ok ? html`<a class="pdf-row" href="#/artifact/${t.id}/${ok.pdf}">
      <span class="pdf-ic">PDF</span>
      <div class="body"><div class="title">${baseName(ok.source).replace(/\.tex$/, '')}.pdf <span class="muted">${failed ? `${L('마지막 성공')} · ` : ''}${L('빌드')} #${bnum(ok)}</span></div>
        <div class="meta">${ok.pages ? `${L('{n}쪽', { n: ok.pages })} · ` : ''}${warnCount(ok.warnings) ? html`<span class="warn-t">${L('경고')} ${warnCount(ok.warnings)}</span>` : L('경고 없음')} · ${ago(ok.created_at)}</div></div>
      <span class="btn btn-sm btn-primary">${icon('eye')} ${L('PDF 보기')}</span></a>` : html`<div class="muted mini-empty">${L('성공한 빌드가 아직 없습니다')}</div>`}
  </div>`;
}

function buildRow(t, b, { actions = true } = {}) {
  const ok = b.status === 'ok';
  const meta = [b.engine, b.pages ? L('{n}쪽', { n: b.pages }) : '', b.duration != null ? L('{n}초', { n: b.duration }) : '', authorName(b.author)].filter(Boolean).join(' · ');
  return html`<div class="build-row">
    <span class="ic tone-${ok ? 'green' : 'red'}">${icon(ok ? 'check' : 'x')}</span>
    <div class="body">
      <div class="title">${L('빌드')} #${bnum(b)} <span class="badge tone-${ok ? 'green' : 'red'}">${ok ? L('성공') : L('실패')}</span><span class="mono muted">${b.source}</span></div>
      <div class="meta">${meta} · ${ago(b.created_at)}</div>
      ${!ok && b.errors?.length ? html`<ul class="build-errors">${b.errors.map((e) => html`<li><code>${e.file || baseName(b.source)}${e.line ? `:${e.line}` : ''}</code> ${e.message}</li>`)}</ul>` : ''}
      ${ok ? warnChips(b.warnings) : ''}
    </div>
    ${actions ? html`<div class="actions">${b.pdf ? html`<a class="btn btn-sm btn-primary" href="#/artifact/${t.id}/${b.pdf}">${icon('eye')} PDF</a>` : ''}${b.log ? html`<a class="btn btn-sm" href="#/artifact/${t.id}/${b.log}">${icon('file')} ${L('로그')}</a>` : ''}</div>` : ''}
  </div>`;
}

/** PDF/로그 뷰어 위에 붙는 빌드 정보 + 다른 빌드로 이동 */
function buildPanel(t, bid) {
  const b = (t.builds || []).find((x) => x.id === bid);
  if (!b) return '';
  const all = (t.builds || []).filter((x) => x.pdf || x.log);
  return html`<div class="build-panel">
    ${buildRow(t, b, { actions: false })}
    ${all.length > 1 ? html`<div class="bp-hist"><span class="muted">${L('다른 빌드')}</span>${[...all].reverse().map((x) => html`<a class="bchip ${x.id === bid ? 'active' : ''} ${x.status}" href="#/artifact/${t.id}/${x.pdf || x.log}">${icon(x.status === 'ok' ? 'check' : 'x')}#${bnum(x)}</a>`)}</div>` : ''}
  </div>`;
}

function paperCard(t, s) {
  if (!t) return '';
  const arts = artsOf(t.id);
  const drafts = arts.filter((a) => isDraft(a) && !a.build).slice(0, 4);
  const figs = arts.filter((a) => a.kind === 'image' && a.path);
  const links = linksOf(t.id);
  const issues = (t.issues || []).filter((i) => i.status === 'open');
  const plan = t.plan || [];
  const now = taskNow(s);
  const sdot = (st) => html`<span class="sdot tone-${pick(STATUS, st, 'queued').tone}"></span>`;
  return html`<article class="card work-card">
    <div class="wc-head">
      <div class="wc-title">
        <div class="th-badges">${statusBadge(t.status)}${s.pending_approvals ? html`<span class="badge tone-amber">${icon('bell')}${L('승인§개수')} ${s.pending_approvals}</span>` : ''}${(t.tags || []).map((g) => html`<span class="badge">#${g}</span>`)}</div>
        <h3><a href="#/task/${t.id}"><span class="th-id">${t.id}</span>${t.title}</a></h3>
        ${now.text ? html`<div class="wc-now"><span class="lbl">${now.label}</span>${now.text}</div>` : ''}
        <div class="wc-meta">${agentLabel(t)} · ${L('업데이트')} ${ago(t.updated_at)}</div>
      </div>
      <div class="wc-prog"><div class="row"><span>${plan.length ? `${L('작성 계획')} ${plan.filter((p) => p.done).length}/${plan.length}` : L('진행률')}</span><b>${t.progress || 0}%</b></div>${progressBar(t, true)}</div>
    </div>
    <div class="wc-body">
      <div>
        <div class="wc-label"><span>${L('원고 구성 · 작성 계획')}</span></div>
        ${planList(t)}
      </div>
      <div>
        <div class="wc-label"><span>${L('컴파일된 PDF')}</span>${t.builds?.length ? html`<a href="#/task/${t.id}/builds">${L('빌드 기록')} ${t.builds.length}</a>` : ''}</div>
        ${buildBox(t)}
        <div class="wc-label"><span>${L('원고 파일')}</span>${drafts.length ? html`<a href="#/task/${t.id}/artifacts">${L('전체 결과물')}</a>` : ''}</div>
        ${drafts.length ? drafts.map((a) => html`<a class="mini-row" href="#/artifact/${t.id}/${a.id}">${icon(pick(ART_KIND, a.kind, 'file').icon)}<span class="t">${a.title}</span>${a.kind === 'latex' ? html`<span class="badge tone-teal">${L('문서 보기')}</span>` : ''}<span class="muted nowrap">${ago(a.created_at)}</span></a>`) : html`<div class="muted mini-empty">${L('아직 원고가 없습니다')}</div>`}
        <div class="wc-label"><span>${L('그림')} ${figs.length}</span></div>
        ${figs.length ? html`<div class="thumbs">${figs.slice(0, 8).map((a) => html`<a class="thumb-sm" href="#/artifact/${t.id}/${a.id}" title="${a.title}"><img src="${artifactUrl(t.id, a)}" alt="${a.title}" loading="lazy"></a>`)}</div>` : html`<div class="muted mini-empty">${L('아직 그림이 없습니다')}</div>`}
        <div class="wc-label"><span>${L('연결된 데이터 분석')}</span><a href="#/new?type=analysis&related=${t.id}">${icon('plus')} ${L('이 논문용 분석 지시')}</a></div>
        ${links.length ? html`<div>${links.map((l) => html`<a class="link-chip" href="#/task/${l.id}" title="${pick(STATUS, l.status, 'queued').label}">${sdot(l.status)}${l.id} ${l.title}</a>`)}</div>` : html`<div class="muted mini-empty">${L('연결된 분석이 없습니다')}</div>`}
        ${issues.length ? html`<div class="wc-label"><span>${L('열린 문제')} ${issues.length}</span></div>${issues.slice(0, 3).map((i) => html`<a class="mini-row" href="#/task/${t.id}/issues"><span class="sev-dot sev-${i.severity}"></span><span class="t">${i.title}</span></a>`)}` : ''}
      </div>
    </div>
    ${freshMini(t)}
  </article>`;
}

async function viewPapers({ q }) {
  const idx = state.index;
  const papers = idx.tasks.filter((t) => t.type === 'paper');
  const ids = new Set(papers.map((t) => t.id));
  const active = papers.filter((t) => ACTIVE.includes(t.status));
  const finished = papers.filter((t) => !ACTIVE.includes(t.status));
  await Promise.all(active.map((t) => loadTask(t.id)));
  const arts = idx.artifacts.filter((a) => ids.has(a.task_id));
  const g = PAPER_GROUPS[q.kind] ? q.kind : 'all';
  const pool = (k) => (k === 'all' ? topArts(arts) : arts); // 전체는 묶은 결과물만, 종류를 고르면 연관 결과물도
  const shown = pool(g).filter(PAPER_GROUPS[g].test);
  return html`
    ${sectionHead(L('논문 작성'), L('논문 원고 작성 과정과 원고 · 그림 · 표 등 결과물'), '#/new?type=paper')}
    ${sectionStats(papers, arts)}
    ${sectionAttention(ids)}
    <div class="dash-grid">
      <div>
        <h2 class="section-title">${L('작성 중인 논문')} <span class="muted">${active.length}</span></h2>
        ${active.length ? active.map((s) => paperCard(state.tasks.get(s.id), s)) : html`<div class="card empty">${icon('book')}<p>${L('작성 중인 논문이 없습니다')}</p><p><a href="#/new?type=paper">${L('논문 작성 지시하기')}</a></p></div>`}
        ${finished.length ? html`<h2 class="section-title" style="margin-top:24px">${L('완료된 논문 작업')} <span class="muted">${finished.length}</span></h2><div class="task-grid">${finished.map((t) => taskCard(t, { thumbs: true }))}</div>` : ''}
        <h2 class="section-title" style="margin-top:24px">${L('논문 결과물')} <span class="muted">${topArts(arts).length}</span></h2>
        <div class="chips" style="margin-bottom:12px">${Object.entries(PAPER_GROUPS).map(([k, v]) => html`<a class="chip ${g === k ? 'active' : ''}" href="#/papers${k === 'all' ? '' : '?kind=' + k}">${v.label} <span class="n">${pool(k).filter(v.test).length}</span></a>`)}</div>
        ${shown.length ? html`<div class="art-grid">${shown.map(artCard)}</div>` : html`<div class="card empty inline" style="padding:16px 18px">${L('해당하는 결과물이 없습니다')}</div>`}
      </div>
      ${sectionFeed(ids)}
    </div>`;
}

const ANALYSIS_FILTERS = translated({
  all: { label: '전체', test: () => true },
  analysis: { label: '데이터 분석', test: (t) => t.type === 'analysis' },
  visualization: { label: '시각화', test: (t) => t.type === 'visualization' },
  paper: { label: '논문용', test: (t) => linksOf(t.id).some((x) => x.type === 'paper') },
  active: { label: '활성', test: (t) => ACTIVE.includes(t.status) },
  done: { label: '완료', test: (t) => t.status === 'done' },
});

function viewAnalysis({ q }) {
  const idx = state.index;
  const all = idx.tasks.filter((t) => ANALYSIS_TYPES.includes(t.type));
  const allIds = new Set(all.map((t) => t.id));
  const f = ANALYSIS_FILTERS[q.f] ? q.f : 'all';
  const tasks = all.filter(ANALYSIS_FILTERS[f].test)
    .sort((a, b) => Number(!ACTIVE.includes(a.status)) - Number(!ACTIVE.includes(b.status)));
  const ids = new Set(tasks.map((t) => t.id));
  const arts = idx.artifacts.filter((a) => ids.has(a.task_id));
  const figs = arts.filter((a) => FIGURE_KINDS.includes(a.kind)); // 그림 모음에는 리포트에 묶인 그림도
  const others = topArts(arts).filter((a) => !FIGURE_KINDS.includes(a.kind));
  return html`
    ${sectionHead(L('데이터 분석'), L('데이터 · 그림 분석, 데이터 가시화, 논문에 쓰일 분석의 진행 과정과 결과물'), '#/new?type=analysis')}
    ${sectionStats(all, idx.artifacts.filter((a) => allIds.has(a.task_id)))}
    ${sectionAttention(allIds)}
    <div class="chips" style="margin-bottom:16px">${Object.entries(ANALYSIS_FILTERS).map(([k, v]) => html`<a class="chip ${f === k ? 'active' : ''}" href="#/analysis${k === 'all' ? '' : '?f=' + k}">${v.label} <span class="n">${all.filter(v.test).length}</span></a>`)}</div>
    <div class="dash-grid">
      <div>
        <h2 class="section-title">${L('분석 작업')} <span class="muted">${tasks.length}</span></h2>
        ${tasks.length ? html`<div class="task-grid">${tasks.map((t) => taskCard(t, { thumbs: true, links: true, fresh: true }))}</div>` : html`<div class="card empty">${icon('bar')}<p>${L('해당하는 분석 작업이 없습니다')}</p><p><a href="#/new?type=analysis">${L('데이터 분석 지시하기')}</a></p></div>`}
        <h2 class="section-title" style="margin-top:24px">${L('그림 · 시각화')} <span class="muted">${figs.length}</span></h2>
        ${figs.length ? html`<div class="art-grid gallery">${figs.map(artCard)}</div>` : html`<div class="card empty inline" style="padding:16px 18px">${L('아직 그림이 없습니다')}</div>`}
        <h2 class="section-title" style="margin-top:24px">${L('데이터 · 노트북 · 리포트')} <span class="muted">${others.length}</span></h2>
        ${others.length ? html`<div class="card">${others.map((a) => artRow(a.task_id, a, { showTask: true }))}</div>` : html`<div class="card empty inline" style="padding:16px 18px">${L('아직 결과물이 없습니다')}</div>`}
      </div>
      ${sectionFeed(ids)}
    </div>`;
}

// ---------------------------------------------------------------- 발표 자료 · 포스터 · 시각화 (여러 작업의 결과물을 모아 보기)
// 발표 자료 · 포스터 = PowerPoint 결과물 (한 장짜리 큰 판이면 포스터 — store._pptx_meta 의 pptx.poster),
// 시각화 = 분류 visual 결과물 (/visualize-doc 의 요약 · 도식). 미리보기는 같은 작업 · 같은 이름의 PDF 결과물
const fileStem = (n) => (n || '').replace(/\.[^.]+$/, '');
const newestFirst = (a, b) => tsNum(b.updated_at || b.created_at) - tsNum(a.updated_at || a.created_at);

function previewPdfOf(a) {
  return state.index.artifacts.filter((x) => x.task_id === a.task_id && x.kind === 'pdf' && x.path
    && fileStem(x.filename) === fileStem(a.filename)).sort(newestFirst)[0] || null;
}

const PAPER_SIZES = { '841x1189': 'A0', '594x841': 'A1', '420x594': 'A2', '1219x914': '48×36 in', '914x1219': '36×48 in' };
function paperSize(p) {
  const name = PAPER_SIZES[`${Math.min(p.w_mm, p.h_mm)}x${Math.max(p.w_mm, p.h_mm)}`]
    || PAPER_SIZES[`${p.w_mm}x${p.h_mm}`];
  const orient = p.w_mm > p.h_mm ? L('가로') : L('세로');
  return name ? `${name} ${orient}` : `${p.w_mm} × ${p.h_mm} mm`;
}

// 메뉴에서 새로 만들 때 · 유형을 고를 때 채우는 제목 · 지시 틀 — 화면 언어로 (지시의 언어가 작업 언어가 되어 AI 의 기록 · 결과물도 그 언어로)
const DECK_NEW = {
  slides: {
    type: 'slides',
    title: { ko: '발표 자료: ', en: 'Slides: ' },
    instruction: {
      ko: '/make-slides <발표할 논문 · 문서의 작업 번호(T-…) 또는 경로>\n\n- 발표 종류 · 길이: (예: 학회 15분, 그룹 미팅 10분)\n- 청중:\n- 언어:',
      en: '/make-slides <task ID (T-…) or path of the paper or document to present>\n\n- Talk type and length: (e.g. conference 15 min, group meeting 10 min)\n- Audience:\n- Language:',
    },
  },
  posters: {
    type: 'poster',
    title: { ko: '포스터: ', en: 'Poster: ' },
    instruction: {
      ko: '/make-poster <논문 · 문서의 작업 번호(T-…) 또는 경로>\n\n- 크기 · 방향: (예: A0 세로)\n- 학회 · 규정:',
      en: '/make-poster <task ID (T-…) or path of the paper or document>\n\n- Size and orientation: (e.g. A0 portrait)\n- Conference and its rules:',
    },
  },
  visuals: {
    type: 'visual',
    title: { ko: '문서 시각화: ', en: 'Visualize: ' },
    instruction: {
      ko: '/visualize-doc <문서의 작업 번호(T-…) 또는 경로>\n\n- 초점 (선택): (예: 방법 부분, 3장)',
      en: '/visualize-doc <task ID (T-…) or path of the document>\n\n- Focus (optional): (e.g. the methods, chapter 3)',
    },
  },
};
const uiLang = () => (getLang() === 'en' ? 'en' : 'ko');
const TYPE_DECK = { slides: 'slides', poster: 'posters', visual: 'visuals' };
/** 유형을 고르면 지시 내용이 비어 있을 때 채우는 틀 (화면 언어) */
const typeTemplate = (type) => (TYPE_DECK[type] ? DECK_NEW[TYPE_DECK[type]].instruction[uiLang()] : '');
const ALL_TEMPLATES = Object.values(DECK_NEW).flatMap((d) => Object.values(d.instruction));
const newHref = (k) => `#/new?type=${DECK_NEW[k].type}&title=${encodeURIComponent(DECK_NEW[k].title[uiLang()])}&instruction=${encodeURIComponent(DECK_NEW[k].instruction[uiLang()])}`;

function deckListItem(a, sel, route) {
  const p = a.pptx || {};
  return html`<a class="review-item ${a === sel ? 'active' : ''}" href="#/${route}/${a.task_id}/${a.id}">
    <div class="title">${a.title}</div>
    <div class="meta"><span>${a.task_id}</span>${p.slides ? html`<span>${p.poster ? paperSize(p) : L('{n}장', { n: p.slides })}</span>` : ''}${a.version > 1 ? html`<span class="badge tone-accent">v${a.version}</span>` : ''}${ago(a.updated_at || a.created_at)}</div>
    <div class="meta muted deck-task">${a.task_title}</div>
  </a>`;
}

function deckDetail(a, poster) {
  const pv = previewPdfOf(a);
  const p = a.pptx || {};
  const url = artifactUrl(a.task_id, a);
  return html`<section class="card deck-card">
    <div class="card-head"><h2>${icon(poster ? 'poster' : 'slides')} ${a.title}</h2>${a.version > 1 ? html`<span class="badge tone-accent">v${a.version}</span>` : ''}</div>
    <div class="card-body">
      <div class="deck-meta">
        <a href="#/task/${a.task_id}">${a.task_id} · ${a.task_title}</a>
        ${p.slides ? html`<span>${poster ? paperSize(p) : L('슬라이드 {n}장', { n: p.slides })}${poster ? '' : html` · ${paperSize(p)}`}</span>` : ''}
        ${a.size ? html`<span>${fmtBytes(a.size)}</span>` : ''}
        <span>${authorName(a.author)} · ${ago(a.updated_at || a.created_at)}</span>
      </div>
      <div class="deck-actions">
        ${url ? html`<a class="btn btn-primary btn-sm" href="${url}" download>${icon('download')} ${L('PowerPoint 내려받기')}</a>` : ''}
        ${pv ? html`<a class="btn btn-sm" href="${artifactUrl(pv.task_id, pv)}" target="_blank" rel="noopener">${icon('external')} ${L('미리보기 PDF 새 탭')}</a>` : ''}
        <a class="btn btn-sm" href="#/artifact/${a.task_id}/${a.id}">${icon('message')} ${L('결과물 화면 · 수정 요청')}</a>
      </div>
    </div>
    ${pv ? html`<iframe class="pdf-frame deck-pdf ${poster ? 'poster' : ''}" src="${artifactUrl(pv.task_id, pv)}#view=${poster ? 'Fit' : 'FitH'}" title="${pv.title || 'PDF'}"></iframe>`
      : html`<div class="deck-nopreview muted">${icon('info')} ${L('미리보기 PDF 가 없습니다 — 내려받아 PowerPoint 에서 여세요. (미리보기는 devtrack pptx --pdf 로 만든 같은 이름의 PDF 를 함께 올리면 보입니다)')}</div>`}
  </section>`;
}

/** 아직 결과물이 없는 발표 자료 · 포스터 · 문서 시각화 작업 — 목록 항목과 상세 */
function pendingItem(t, active, route) {
  const now = taskNow(t);
  return html`<a class="review-item ${active ? 'active' : ''}" href="#/${route}/${t.id}">
    <div class="title">${t.title}</div>
    <div class="meta">${statusBadge(t.status)}<span>${t.id}</span>${ago(t.updated_at)}</div>
    ${now.text ? html`<div class="meta bs-now">${now.text}</div>` : ''}
  </a>`;
}

function pendingDetail(t) {
  const now = taskNow(t);
  return html`<article class="card work-card" style="margin-bottom:0">
    <div class="wc-head">
      <div class="wc-title">
        <div class="th-badges">${statusBadge(t.status)}${typeBadge(t.type)}</div>
        <h3><a href="#/task/${t.id}"><span class="th-id">${t.id}</span>${t.title}</a></h3>
        ${now.text ? html`<div class="wc-now"><span class="lbl">${now.label}</span>${now.text}</div>` : ''}
        <div class="wc-meta">${agentLabel(t)} · ${L('업데이트')} ${ago(t.updated_at)}</div>
      </div>
      <div class="wc-prog"><div class="row"><span>${L('진행률')}</span><b>${t.progress || 0}%</b></div>${progressBar(t, true)}</div>
    </div>
    <div class="card-body muted">${icon('info')} ${L('아직 결과물이 없습니다 — AI 가 만들어 올리면 여기에 미리보기가 나옵니다.')} <a href="#/task/${t.id}">${L('작업 화면')}</a></div>
  </article>`;
}

async function viewDecks({ rest }, poster) {
  const route = poster ? 'posters' : 'slides';
  const title = poster ? L('포스터') : L('발표 자료');
  const sub = poster ? L('한 장짜리 PowerPoint 포스터 (A0 · A1 …) — /make-poster 스킬이 만듭니다')
    : L('PowerPoint 발표 자료와 미리보기 — /make-slides 스킬이 만듭니다');
  const head = html`<div class="page-head"><div><h1>${title}</h1><p class="sub">${sub}</p></div>
    <a class="btn btn-primary" href="${newHref(route)}">${icon('plus')} ${poster ? L('새 포스터') : L('새 발표 자료')}</a></div>`;
  const items = state.index.artifacts.filter((a) => a.kind === 'pptx' && a.path && !!a.pptx?.poster === poster).sort(newestFirst);
  const pend = state.index.tasks.filter((t) => t.type === (poster ? 'poster' : 'slides') && !items.some((a) => a.task_id === t.id))
    .sort((a, b) => tsNum(b.updated_at) - tsNum(a.updated_at));
  if (!items.length && !pend.length) {
    return html`${head}<div class="card empty">${icon(poster ? 'poster' : 'slides')}<p>${poster ? L('아직 포스터가 없습니다') : L('아직 발표 자료가 없습니다')}</p>
      <p class="muted">${poster ? L('논문 작업의 메시지 칸에 "A0 포스터 만들어 주세요" 라고 보내거나, 새 포스터로 지시하세요.')
        : L('논문 작업의 메시지 칸에 "학회 15분 발표 자료 만들어 주세요" 라고 보내거나, 새 발표 자료로 지시하세요.')}</p>
      <p><a href="${newHref(route)}">${poster ? L('새 포스터') : L('새 발표 자료')}</a> · <a href="#/guide/s9">${L('사용 방법')}</a></p></div>`;
  }
  const [tid, fid] = rest;
  const selPend = !fid && pend.find((t) => t.id === tid);
  const sel = selPend ? null : items.find((a) => a.task_id === tid && (!fid || a.id === fid)) || items[0] || null;
  const shownPend = selPend || (!sel && pend[0]);
  const noteTid = shownPend ? shownPend.id : sel?.task_id;
  const note = noteTid ? noteCard(await loadTask(noteTid), { fold: true }) : '';
  return html`${head}
    <div class="review-layout">
      <aside class="card review-list">${pend.map((t) => pendingItem(t, t === shownPend, route))}${items.map((a) => deckListItem(a, sel, route))}</aside>
      <div class="section-col">${shownPend ? pendingDetail(shownPend) : deckDetail(sel, poster)}${note}</div>
    </div>`;
}

function visualListItem(x, g) {
  const nf = x.arts.filter((a) => a.kind === 'image' && a.path).length;
  return html`<a class="review-item ${x === g ? 'active' : ''}" href="#/visuals/${x.tid}">
    <div class="title">${x.title}</div>
    <div class="meta"><span>${x.tid}</span><span>${L('요약 {d}개 · 도식 {f}개', { d: x.arts.length - nf, f: nf })}</span>${ago(x.arts[0].updated_at || x.arts[0].created_at)}</div>
  </a>`;
}

async function viewVisuals({ rest }) {
  const idx = state.index;
  const head = html`<div class="page-head"><div><h1>${L('문서 시각화')}</h1><p class="sub">${L('긴 논문 · 문서를 짜임새 있는 요약과 도식(모식도)으로 — /visualize-doc 스킬이 만든 결과물을 작업별로 봅니다')}</p></div>
    <a class="btn btn-primary" href="${newHref('visuals')}">${icon('plus')} ${L('새 시각화')}</a></div>`;
  const byTask = new Map();
  idx.artifacts.filter((a) => a.category === 'visual').forEach((a) => {
    if (!byTask.has(a.task_id)) byTask.set(a.task_id, []);
    byTask.get(a.task_id).push(a);
  });
  const groups = [...byTask.entries()].map(([tid, arts]) => ({ tid, arts: arts.sort(newestFirst), title: arts[0].task_title }))
    .sort((a, b) => newestFirst(a.arts[0], b.arts[0]));
  const pend = idx.tasks.filter((t) => t.type === 'visual' && !byTask.has(t.id)).sort((a, b) => tsNum(b.updated_at) - tsNum(a.updated_at));
  const selPend = pend.find((t) => t.id === rest[0]) || (!groups.length && pend[0]);
  if (selPend) {
    const pt = await loadTask(selPend.id);
    return html`${head}<div class="review-layout">
      <aside class="card review-list">${pend.map((t) => pendingItem(t, t === selPend, 'visuals'))}${groups.map((x) => visualListItem(x, null))}</aside>
      <div class="section-col">${pendingDetail(selPend)}${noteCard(pt, { fold: true })}</div></div>`;
  }
  if (!groups.length) {
    return html`${head}<div class="card empty">${icon('visual')}<p>${L('아직 시각화가 없습니다')}</p>
      <p class="muted">${L('논문 · 문서 리뷰 작업의 메시지 칸에서 시각화 요청을 보내면, AI 가 요약과 도식을 만들어 여기에 모읍니다.')}</p>
      <p><a href="${newHref('visuals')}">${L('새 시각화')}</a> · <a href="#/guide/s9">${L('사용 방법')}</a></p></div>`;
  }
  const g = groups.find((x) => x.tid === rest[0]) || groups[0];
  const gt = await loadTask(g.tid); // 요약 리포트를 화면 안에서 열려면 작업 상세가 필요 (mountArtifact) — 인계 메모 칸도
  const figs = g.arts.filter((a) => a.kind === 'image' && a.path).sort((a, b) => tsNum(a.created_at) - tsNum(b.created_at));
  const docs = g.arts.filter((a) => !(a.kind === 'image' && a.path));
  const report = docs.find((a) => a.kind === 'markdown') || docs.find((a) => a.kind === 'pdf');
  return html`${head}
    <div class="review-layout">
      <aside class="card review-list">${pend.map((t) => pendingItem(t, false, 'visuals'))}${groups.map((x) => visualListItem(x, g))}</aside>
      <div style="min-width:0;display:flex;flex-direction:column;gap:16px">
        <section class="card visual-panel">
          <div class="card-head"><h2>${icon('visual')} <a href="#/task/${g.tid}">${g.tid} · ${g.title}</a></h2></div>
          <div class="card-body">
            ${docs.length ? html`<div class="vp-docs">${docs.map((a) => html`<a class="btn btn-sm" href="#/artifact/${a.task_id}/${a.id}">${icon(pick(ART_KIND, a.kind, 'file').icon)} ${a.title}${a.version > 1 ? html` <span class="badge tone-accent">v${a.version}</span>` : ''}</a>`)}</div>` : ''}
            ${figs.length ? html`<div class="vp-figs">${figs.map((a) => html`<a class="vp-fig" href="#/artifact/${a.task_id}/${a.id}" title="${a.title}"><img src="${artifactUrl(a.task_id, a)}" alt="${a.title}" loading="lazy"><span>${a.title}${a.version > 1 ? html` <span class="badge tone-accent">v${a.version}</span>` : ''}</span></a>`)}</div>` : ''}
          </div>
        </section>
        ${report ? html`<section class="card"><div class="card-head"><h2>${icon('file-text')} ${report.title}</h2><a class="muted" href="#/artifact/${report.task_id}/${report.id}">${L('결과물 화면 · 수정 요청')}</a></div>
          <div data-av="${report.task_id}/${report.id}"></div></section>` : ''}
        ${noteCard(gt, { fold: true })}
      </div>
    </div>`;
}

// ---------------------------------------------------------------- 브레인스토밍
// 아이디어 노트(문서 결과물)를 읽고, AI 가 올린 선택지(--choices "I1=…")에서 이어갈 아이디어를 고르고,
// 의견을 보내고, 고른 아이디어로 새 작업을 지시하는 곳
const NOTE_KINDS = ['markdown', 'text', 'html', 'pdf'];

function bsListItem(t, sel) {
  const now = taskNow(t);
  return html`<a class="review-item ${t.id === sel ? 'active' : ''}" href="#/brainstorm/${t.id}">
    <div class="title">${t.title}</div>
    <div class="meta">${statusBadge(t.status)}<span>${t.id}</span>${ago(t.updated_at)}
      ${t.pending_approvals ? html`<span class="flag amber">${icon('bell')}${L('승인§개수')} ${t.pending_approvals}</span>` : ''}</div>
    ${now.text ? html`<div class="meta bs-now">${now.text}</div>` : ''}
  </a>`;
}

/** 지금까지 고른 아이디어 (결정된 선택 요청, 최근 것부터) */
function bsPicked(t) {
  const rounds = t.approvals.filter((a) => a.status === 'approved' && a.choices?.length && a.selected?.length).reverse();
  if (!rounds.length) return '';
  return html`<section class="card">
    <div class="card-head"><h2>${icon('check-circle')} ${L('고른 아이디어')}</h2></div>
    <div class="card-body bs-picked">${rounds.map((a) => {
      const byId = new Map(a.choices.map((c) => [c.id, c]));
      return html`<div class="bs-round">
        <div class="bs-round-head"><span>${a.title}</span><span class="muted">${ago(a.decided_at)}</span></div>
        <ul>${a.selected.map((id) => html`<li><span class="fid">${id}</span><span>${byId.get(id)?.label || id}</span></li>`)}</ul>
        ${a.comment ? html`<div class="bs-comment">${icon('message')}<span>${a.comment}</span></div>` : ''}
      </div>`;
    })}</div>
  </section>`;
}

async function viewBrainstorm({ rest }) {
  const idx = state.index;
  const head = sectionHead(L('브레인스토밍'), L('AI 와 함께 아이디어 · 연구 방향 · 실험 설계를 정리하고, 고른 아이디어를 실제 작업으로 이어 갑니다'), '#/new?type=brainstorm');
  const all = idx.tasks.filter((t) => t.type === 'brainstorm')
    .sort((a, b) => Number(!ACTIVE.includes(a.status)) - Number(!ACTIVE.includes(b.status)) || tsNum(b.updated_at) - tsNum(a.updated_at));
  if (!all.length) {
    return html`${head}<div class="card empty">${icon('bulb')}<p>${L('아직 브레인스토밍이 없습니다')}</p>
      <p class="muted">${L('주제와 조건을 적어 지시하면, AI 가 아이디어를 정리해 올리고 이어갈 아이디어를 웹에서 고를 수 있게 합니다.')}</p>
      <p><a href="#/new?type=brainstorm">${L('브레인스토밍 시작하기')}</a></p></div>`;
  }
  const [tid, fid] = rest;
  const sel = all.find((t) => t.id === tid) || all[0];
  const t = await loadTask(sel.id);
  const notes = t.artifacts.filter((a) => NOTE_KINDS.includes(a.kind)).reverse();
  const note = notes.find((a) => a.id === fid) || notes[0];
  const pending = t.approvals.filter((a) => a.status === 'pending');
  const links = linksOf(t.id);
  const figs = t.artifacts.filter((a) => a.kind === 'image' && a.path);
  const now = taskNow(sel);
  const sdot = (st) => html`<span class="sdot tone-${pick(STATUS, st, 'queued').tone}"></span>`;
  const allIds = new Set(all.map((x) => x.id));
  return html`${head}
    ${sectionStats(all, idx.artifacts.filter((a) => allIds.has(a.task_id)))}
    <div class="review-layout">
      <aside class="card review-list">${all.map((x) => bsListItem(x, sel.id))}</aside>
      <div style="min-width:0;display:flex;flex-direction:column;gap:16px">
        <article class="card work-card" style="margin-bottom:0">
          <div class="wc-head">
            <div class="wc-title">
              <div class="th-badges">${statusBadge(t.status)}${(t.tags || []).map((g) => html`<span class="badge">#${g}</span>`)}</div>
              <h3><a href="#/task/${t.id}"><span class="th-id">${t.id}</span>${t.title}</a></h3>
              ${now.text ? html`<div class="wc-now"><span class="lbl">${now.label}</span>${now.text}</div>` : ''}
              <div class="wc-meta">${agentLabel(t)} · ${L('업데이트')} ${ago(t.updated_at)}</div>
            </div>
            <div class="wc-prog"><div class="row"><span>${L('진행률')}</span><b>${t.progress || 0}%</b></div>${progressBar(t, true)}</div>
          </div>
          <div class="wc-body">
            <div>
              <div class="wc-label"><span>${L('주제 · 조건')}</span><a href="#/task/${t.id}">${L('작업 화면')}</a></div>
              ${t.instruction ? html`<div class="markdown-body compact">${raw(renderMarkdown(t.instruction))}</div>` : html`<div class="muted mini-empty">${L('지시 내용이 기록되지 않았습니다')}</div>`}
            </div>
            <div>
              <div class="wc-label"><span>${L('진행 계획')}</span></div>
              ${planList(t)}
              <div class="wc-label"><span>${L('연결된 작업')}</span><a href="#/new?related=${t.id}">${icon('plus')} ${L('이 아이디어로 작업 지시')}</a></div>
              ${links.length ? html`<div>${links.map((l) => html`<a class="link-chip" href="#/task/${l.id}" title="${pick(STATUS, l.status, 'queued').label}">${sdot(l.status)}${l.id} ${l.title}</a>`)}</div>` : html`<div class="muted mini-empty">${L('고른 아이디어로 새 작업을 지시하면 여기에 연결됩니다')}</div>`}
            </div>
          </div>
        </article>
        ${pending.map((a) => approvalCard(t, a, { skip: note ? [note.id] : [] }))}
        ${bsPicked(t)}
        ${note ? html`<section class="card" style="overflow:hidden">
          ${notes.length > 1 ? html`<div class="chips bs-notes">${notes.map((a) => html`<a class="chip ${a === note ? 'active' : ''}" href="#/brainstorm/${t.id}/${a.id}">${a.title}</a>`)}</div>` : ''}
          ${viewerHead(t, note)}
          <div data-av="${t.id}/${note.id}"></div>
        </section>` : html`<div class="card empty inline" style="padding:16px 18px">${L('아직 아이디어 노트가 없습니다')}</div>`}
        ${figs.length ? html`<section class="card"><div class="card-head"><h2>${icon('image')} ${L('그림')} ${figs.length}</h2></div>
          <div class="card-body"><div class="thumbs">${figs.slice(0, 12).map((a) => html`<a class="thumb-sm" href="#/artifact/${t.id}/${a.id}" title="${a.title}"><img src="${artifactUrl(t.id, a)}" alt="${a.title}" loading="lazy"></a>`)}</div></div></section>` : ''}
        ${noteCard(t, { fold: true })}
        ${feedbackBox(t, L('아이디어 · 의견 보내기'))}
      </div>
    </div>`;
}

// ---------------------------------------------------------------- 문서 리뷰
// 논문 · 보고서 · 제안서(PDF · Word · LaTeX)를 AI 가 리뷰한 결과: 문서 요약, 점검 영역별 평가, 보완 · 수정 항목(R1…),
// 리뷰 리포트(PDF)와 원본 문서를 한 화면에서 본다. 기록은 devtrack review --findings (doc · checks · strengths)
const DOC_VIEW_KINDS = ['pdf', 'markdown', 'text', 'html', 'latex', 'docx'];

function drListItem(t, sel) {
  const rs = t.review;
  const kind = rs?.doc?.kind ? pick(DOC_KIND, rs.doc.kind, 'other').label : '';
  const v = rs?.verdict ? VERDICT[rs.verdict] : null;
  return html`<a class="review-item ${t.id === sel ? 'active' : ''}" href="#/docreview/${t.id}">
    <div class="title">${t.title}</div>
    <div class="meta">${statusBadge(t.status)}<span>${t.id}</span>${ago(t.updated_at)}
      ${t.pending_approvals ? html`<span class="flag amber">${icon('bell')}${L('승인§개수')} ${t.pending_approvals}</span>` : ''}</div>
    ${kind || v ? html`<div class="meta">${kind ? html`<span class="badge">${kind}</span>` : ''}${v ? html`<span class="badge tone-${v.tone}">${v.label}</span>` : ''}</div>` : ''}
    ${rs?.total ? html`<div class="meta">${rs.open ? sevChips(rs.by_severity) : html`<span class="badge tone-green">${L('모두 처리됨')}</span>`}</div>` : ''}
  </a>`;
}

function docMeta(t, doc) {
  const bits = [];
  if (doc.kind) bits.push(html`<span class="badge tone-orange">${pick(DOC_KIND, doc.kind, 'other').label}</span>`);
  if (doc.authors) bits.push(html`<span>${icon('user')} ${doc.authors}</span>`);
  if (doc.pages) bits.push(html`<span>${L('{n}쪽', { n: doc.pages })}</span>`);
  if (doc.words) bits.push(html`<span>${L('{n}단어', { n: doc.words })}</span>`);
  if (doc.format) bits.push(html`<span>${doc.format}</span>`);
  const src = doc.source && t.artifacts.find((a) => a.id === doc.source);
  if (src) bits.push(html`<a href="#/docreview/${t.id}/${src.id}">${icon('file-text')} ${L('원본 보기')}</a>`);
  return bits.length ? html`<div class="pr-meta">${bits}</div>` : '';
}

function checkTable(checks) {
  return html`<ul class="dr-checks">${checks.map((c) => {
    const r = pick(CHECK_RATING, c.rating, 'na');
    return html`<li><span class="dr-area">${c.area}</span><span class="badge tone-${r.tone}">${icon(r.icon)}${r.label}</span>${c.note ? html`<span class="dr-note">${c.note}</span>` : ''}</li>`;
  })}</ul>`;
}

function docFindingItem(f) {
  const loc = f.location || (f.file ? `${f.file}${f.line ? `:${f.line}` : ''}` : '');
  return html`<li class="finding s-${f.status}">
    <span class="fid">${f.id}</span>
    <div class="f-body">
      <div class="f-head">${sevBadge(f.severity)}<span class="f-title">${f.title}</span>${f.status !== 'open' ? badge(FINDING_STATUS, f.status) : ''}</div>
      ${f.plain ? html`<div class="f-plain">${f.plain}</div>` : ''}
      ${f.quote || f.suggestion ? html`<div class="dr-edit">
        ${f.quote ? html`<div class="dr-quote"><span class="lbl">${L('원문')}</span><span class="txt">${f.quote}</span></div>` : ''}
        ${f.suggestion ? html`<div class="dr-sugg"><span class="lbl">${L('수정 제안')}</span><span class="txt">${f.suggestion}</span></div>` : ''}
      </div>` : ''}
      ${loc || f.category || f.confidence ? html`<div class="f-meta">${loc ? html`<span>${icon('file-text')} ${loc}</span>` : ''}${f.category ? html`<span>${f.category}</span>` : ''}${f.confidence ? html`<span>${L('확신도')} ${CONFIDENCE[f.confidence] || f.confidence}</span>` : ''}</div>` : ''}
    </div>
  </li>`;
}

function docReviewPanel(t) {
  const rv = t.review;
  if (!rv) return html`<div class="card empty inline" style="padding:16px 18px">${L('아직 리뷰 결과가 없습니다 — AI 가 문서를 읽고 요약 · 점검 결과를 올리면 여기에 표시됩니다')}</div>`;
  const doc = rv.doc || {};
  const all = rv.findings || [];
  const open = all.filter((f) => f.status === 'open');
  const by = {};
  open.forEach((f) => { by[f.severity] = (by[f.severity] || 0) + 1; });
  const v = rv.verdict ? pick(VERDICT, rv.verdict) : null;
  const main = all.filter((f) => f.severity !== 'nit');
  const nits = all.filter((f) => f.severity === 'nit');
  const nitsOpen = nits.filter((f) => f.status === 'open').length;
  return html`<section class="card review-sum">
    <div class="card-head"><h2>${icon('file-search')} ${L('리뷰 결과 한눈에 보기')}</h2><span class="muted" style="font-size:12.5px">${ago(rv.updated_at)}</span></div>
    <div class="card-body">
      ${doc.title ? html`<div class="pr-title">${doc.title}</div>` : ''}
      ${docMeta(t, doc)}
      ${doc.purpose || doc.audience ? html`<dl class="kv dr-purpose">
        ${doc.purpose ? html`<dt>${L('문서의 목적')}</dt><dd>${doc.purpose}</dd>` : ''}
        ${doc.audience ? html`<dt>${L('읽는 사람')}</dt><dd>${doc.audience}</dd>` : ''}
      </dl>` : ''}
      ${v || rv.summary ? html`<div class="rv-verdict">
        ${v ? html`<div class="rv-v"><span class="badge tone-${v.tone}">${icon(v.icon)} ${L('리뷰 의견')}: ${v.label}</span></div>` : ''}
        ${rv.summary ? html`<div class="markdown-body compact">${raw(renderMarkdown(rv.summary))}</div>` : ''}
      </div>` : ''}
      ${doc.synopsis ? html`<div class="dr-block"><div class="wc-label"><span>${L('문서 요약')}</span></div><div class="markdown-body compact">${raw(renderMarkdown(doc.synopsis))}</div></div>` : ''}
      ${rv.checks?.length ? html`<div class="dr-block"><div class="wc-label"><span>${L('점검 영역')}</span></div>${checkTable(rv.checks)}</div>` : ''}
      ${rv.strengths?.length ? html`<div class="dr-block"><div class="wc-label"><span>${L('잘된 점')}</span></div>
        <ul class="dr-strengths">${rv.strengths.map((x) => html`<li>${icon('check')}<span>${x}</span></li>`)}</ul></div>` : ''}
      <div class="dr-block">
        <div class="wc-label"><span>${L('보완 · 수정할 부분')}</span></div>
        <div class="sev-row"><span class="lbl">${L('남은 항목 {n}개', { n: open.length })}</span>${sevChips(by, { empty: all.length ? html`<span class="badge tone-green">${icon('check')} ${L('모두 처리됨')}</span>` : '' })}</div>
        ${main.length ? html`<ul class="finding-list">${main.map(docFindingItem)}</ul>` : ''}
        ${nits.length ? html`<details class="dr-nits" data-key="dr-nits:${t.id}" ${main.length ? '' : raw('open')}>
          <summary>${icon('chev', 'chev')} ${L('사소한 항목 (문장 · 맞춤법 등) {n}개', { n: nits.length })}${nitsOpen !== nits.length ? html` <span class="muted">· ${L('남은 항목 {n}개', { n: nitsOpen })}</span>` : ''}</summary>
          <ul class="finding-list">${nits.map(docFindingItem)}</ul>
        </details>` : ''}
        ${all.length ? '' : html`<div class="muted mini-empty">${L('아직 검토 항목이 없습니다')}</div>`}
      </div>
    </div>
  </section>`;
}

/** 리포트(PDF 먼저) → 그 밖의 결과 문서 → 검토할 문서(원본) 순서 */
function drDocs(t) {
  const docs = t.artifacts.filter((a) => DOC_VIEW_KINDS.includes(a.kind) && !isBuildLog(a) && !a.figure);
  const rank = (a) => (a.category === 'review' ? (a.kind === 'pdf' ? 0 : 1) : a.category === 'source' ? 3 : 2);
  return docs.map((a, i) => [a, i]).sort((x, y) => rank(x[0]) - rank(y[0]) || y[1] - x[1]).map(([a]) => a);
}

async function viewDocReview({ rest }) {
  const idx = state.index;
  const head = sectionHead(L('문서 리뷰'), L('논문 · 보고서 · 제안서(PDF · Word · LaTeX)를 AI 가 읽고 요약 · 보완할 점 · 논리 · 문장을 점검한 리뷰'), '#/new?type=docreview');
  const all = idx.tasks.filter((t) => t.type === 'docreview')
    .sort((a, b) => Number(!ACTIVE.includes(a.status)) - Number(!ACTIVE.includes(b.status)) || tsNum(b.updated_at) - tsNum(a.updated_at));
  if (!all.length) {
    return html`${head}<div class="card empty">${icon('file-search')}<p>${L('아직 문서 리뷰가 없습니다')}</p>
      <p class="muted">${L('검토할 문서의 경로와 목적을 적어 지시하면, AI 가 문서를 요약하고 보완 · 수정할 부분을 PDF 리포트로 올립니다.')}</p>
      <p><a href="#/new?type=docreview">${L('문서 리뷰 맡기기')}</a></p></div>`;
  }
  const [tid, fid] = rest;
  const sel = all.find((t) => t.id === tid) || all[0];
  const t = await loadTask(sel.id);
  const docs = drDocs(t);
  const cur = docs.find((a) => a.id === fid) || docs[0];
  const sources = t.artifacts.filter((a) => a.category === 'source' && !a.figure);
  const figures = t.artifacts.filter((a) => a.figure);  // 심사에 붙은 원고 그림 — 한 줄로 묶어 보여 준다
  const pending = t.approvals.filter((a) => a.status === 'pending');
  const now = taskNow(sel);
  const allIds = new Set(all.map((x) => x.id));
  const tabLabel = (a) => (a.category === 'source' ? `${L('원본')} · ${a.title}` : a.title);
  return html`${head}
    ${sectionStats(all, idx.artifacts.filter((a) => allIds.has(a.task_id)))}
    <div class="review-layout">
      <aside class="card review-list">${all.map((x) => drListItem(x, sel.id))}</aside>
      <div style="min-width:0;display:flex;flex-direction:column;gap:16px">
        <article class="card work-card" style="margin-bottom:0">
          <div class="wc-head">
            <div class="wc-title">
              <div class="th-badges">${statusBadge(t.status)}${(t.tags || []).map((g) => html`<span class="badge">#${g}</span>`)}</div>
              <h3><a href="#/task/${t.id}"><span class="th-id">${t.id}</span>${t.title}</a></h3>
              ${now.text ? html`<div class="wc-now"><span class="lbl">${now.label}</span>${now.text}</div>` : ''}
              <div class="wc-meta">${agentLabel(t)} · ${L('업데이트')} ${ago(t.updated_at)}</div>
            </div>
            <div class="wc-prog"><div class="row"><span>${L('진행률')}</span><b>${t.progress || 0}%</b></div>${progressBar(t, true)}</div>
          </div>
          <div class="wc-body">
            <div>
              <div class="wc-label"><span>${L('검토 요청')}</span><a href="#/task/${t.id}">${L('작업 화면')}</a></div>
              ${t.instruction ? html`<div class="markdown-body compact">${raw(renderMarkdown(t.instruction))}</div>` : html`<div class="muted mini-empty">${L('지시 내용이 기록되지 않았습니다')}</div>`}
            </div>
            <div>
              <div class="wc-label"><span>${L('진행 계획')}</span></div>
              ${planList(t)}
              <div class="wc-label"><span>${L('검토할 문서')}</span></div>
              ${sources.length ? sources.map((a) => html`<a class="mini-row" href="#/docreview/${t.id}/${a.id}">${icon(pick(ART_KIND, a.kind, 'file').icon)}<span class="t">${a.title}</span><span class="badge">${pick(ART_KIND, a.kind, 'file').label}</span>${a.version > 1 ? html`<span class="badge tone-accent">v${a.version}</span>` : ''}</a>`)
                : html`<div class="muted mini-empty">${L('AI 가 원본 문서를 올리면 여기에 표시됩니다')}</div>`}
              ${figures.length ? html`<a class="mini-row" href="#/task/${t.id}/artifacts">${icon('image')}<span class="t">${L('원고 그림 {n}개', { n: figures.length })}</span>${figures.some((a) => a.version > 1) ? html`<span class="badge tone-accent">${L('바뀐 적 있는 그림 {n}', { n: figures.filter((a) => a.version > 1).length })}</span>` : ''}</a>` : ''}
            </div>
          </div>
        </article>
        ${pending.map((a) => approvalCard(t, a, { skip: cur ? [cur.id] : [] }))}
        ${docReviewPanel(t)}
        ${cur ? html`<section class="card" style="overflow:hidden">
          ${docs.length > 1 ? html`<div class="chips bs-notes">${docs.map((a) => html`<a class="chip ${a === cur ? 'active' : ''}" href="#/docreview/${t.id}/${a.id}">${tabLabel(a)}</a>`)}</div>` : ''}
          ${viewerHead(t, cur)}
          <div data-av="${t.id}/${cur.id}"></div>
        </section>` : html`<div class="card empty inline" style="padding:16px 18px">${L('아직 리뷰 리포트나 문서가 없습니다')}</div>`}
        ${noteCard(t, { fold: true })}
        ${feedbackBox(t, L('리뷰에 대한 의견 보내기'))}
      </div>
    </div>`;
}

// ---------------------------------------------------------------- 코드 개발
const CODE_ART_KINDS = ['code', 'diff'];
const CODE_FILTERS = translated({
  all: { label: '전체', test: () => true },
  active: { label: '활성', test: (t) => ACTIVE.includes(t.status) },
  approval: { label: '승인 대기', test: (t) => t.pending_approvals > 0 },
  done: { label: '완료', test: (t) => t.status === 'done' },
});

function viewCode({ q }) {
  const idx = state.index;
  const all = idx.tasks.filter((t) => t.type === 'code');
  const allIds = new Set(all.map((t) => t.id));
  const f = CODE_FILTERS[q.f] ? q.f : 'all';
  const tasks = all.filter(CODE_FILTERS[f].test)
    .sort((a, b) => Number(!ACTIVE.includes(a.status)) - Number(!ACTIVE.includes(b.status)));
  const ids = new Set(tasks.map((t) => t.id));
  const arts = topArts(idx.artifacts.filter((a) => ids.has(a.task_id)));
  const changes = arts.filter((a) => CODE_ART_KINDS.includes(a.kind));
  const others = arts.filter((a) => !CODE_ART_KINDS.includes(a.kind));
  const commits = commitsOf(ids);
  const none = (msg) => html`<div class="card empty inline" style="padding:16px 18px">${msg}</div>`;
  return html`
    ${sectionHead(L('코드 개발'), L('코드 작성 · 수정 작업의 진행 과정, 커밋 승인과 반영된 커밋, 코드 · 변경사항'), '#/new?type=code')}
    ${sectionStats(all, idx.artifacts.filter((a) => allIds.has(a.task_id)))}
    ${sectionAttention(allIds)}
    <div class="chips" style="margin-bottom:16px">${Object.entries(CODE_FILTERS).map(([k, v]) => html`<a class="chip ${f === k ? 'active' : ''}" href="#/code${k === 'all' ? '' : '?f=' + k}">${v.label} <span class="n">${all.filter(v.test).length}</span></a>`)}</div>
    <div class="dash-grid">
      <div>
        <h2 class="section-title">${L('코드 작업')} <span class="muted">${tasks.length}</span></h2>
        ${tasks.length ? html`<div class="task-grid">${tasks.map((t) => taskCard(t, { repo: true, fresh: true }))}</div>` : html`<div class="card empty">${icon('code')}<p>${L('해당하는 코드 작업이 없습니다')}</p><p><a href="#/new?type=code">${L('코드 개발 지시하기')}</a></p></div>`}
        <h2 class="section-title" style="margin-top:24px">${L('반영된 커밋')} <span class="muted">${commits.length}</span></h2>
        ${commits.length ? html`<section class="card"><div class="card-body"><ul class="timeline">${commits.map((e) => timelineItem(e, { taskLink: true }))}</ul></div></section>` : none(L('아직 반영된 커밋이 없습니다 — 커밋 승인 요청을 승인하면 여기에 표시됩니다'))}
        <h2 class="section-title" style="margin-top:24px">${L('코드 · 변경사항')} <span class="muted">${changes.length}</span></h2>
        ${changes.length ? html`<div class="card">${changes.map((a) => artRow(a.task_id, a, { showTask: true }))}</div>` : none(L('아직 코드 · 변경사항 결과물이 없습니다'))}
        ${others.length ? html`<h2 class="section-title" style="margin-top:24px">${L('리포트 · 기타 결과물')} <span class="muted">${others.length}</span></h2>
        <div class="card">${others.map((a) => artRow(a.task_id, a, { showTask: true }))}</div>` : ''}
      </div>
      ${sectionFeed(ids)}
    </div>`;
}

// ====================================================================== 화면: 결과물
const ART_GROUPS = translated({
  all: { label: '전체', test: () => true },
  doc: { label: '문서', test: (a) => ['markdown', 'pdf', 'text', 'latex', 'docx', 'pptx'].includes(a.kind) },
  code: { label: '코드 · 변경사항', test: (a) => ['code', 'diff'].includes(a.kind) },
  figure: { label: '그림 · 시각화', test: (a) => ['image', 'html'].includes(a.kind) },
  data: { label: '데이터 · 노트북', test: (a) => ['csv', 'notebook'].includes(a.kind) },
  review: { label: '리뷰', test: (a) => a.category === 'review' },
  visual: { label: '시각화', test: (a) => a.category === 'visual' },
  link: { label: '링크 · 기타', test: (a) => ['link', 'file'].includes(a.kind) },
});

function viewArtifacts({ q }) {
  const all = state.index.artifacts;
  const tops = topArts(all);
  const pool = (k) => (k === 'all' ? tops : all); // 전체는 묶은 결과물만, 종류를 고르면 연관 결과물도
  const g = ART_GROUPS[q.kind] ? q.kind : 'all';
  const items = pool(g).filter(ART_GROUPS[g].test);
  return html`
    <div class="page-head"><div><h1>${L('결과물')}</h1><p class="sub">${L('코드 변경, 리포트, 그림, 데이터 등 에이전트가 만든 모든 결과물')}</p></div></div>
    <div class="filter-bar"><div class="chips">${Object.entries(ART_GROUPS).map(([k, v]) => html`<a class="chip ${g === k ? 'active' : ''}" href="#/artifacts${k === 'all' ? '' : '?kind=' + k}">${v.label} <span class="n">${pool(k).filter(v.test).length}</span></a>`)}</div>${artTools()}</div>
    ${g === 'all' && all.length > tops.length ? html`<div class="art-tools">${kidsNote(all.length - tops.length)}</div>` : ''}
    ${items.length ? artCollection(items) : html`<div class="card empty">${icon('package')}<p>${L('결과물이 없습니다')}</p></div>`}`;
}

async function viewArtifact({ rest }) {
  const [tid, fid] = rest;
  const t = await loadTask(tid);
  const art = t.artifacts.find((a) => a.id === fid);
  if (!art) return viewNotFound();
  const linked = t.approvals.filter((a) => (a.artifacts || []).includes(art.id));
  const parent = art.parent ? t.artifacts.find((a) => a.id === art.parent) : null;
  const kids = t.artifacts.filter((a) => a.parent === art.id);
  return html`
    <div class="crumbs"><a href="${sectionHref(t)}">${SECTION_LABEL[SECTION_OF_TYPE[t.type] || 'tasks']}</a><span>/</span><a href="#/task/${t.id}">${t.id}</a><span>/</span><a href="#/task/${t.id}/artifacts">${L('결과물')}</a><span>/</span>${parent ? html`<a class="mono" href="#/artifact/${t.id}/${parent.id}">${parent.id}</a><span>/</span>` : ''}<span class="mono">${art.id}</span></div>
    ${parent ? groupNav(t, art, parent) : ''}
    <section class="card" style="overflow:hidden">
      ${viewerHead(t, art)}
      ${art.build ? buildPanel(t, art.build) : ''}
      ${art.description ? html`<div class="card-body markdown-body compact" style="border-bottom:1px solid var(--border)">${raw(renderMarkdown(art.description))}</div>` : ''}
      <div data-av="${t.id}/${art.id}"></div>
    </section>
    ${kids.length ? html`<section class="card art-kids">
      <div class="card-head"><h2>${icon('clip')} ${L('연관 결과물')} <span class="muted">${kids.length}</span></h2><span class="muted kids-sub">${L('이 결과물과 함께 만든 그림 · 표 · 스크립트')}</span></div>
      ${kids.map((a) => artRow(t.id, a, { thumb: true, inGroup: true }))}
    </section>` : ''}
    ${linked.length ? html`<h2 class="section-title" style="margin-top:22px">${L('연결된 승인 요청')}</h2>${linked.map((a) => approvalCard(t, a, { skip: [art.id] }))}` : ''}
    <div class="art-feedback">${feedbackBox(t, L('결과물 수정 요청 · 추가 지시'), { artifact: art })}</div>`;
}

/** 연관 결과물 화면 위: 묶은 결과물(리포트)로 돌아가기와 같은 묶음의 이전 · 다음 */
function groupNav(t, art, parent) {
  const sibs = t.artifacts.filter((a) => a.parent === parent.id);
  const i = sibs.findIndex((a) => a.id === art.id);
  const prev = sibs[i - 1];
  const next = sibs[i + 1];
  const step = (a, label, ic) => (a ? html`<a class="btn btn-sm" href="#/artifact/${t.id}/${a.id}" title="${a.title}">${ic === 'prev' ? html`${icon('chev', 'flip')} ${label}` : html`${label} ${icon('chev')}`}</a>`
    : html`<span class="btn btn-sm" aria-disabled="true">${ic === 'prev' ? html`${icon('chev', 'flip')} ${label}` : html`${label} ${icon('chev')}`}</span>`);
  return html`<nav class="group-nav" aria-label="${L('묶은 결과물')}">
    <span class="gn-lbl">${icon('clip')} ${L('묶은 결과물')}</span>
    <a class="gn-up" href="#/artifact/${t.id}/${parent.id}"><span class="mono">${parent.id}</span> ${parent.title}</a>
    <span class="gn-pos">${L('연관 결과물')} ${i + 1} / ${sibs.length}</span>
    <span class="gn-step">${step(prev, L('이전'), 'prev')}${step(next, L('다음'), 'next')}</span>
  </nav>`;
}

// ====================================================================== 화면: 활동 기록
const ACT_FILTERS = translated({
  all: { label: '전체', test: () => true },
  step: { label: '진행', test: (e) => ['step', 'success', 'status', 'info'].includes(e.kind) },
  issue: { label: '문제 · 오류', test: (e) => ['issue', 'error', 'warning'].includes(e.kind) },
  approval: { label: '승인 · 결정', test: (e) => ['approval', 'decision'].includes(e.kind) },
  commit: { label: '커밋', test: (e) => e.kind === 'commit' },
  artifact: { label: '결과물', test: (e) => e.kind === 'artifact' },
  user: { label: '사용자', test: (e) => e.author === 'user' },
});

function viewActivity({ q }) {
  const f = ACT_FILTERS[q.f] ? q.f : 'all';
  const items = state.index.activity.filter(ACT_FILTERS[f].test);
  const groups = [];
  const today = new Date().toDateString();
  const yest = new Date(Date.now() - 86400000).toDateString();
  for (const e of items) {
    const d = new Date(e.ts);
    const key = d.toDateString();
    const label = key === today ? L('오늘') : key === yest ? L('어제') : d.toLocaleDateString(locale(), { month: 'long', day: 'numeric', weekday: 'short' });
    if (!groups.length || groups[groups.length - 1].key !== key) groups.push({ key, label, items: [] });
    groups[groups.length - 1].items.push(e);
  }
  return html`
    <div class="page-head"><div><h1>${L('활동 기록')}</h1><p class="sub">${L('모든 작업의 진행 기록 (최근 300건)')}</p></div></div>
    <div class="filter-bar"><div class="chips">${Object.entries(ACT_FILTERS).map(([k, v]) => html`<a class="chip ${f === k ? 'active' : ''}" href="#/activity${k === 'all' ? '' : '?f=' + k}">${v.label}</a>`)}</div></div>
    ${groups.length ? groups.map((g) => html`
      <h2 class="section-title" style="margin-top:18px">${g.label} <span class="muted">${g.items.length}</span></h2>
      <section class="card"><div class="card-body"><ul class="timeline">${g.items.map((e) => timelineItem(e, { taskLink: true }))}</ul></div></section>`)
    : html`<div class="card empty">${L('기록이 없습니다')}</div>`}`;
}

// ====================================================================== 화면: 새 작업 지시
function viewNewTask({ q = {} } = {}) {
  const type = TYPES[q.type] ? q.type : 'code';
  const tasks = [...state.index.tasks].sort((a, b) => Number(b.type === 'paper') - Number(a.type === 'paper'));
  const rel = parseTaskIds(q.related).ids.filter((id) => tasks.some((t) => t.id === id)); // ?related=T-0005,T-0008
  return html`
    <div class="crumbs"><a href="#/tasks">${L('작업')}</a><span>/</span><span>${L('새 작업 지시')}</span></div>
    <div class="page-head"><div><h1>${L('새 작업 지시')}</h1><p class="sub">${L('AI 에이전트에게 맡길 작업을 적어주세요. 에이전트는 진행 상황을 기록하고, 확인이 필요하면 알림으로 요청합니다.')}</p></div></div>
    ${state.mode !== 'live' ? html`<div class="alert alert-info">${icon('info')}<div class="alert-body"><b>${L('정적 모드')}</b><p>${L('등록을 누르면 담당 AI 세션에 붙여넣을 지시문이 만들어집니다.')}</p></div></div>` : ''}
    <form id="new-task-form" class="card card-pad" style="max-width:820px" autocomplete="off">
      <p class="form-note" data-draft-note hidden>${icon('edit')} ${L('쓰던 지시를 되살렸습니다')} <button type="button" class="btn btn-ghost btn-sm" data-action="draft-clear">${L('지우고 새로 쓰기')}</button></p>
      <label class="field"><span>${L('작업 제목')} *</span><input type="text" name="title" required maxlength="200" value="${q.title || ''}" placeholder="${L('예: 논문 4장 실험 결과 그림 정리 및 LaTeX 표 작성')}"></label>
      <div class="field-row">
        <label class="field"><span>${L('작업 유형')}</span><select name="type">${Object.entries(TYPES).map(([k, v]) => html`<option value="${k}" ${k === type ? raw('selected') : ''}>${v.label}</option>`)}</select><small data-type-skill ${TYPE_SKILL[type] ? '' : raw('hidden')}>${typeSkillNote(type)}</small></label>
        ${agentField(LS.get('newAgent', 'Claude'))}
        <label class="field"><span>${L('우선순위')}</span><select name="priority"><option value="normal">${L('보통')}</option><option value="high">${L('높음')}</option><option value="low">${L('낮음')}</option></select></label>
      </div>
      ${orchestrateField()}
      ${dedicatedField(false)}
      ${listenersSummary()}
      ${modelFields(LS.get('newAgent', 'Claude'))}
      <div class="field-row" data-type-only="docreview" ${type === 'docreview' ? '' : raw('hidden')}>
        <label class="field" style="flex:2"><span>${L('검토할 문서 경로')}</span><input type="text" name="doc_path" placeholder="~/Documents/proposal_v3.docx"><small>${L('PDF · Word(.docx) · LaTeX(.tex) — AI 가 일하는 컴퓨터의 경로')}</small></label>
        <label class="field"><span>${L('문서 종류')}</span><select name="doc_kind">${Object.entries(DOC_KIND).map(([k, v]) => html`<option value="${k}">${v.label}</option>`)}</select></label>
      </div>
      <label class="field" data-type-only="docreview" ${type === 'docreview' ? '' : raw('hidden')}><span>${L('문서의 목적 · 제출처')}</span><input type="text" name="doc_purpose" placeholder="${L('예: 학술지 투고 전 점검, 연구 과제 제안서 심사 대비, 연차 보고서 제출')}"><small>${L('목적에 맞게 잘 썼는지를 기준으로 리뷰합니다')}</small></label>
      <div class="field-row" data-type-hide="docreview" ${type === 'docreview' ? raw('hidden') : ''}>
        <label class="field"><span>${L('대상 저장소 경로')}</span><input type="text" name="repo" placeholder="/ccs/home/user/project"><small>${L('코드 작업일 때 결과를 커밋할 저장소')}</small></label>
        <label class="field"><span>${L('브랜치')}</span><input type="text" name="branch" placeholder="${L('(현재 브랜치)')}"></label>
      </div>
      ${reviewFields(type)}
      <div class="field rel-field"><span class="field-label">${L('관련 작업 (선택)')}</span>
        <div class="rel-pick">
          <select data-rel-add aria-label="${L('목록에서 관련 작업 추가')}"><option value="">${L('목록에서 고르기…')}</option>${tasks.map((t) => html`<option value="${t.id}" ${rel.includes(t.id) ? raw('disabled') : ''}>${t.id} · ${pick(TYPES, t.type).label} · ${t.title}</option>`)}</select>
          <input type="text" name="related" value="${rel.join(', ')}" placeholder="T-0001, T-0002" aria-label="${L('관련 작업 번호')}" spellcheck="false">
        </div>
        <div class="rel-chips" data-rel-chips ${rel.length ? '' : raw('hidden')}>${rel.map((id) => relChip(id))}</div>
        <small>${L('목록에서 여러 개를 차례로 고르거나 작업 번호를 직접 적으세요 (쉼표 · ; · 띄어쓰기로 구분, 3 = T-0003). 예: 논문에 쓸 데이터 분석이라면 그 논문 작업을 고르세요 — 논문 작성 화면에 연결되어 표시됩니다.')}</small>
      </div>
      <label class="field"><span>${L('지시 내용')}</span><textarea name="instruction" rows="9" placeholder="${L('무엇을, 어떤 기준으로 해야 하는지 구체적으로 적어주세요. (markdown 지원)\n\n- 목표:\n- 참고 자료:\n- 완료 기준:\n- 승인이 필요한 시점:')}">${q.instruction || typeTemplate(type)}</textarea></label>
      <div style="display:flex;gap:8px;justify-content:flex-end">
        <a class="btn btn-ghost" href="#/tasks">${L('취소')}</a>
        <button class="btn btn-primary" type="submit">${icon('send')} ${state.mode === 'live' ? L('작업 지시 등록') : L('지시문 만들기')}</button>
      </div>
    </form>`;
}

const AGENTS = [['Claude', 'Claude'], ['Codex', 'Codex'], ['Muse', 'Muse'], ['Gemini', 'Gemini'], ['누구나', '누구나 (먼저 시작한 AI)']];
const REVIEWERS = AGENTS.filter(([v]) => !isUnassigned(v) && v !== 'Muse'); // Muse 는 판정을 기록할 수 없다 (store._norm_review_plan)
const REVIEW_TYPES = ['code', 'paper']; // 리뷰 반복을 정할 수 있는 작업 유형 (논문은 저널 심사)

/** 코드 작업의 '리뷰 받기' 칸: 끝나면 다른 AI 에게 리뷰받고, 수정이 필요하면 고친 뒤 다시 리뷰 (최대 횟수까지) */
function reviewFields(type) {
  const last = LS.get('newReviewer', '');
  const same = !!last && String(LS.get('newAgent', 'Claude')).toLowerCase() === last.toLowerCase();
  const on = REVIEW_TYPES.includes(type);
  return html`<div class="review-fields" data-type-in="${REVIEW_TYPES.join(' ')}" data-review-fields ${on ? '' : raw('hidden')}>
    <div class="field-row">
      <label class="field"><span data-type-only="code" ${type === 'paper' ? raw('hidden') : ''}>${L('리뷰 받기 (선택)')}</span><span data-type-only="paper" ${type === 'paper' ? '' : raw('hidden')}>${L('심사 받기 (선택)')}</span><select name="review_by">
        <option value="">${L('안 받음')}</option>${REVIEWERS.map(([v, label]) => html`<option value="${v}" ${v === last ? raw('selected') : ''}>${L(label)}</option>`)}
      </select></label>
      <label class="field"><span data-type-only="code" ${type === 'paper' ? raw('hidden') : ''}>${L('리뷰 최대 횟수')}</span><span data-type-only="paper" ${type === 'paper' ? '' : raw('hidden')}>${L('심사 최대 횟수')}</span><select name="review_rounds">${[1, 2, 3, 4, 5].map((n) => html`<option value="${n}" ${n === 3 ? raw('selected') : ''}>${L('{n}번', { n })}</option>`)}</select></label>
    </div>
    <div data-review-model ${last ? '' : raw('hidden')}>${modelFields(last || 'Codex', '', '', { prefix: 'review_', label: type === 'paper' ? L('심사위원 모델 (선택)') : L('리뷰어 모델 (선택)') })}</div>
    <div class="field-row" data-type-only="paper" ${type === 'paper' ? '' : raw('hidden')}>
      <label class="field" style="flex:2"><span>${L('심사할 원고')}</span><input type="text" name="review_doc" placeholder="paper/main.tex · draft.docx" spellcheck="false"><small>${L('LaTeX 본문(.tex, 불러오는 파일까지) · Word · PDF · Markdown. 저장소 기준 상대 경로도 됩니다. 비워 두면 AI 가 심사를 요청할 때 정합니다.')}</small></label>
      <label class="field"><span>${L('투고처 (저널)')}</span><input type="text" name="review_venue" placeholder="${L('예: Journal of Fluid Mechanics')}"></label>
    </div>
    <small class="mf-note" data-type-only="code" ${type === 'paper' ? raw('hidden') : ''}>${L('개발이 끝나면 이 AI 가 변경된 코드(빌드 결과물 제외)를 리뷰합니다. 수정이 필요하면 담당 AI 가 고친 뒤 다시 리뷰받고, 통과하면 커밋 승인을 요청합니다. 두 AI 가 모두 켜져 있어야 저절로 이어집니다.')}</small>
    <small class="mf-note" data-type-only="paper" ${type === 'paper' ? '' : raw('hidden')}>${L('원고를 다 쓰면 이 AI 가 투고처의 심사위원 관점으로 심사합니다 (판정: 게재 가능 · 소폭 수정 · 대폭 수정 · 게재 불가). 수정이 필요하면 담당 AI 가 원고를 고치고 답변서(response to reviewers)를 써서 다시 심사받습니다. 두 AI 가 모두 켜져 있어야 저절로 이어집니다.')}</small>
    <div class="alert alert-info review-same" data-review-same ${same ? '' : raw('hidden')}>${icon('info')}<div class="alert-body"><p>${LH('같은 AI 가 리뷰합니다. 리뷰는 개발한 대화와 다른 <b>새 대화</b>에서 하므로, 실행기(<code>devtrack watch</code>)를 켜 두세요 — 작업마다 따로 대화를 엽니다.')}</p></div></div>
  </div>`;
}

/** 리뷰어가 담당 AI 와 같으면 '리뷰는 다른 대화에서' 안내를 보여 준다 */
function syncReviewSame(form) {
  const note = form.querySelector('[data-review-same]');
  if (!note) return;
  const a = agentValue(form);
  note.hidden = !(form.elements.review_by.value && !isUnassigned(a) && a.toLowerCase() === form.elements.review_by.value.toLowerCase());
}

function syncReviewFields(form) {
  const box = form.querySelector('[data-review-fields]');
  if (!box) return;
  const reviewer = form.elements.review_by.value;
  const wrap = box.querySelector('[data-review-model]');
  wrap.hidden = !reviewer;
  if (reviewer) syncModelFields(wrap.querySelector('[data-model-fields]'), reviewer);
}

const CUSTOM_AGENT = '__custom';
// 담당 AI 이름 규칙 (store.AGENT_NAME_RE 와 같게): 따옴표 · 셸 기호 · 줄바꿈 없이 40자까지
const AGENT_NAME_RE = /^[^\s"'`$\\;|&<>(){}[\]*?!#](?:[^"'`$\\;|&<>(){}[\]*?!#\n\r\t]{0,38}[^\s"'`$\\;|&<>(){}[\]*?!#])?$/;

/** 담당 AI 칸: 목록에서 고르거나 직접 입력 (예: 오래 걸리는 작업을 따로 맡길 Claude-long) */
function agentField(cur, { hint = true } = {}) {
  const hit = AGENTS.find(([v]) => sameAgent(v, cur));
  const sel = hit ? hit[0] : isUnassigned(cur) ? '누구나' : CUSTOM_AGENT;
  return html`<label class="field agent-field"><span>${L('담당 AI')}</span>
    <select name="agent">${AGENTS.map(([v, label]) => html`<option value="${v}" ${v === sel ? raw('selected') : ''}>${L(label)}</option>`)}<option value="${CUSTOM_AGENT}" ${sel === CUSTOM_AGENT ? raw('selected') : ''}>${L('직접 입력…')}</option></select>
    <input type="text" name="agent_custom" value="${sel === CUSTOM_AGENT ? cur : ''}" placeholder="${L('예: Claude-long')}" maxlength="40" spellcheck="false" autocomplete="off" aria-label="${L('담당 AI 이름')}" data-agent-custom ${sel === CUSTOM_AGENT ? '' : raw('hidden')}>
    ${hint ? html`<small>${L('이 AI 만 이 작업을 가져갑니다')}</small>` : ''}</label>`;
}

/** 담당 AI 칸의 값 (직접 입력이면 그 이름) */
function agentValue(root) {
  const v = root.querySelector('[name="agent"]').value;
  return v === CUSTOM_AGENT ? (root.querySelector('[name="agent_custom"]').value || '').trim() : v;
}

function setAgentField(root, agent) {
  const hit = AGENTS.find(([v]) => sameAgent(v, agent));
  const custom = !hit && !isUnassigned(agent);
  root.querySelector('[name="agent"]').value = hit ? hit[0] : custom ? CUSTOM_AGENT : '누구나';
  const input = root.querySelector('[name="agent_custom"]');
  input.value = custom ? agent : '';
  input.hidden = !custom;
}

/** '직접 입력…' 을 고르면 이름 칸을 보여 준다 */
function syncAgentCustom(select) {
  const input = select.closest('.agent-field')?.querySelector('[data-agent-custom]');
  if (!input) return;
  input.hidden = select.value !== CUSTOM_AGENT;
  if (!input.hidden) input.focus();
}

/** 전용 대화 칸 (새 작업 지시 · 담당 AI 바꾸기 창) */
function dedicatedField(on) {
  return html`<label class="check-field"><input type="checkbox" name="dedicated" value="1" ${on ? raw('checked') : ''}>
    <span><b>${L('전용 대화에서 진행')}</b> — ${L('오래 걸리는 작업용: 한 대화가 이 작업만 맡아 다른 작업과 섞이지 않습니다. 다른 작업은 다른 대화 · 실행기가 그대로 처리합니다.')}</span></label>`;
}

/** 감독 모드 칸 (새 작업 지시): 담당 AI 가 감독 — 나눌지, 누구에게 맡길지는 감독이 정한다 */
function orchestrateField() {
  return html`<label class="check-field"><input type="checkbox" name="orchestrate" value="1">
    <span><b>${L('감독 모드')}</b> — ${L('담당 AI 가 감독이 되어 큰 일은 카드로 나눠 Claude · Codex · Muse 에게 맡기고 결과를 확인해 합칩니다. 작은 일이면 나누지 않고 혼자 합니다.')}</span></label>`;
}

/** 작업의 전용 대화 상태 (없으면 null) — 작업 파일의 dedicated · index 의 요약 둘 다 */
function dedicatedInfo(t) {
  const d = t?.dedicated;
  if (!d || !(d.key || d.wanted) || t.status === 'done') return null;
  if (d.key) {
    return { bound: true, label: L('전용 대화'), ai: d.agent || aiName(t), at: d.at,
      title: L('{ai}의 한 대화가 이 작업만 맡아 진행합니다', { ai: d.agent || aiName(t) }) };
  }
  return { bound: false, label: L('전용 대화 대기'), title: L('전용 대화로 진행합니다 — 맡을 대화가 아직 없습니다') };
}

/** 전용 대화를 여는 말 · 실행기 명령 (담당 AI 에 맞게). store.dedicated_launch · dedicated_runner 와 같은 규칙 — 함께 고칠 것.
 *  codex: 대기 모드 대화가 없어 실행기로만 맡기는 AI (Codex · Gemini · Muse) */
function dedicatedHow(t) {
  const a = String(t.agent ?? '').trim();
  const ask = L('{id} 전용으로 진행해줘', { id: t.id });
  const codex = sameAgent(a, 'Codex') || sameAgent(a, 'Gemini') || sameAgent(a, 'Muse');
  const plain = isUnassigned(a) || sameAgent(a, 'Claude');
  const watchCmd = sameAgent(a, 'Codex') ? `devtrack watch --codex --task ${t.id}` : sameAgent(a, 'Muse') ? `devtrack watch --muse --task ${t.id}` : plain || /^claude/i.test(a) ? `devtrack watch --claude --task ${t.id}`
    : `devtrack watch --agent ${shellQuote(a)} --task ${t.id} -- ${L('<AI 실행 명령>')}`;
  const term = `${plain ? '' : `DEVTRACK_AGENT=${shellQuote(a)} `}claude ${shellQuote(ask)}`;
  return { ask, watchCmd, term, codex, plain };
}

/** 담당 AI 에 맞는 모델 목록 묶음: Claude 는 Claude 목록, Codex 는 Codex 목록, Muse 는 Muse 목록, Gemini 는 직접 입력만, 누구나 · 그 밖에는 모두 */
function modelGroups(agent) {
  const a = String(agent ?? '').trim().toLowerCase();
  if (a === 'gemini') return [];
  if (a === 'claude') return [['Claude', MODELS.claude]];
  if (a === 'codex') return [['Codex', MODELS.codex]];
  if (a === 'muse') return [['Muse', MODELS.muse]];
  return [['Claude', MODELS.claude], ['Codex', MODELS.codex], ['Muse', MODELS.muse]];
}

/** 추론 강도 선택지. keep: 이 모델이 받지 않는 지금 값도 남겨 둔다 (이미 정해 둔 값을 창을 열기만 해서 바꾸지 않게) */
function effortOptions(agent, model, effort, keep) {
  const list = effortsFor(agent, model);
  if (effort && !list.some(([k]) => k === effort)) {
    if (keep) list.push([effort, effortLabel(effort)]);
    else effort = '';
  }
  return html`<option value="">${L('지정 안 함')}</option>${list.map(([k, label]) => html`<option value="${k}" ${k === effort ? raw('selected') : ''}>${label}</option>`)}`;
}

/** 모델 · 추론 강도 칸 (새 작업 지시 · 모델 변경 창). 담당 AI 의 모델 목록에서 고르고, 목록에 없는 모델은 직접 입력.
 *  추론 강도는 고른 모델이 받는 값만 보여 준다 */
function modelFields(agent, model = '', effort = '', { keep = true, custom: forceCustom = false, prefix = '', label = '' } = {}) {
  const groups = modelGroups(agent);
  const listed = groups.some(([, list]) => list.some((m) => m.id === model));
  const custom = forceCustom || (!!model && !listed);
  const title = label || L('모델 (선택)');
  return html`<div class="model-fields" data-model-fields data-agent="${agent || ''}" ${prefix ? raw(`data-prefix="${prefix}"`) : ''}>
    <div class="field-row">
      <div class="field mf-model"><span class="field-label">${title}</span>
        <select name="${prefix}model_pick" aria-label="${title}">
          <option value="">${L('지정 안 함 — 어떤 모델이든')}</option>
          ${groups.map(([name, list]) => html`<optgroup label="${name}">${list.map((m) => html`<option value="${m.id}" ${!custom && m.id === model ? raw('selected') : ''}>${m.label}</option>`)}</optgroup>`)}
          <option value="__custom" ${custom ? raw('selected') : ''}>${L('직접 입력…')}</option>
        </select>
        <input type="text" name="${prefix}model_custom" value="${custom ? model : ''}" placeholder="${L('모델 이름 (예: gpt-6-sol)')}" aria-label="${L('모델 이름')}" spellcheck="false" ${custom ? '' : raw('hidden')}>
      </div>
      <label class="field"><span>${L('추론 강도')}</span><select name="${prefix}effort">${effortOptions(agent, model, effort, keep)}</select></label>
    </div>
    ${prefix ? '' : html`<small class="mf-note">${L('지정하면 이 작업은 그 모델로만 처리합니다. 실행기(devtrack watch)는 이 모델로 AI 를 띄우고, 다른 모델로 켜 둔 대화는 이 작업을 받지 않습니다.')}</small>`}
  </div>`;
}

/** 모델 칸 안의 입력 (prefix 가 붙은 칸도 같은 이름 규칙) */
const mfEl = (box, name) => box.querySelector(`[name="${box.dataset.prefix || ''}${name}"]`);

/** 모델 칸에서 고른 값 → { model, effort } (지정 안 함은 '') */
function readModelFields(box) {
  const pickEl = mfEl(box, 'model_pick');
  const model = pickEl.value === '__custom' ? mfEl(box, 'model_custom').value.trim() : pickEl.value;
  return { model: normalizeModel(model), effort: mfEl(box, 'effort').value };
}

/** 담당 AI 를 바꾸면 모델 목록 · 강도 목록을 그 AI 에 맞게 다시 그린다 (고른 모델은 유지 — 새 목록에 없으면 직접 입력 칸으로) */
function syncModelFields(box, agent) {
  const { model, effort } = readModelFields(box);
  const custom = mfEl(box, 'model_pick').value === '__custom';
  const prefix = box.dataset.prefix || '';
  const label = prefix ? box.querySelector('.field-label').textContent : '';
  box.outerHTML = String(modelFields(agent, model, effort, { keep: false, custom, prefix, label }));
}

/** 고른 모델이 받는 강도로 강도 목록을 바꾼다 (지금 값이 없으면 '지정 안 함') */
function syncEfforts(box) {
  const sel = mfEl(box, 'effort');
  const { model, effort } = readModelFields(box);
  sel.innerHTML = String(effortOptions(box.dataset.agent, model, effort, false));
}

function onModelPick(select) {
  const box = select.closest('[data-model-fields]');
  const input = mfEl(box, 'model_custom');
  input.hidden = select.value !== '__custom';
  syncEfforts(box);
  if (!input.hidden) input.focus();
}

const modelArgs = ({ model, effort }) => [model ? `--model ${shellQuote(model)}` : '', effort ? `--effort ${effort}` : ''].filter(Boolean).join(' ');
/** 정적 모드의 지시문에 넣는 '리뷰 / 심사' 줄 (AI 에게 가는 글이라 한국어 그대로) */
function reviewMsgLine(d) {
  const spec = d.review_model || d.review_effort ? ` (${specLabel(d.review_model, d.review_effort)})` : '';
  const what = d.type === 'paper'
    ? `${d.review_venue || '저널'} 심사위원 관점의 심사받기${d.review_doc ? ` (원고 ${d.review_doc})` : ''}` : '리뷰받기';
  return `${d.type === 'paper' ? '심사' : '리뷰'}: 끝나면 ${d.review_by}${spec} 에게 ${what}, 최대 ${d.review_rounds}번 (devtrack new 에 ${reviewArgs(d)})`;
}
const reviewArgs = (d) => (d.review_by ? [`--review-by ${shellQuote(d.review_by)}`, `--review-rounds ${d.review_rounds}`,
  d.review_model ? `--review-model ${shellQuote(d.review_model)}` : '', d.review_effort ? `--review-effort ${d.review_effort}` : '',
  d.review_doc ? `--review-doc ${shellQuote(d.review_doc)}` : '', d.review_venue ? `--review-venue ${shellQuote(d.review_venue)}` : ''].filter(Boolean).join(' ') : '');

/** 관련 작업 칸의 글 → 작업 ID 목록 (중복 제거) 과 작업 번호로 읽을 수 없는 조각.
 *  "T-0001, 2; t-3" → ids ['T-0001', 'T-0002', 'T-0003'] (store.normalize_task_id 와 같은 규칙) */
function parseTaskIds(text) {
  const ids = [];
  const bad = [];
  for (const part of String(text || '').split(/[\s,;]+/)) {
    if (!part) continue;
    const id = taskIdOf(part);
    if (!id) bad.push(part);
    else if (!ids.includes(id)) ids.push(id);
  }
  return { ids, bad };
}
function taskIdOf(token) {
  const m = /^(?:T-?)?(\d+)$/i.exec(String(token).trim());
  return m ? `T-${String(Number(m[1])).padStart(4, '0')}` : null;
}

/** 고른 관련 작업 하나 (없는 번호 · 읽을 수 없는 글은 빨갛게). × 로 뺀다 */
function relChip(token) {
  const id = taskIdOf(token);
  const t = id && state.index.tasks.find((x) => x.id === id);
  const x = html`<button type="button" class="rel-x" data-action="rel-remove" data-token="${token}" title="${L('빼기')}" aria-label="${L('빼기')}">${icon('x')}</button>`;
  if (!t) return html`<span class="link-chip rel-chip bad">${icon('alert')}<span class="rel-t">${L('{id}: 없는 작업', { id: id || token })}</span>${x}</span>`;
  return html`<span class="link-chip rel-chip"><span class="sdot tone-${pick(STATUS, t.status, 'queued').tone}"></span><span class="rel-t">${t.id} · ${pick(TYPES, t.type).label} · ${t.title}</span>${x}</span>`;
}

/** 관련 작업 칸이 바뀌면: 아래 표시를 다시 그리고, 목록에서 이미 고른 작업은 흐리게 */
function syncRelated(form) {
  const { ids, bad } = parseTaskIds(form.elements.related.value);
  const box = $('[data-rel-chips]', form);
  box.innerHTML = String(html`${ids.map((id) => relChip(id))}${bad.map((b) => relChip(b))}`);
  box.hidden = !ids.length && !bad.length;
  $$('[data-rel-add] option', form).forEach((o) => { o.disabled = !!o.value && ids.includes(o.value); });
}

/** 목록에서 고른 작업을 번호 칸 끝에 더한다 (여러 개를 차례로 고를 수 있게 목록은 다시 비운다) */
function addRelated(select) {
  const id = select.value;
  select.value = '';
  const input = select.form.elements.related;
  if (id && !parseTaskIds(input.value).ids.includes(id)) {
    const cur = input.value.trim().replace(/[\s,;]+$/, '');
    input.value = cur ? `${cur}, ${id}` : id;
  }
  syncRelated(select.form);
}

function removeRelated(btn) {
  const form = btn.closest('form');
  const input = form.elements.related;
  const target = taskIdOf(btn.dataset.token) || btn.dataset.token;
  input.value = input.value.split(/[\s,;]+/).filter((p) => p && (taskIdOf(p) || p) !== target).join(', ');
  syncRelated(form);
}

/** 작업 유형에 따라 보이는 칸: 문서 리뷰는 문서 경로 · 종류 · 목적, 그 밖에는 저장소 */
function typeSkillNote(type) {
  return TYPE_SKILL[type] ? L('/{skill} 스킬로 진행합니다', { skill: TYPE_SKILL[type] }) : '';
}

function syncTypeFields(form) {
  const type = form.elements.type.value;
  const note = form.querySelector('[data-type-skill]');
  if (note) { note.textContent = typeSkillNote(type); note.hidden = !TYPE_SKILL[type]; }
  // 지시 내용이 비었거나 다른 유형의 틀 그대로면 이 유형의 틀로 바꾼다 (직접 쓴 글은 건드리지 않음)
  const ta = form.elements.instruction;
  if (ta && (!ta.value.trim() || ALL_TEMPLATES.includes(ta.value))) ta.value = typeTemplate(type);
  $$('[data-type-only]', form).forEach((el) => { el.hidden = el.dataset.typeOnly !== type; });
  $$('[data-type-hide]', form).forEach((el) => { el.hidden = el.dataset.typeHide === type; });
  $$('[data-type-in]', form).forEach((el) => { el.hidden = !el.dataset.typeIn.split(' ').includes(type); });
  const rmLabel = form.querySelector('[data-model-fields][data-prefix="review_"] .field-label');
  if (rmLabel) rmLabel.textContent = type === 'paper' ? L('심사위원 모델 (선택)') : L('리뷰어 모델 (선택)');
}

/** 문서 리뷰 칸 → 지시 내용 앞에 붙일 요약 (AI 에게 가는 글이라 한국어 그대로) */
function takeDocFields(data) {
  const { doc_path: path = '', doc_kind: kind = '', doc_purpose: purpose = '', ...rest } = data;
  if (rest.type !== 'docreview') return rest;
  const brief = [
    path.trim() ? `- ${L('검토할 문서')}: ${path.trim()}` : '',
    kind ? `- ${L('문서 종류')}: ${DOC_KIND[kind]?.label || kind}` : '',
    purpose.trim() ? `- ${L('문서의 목적 · 제출처')}: ${purpose.trim()}` : '',
  ].filter(Boolean).join('\n');
  return { ...rest, repo: '', branch: '', instruction: [brief, (rest.instruction || '').trim()].filter(Boolean).join('\n\n') };
}

async function submitNewTask(ev) {
  ev.preventDefault();
  const form = ev.currentTarget;
  const data = takeDocFields(Object.fromEntries(new FormData(form).entries()));
  data.title = (data.title || '').trim();
  if (!data.title) return;
  const { ids: relIds, bad: relBad } = parseTaskIds(data.related);
  const rels = relIds.map((id) => state.index.tasks.find((t) => t.id === id));
  const missing = [...relBad, ...relIds.filter((id, i) => !rels[i])];
  if (missing.length) {
    toast({ title: L('관련 작업을 확인해 주세요'), meta: L('찾을 수 없는 작업: {ids}', { ids: missing.join(', ') }), tone: 'red' });
    form.elements.related.focus();
    return;
  }
  data.related = relIds;
  data.agent = agentValue(form);
  delete data.agent_custom;
  if (!isUnassigned(data.agent) && !AGENT_NAME_RE.test(data.agent)) {
    toast({ title: L('담당 AI 이름을 확인해 주세요'), meta: L('따옴표 · 셸 기호 없이 40자까지 (예: Claude-long)'), tone: 'red' });
    (form.elements.agent.value === CUSTOM_AGENT ? form.elements.agent_custom : form.elements.agent).focus();
    return;
  }
  data.dedicated = !!data.dedicated;
  data.orchestrate = !!data.orchestrate;
  if (data.orchestrate && (isUnassigned(data.agent) || sameAgent(data.agent, 'Muse'))) { // store.check_supervisor 와 같은 규칙
    toast({ title: L('감독할 AI 를 정해 주세요'), meta: L("'누구나' 와 Muse 는 감독이 될 수 없습니다 (예: Claude · Codex)"), tone: 'red' });
    form.elements.agent.focus();
    return;
  }
  Object.assign(data, readModelFields(form.querySelector('[data-model-fields]:not([data-prefix])')));
  const rv = REVIEW_TYPES.includes(data.type) && data.review_by ? readModelFields(form.querySelector('[data-model-fields][data-prefix="review_"]')) : null;
  for (const k of ['model_pick', 'model_custom', 'review_model_pick', 'review_model_custom', 'review_effort']) delete data[k];
  if (rv) Object.assign(data, { review_model: rv.model, review_effort: rv.effort, review_rounds: Number(data.review_rounds) || 3 });
  else { delete data.review_by; delete data.review_rounds; }
  if (!rv || data.type !== 'paper') { delete data.review_doc; delete data.review_venue; }
  else { data.review_doc = (data.review_doc || '').trim(); data.review_venue = (data.review_venue || '').trim(); }
  for (const [m, el] of [[data.model, 'model_custom'], [data.review_model, 'review_model_custom']]) {
    if (m && /\s/.test(m)) {
      toast({ title: L('모델 이름에 공백을 넣을 수 없습니다'), meta: m, tone: 'red' });
      form.elements[el].focus();
      return;
    }
  }
  LS.set('newAgent', data.agent); // 다음 지시에도 같은 AI 를 기본으로
  LS.set('newReviewer', data.review_by || '');
  const ai = aiName(data);
  if (state.mode === 'live') {
    const btn = form.querySelector('button[type="submit"]');
    btn.disabled = true;
    try {
      const r = await api('api/tasks', data);
      clearNewDraft();
      form.reset();
      setAgentField(form, data.agent);
      form.elements.type.value = data.type;
      syncTypeFields(form);
      syncRelated(form);
      syncModelFields(form.querySelector('[data-model-fields]:not([data-prefix])'), data.agent);
      form.elements.review_by.value = data.review_by || '';
      syncReviewFields(form);
      syncReviewSame(form);
      toast({ title: L('작업 지시를 등록했습니다'), meta: `${r.task.id} — ${data.dedicated ? L('전용 대화가 맡습니다 — 작업 화면에서 여는 방법을 보세요') : isUnassigned(data.agent) ? L('먼저 시작한 AI 가 맡습니다') : L('{ai}에게 devtrack inbox 로 전달됩니다', { ai })}`, tone: 'green' });
      await poll({ force: true });
      location.hash = `#/task/${r.task.id}`;
    } catch (e) {
      toast({ title: L('등록 실패'), meta: e.message, tone: 'red' });
      btn.disabled = false;
    }
    return;
  }
  const typeLabel = TYPES[data.type]?.labelKo || data.type; // AI 에게 보내는 지시문은 한국어로
  const cmd = [
    'devtrack new', shellQuote(data.title), '-t', data.type, '--agent', shellQuote(data.agent),
    data.priority !== 'normal' ? `--priority ${data.priority}` : '',
    data.repo ? `--repo ${shellQuote(data.repo)}` : '', data.branch ? `--branch ${shellQuote(data.branch)}` : '',
    relIds.length ? `--related ${relIds.join(' ')}` : '',
    modelArgs(data),
    reviewArgs(data),
    data.dedicated || data.orchestrate ? '--queued' : '', data.dedicated ? '--dedicated' : '', data.orchestrate ? '--orchestrate' : '',
    data.instruction ? `-i ${shellQuote(data.instruction)}` : '',
  ].filter(Boolean).join(' ');
  const msg = [
    '[DevTrack 새 작업 지시]',
    `제목: ${data.title}`,
    `유형: ${typeLabel} (${data.type})`,
    `담당 AI: ${data.agent}`,
    data.repo ? `저장소: ${data.repo}${data.branch ? ` (브랜치 ${data.branch})` : ''}` : null,
    data.priority !== 'normal' ? `우선순위: ${data.priority === 'high' ? '높음' : '낮음'}` : null,
    rels.length ? `관련 작업: ${rels.map((t) => `${t.id} ${t.title}`).join(', ')} (devtrack new 에 --related ${relIds.join(' ')})` : null,
    data.model || data.effort ? `모델: ${specLabel(data.model, data.effort)} (devtrack new 에 ${modelArgs(data)})` : null,
    data.review_by ? reviewMsgLine(data) : null,
    data.orchestrate ? '감독 모드: 켬 (devtrack new 에 --orchestrate) — 담당 AI 가 감독이 되어 나눌지 정하고, 나누면 카드로 맡깁니다' : null,
    data.dedicated ? '전용 대화: 켬 (devtrack new 에 --dedicated) — 이 지시를 받은 대화가 이 작업 전용이 되어 이 작업만 합니다' : null,
    '',
    data.instruction ? `지시 내용:\n${data.instruction}` : '',
    '',
    'devtrack 으로 작업을 등록하고, 진행 단계·문제점·결과물을 기록하면서 진행해 주세요. 커밋/푸시 전에는 반드시 승인 요청을 올려 주세요.'
      + (TYPE_SKILL[data.type] ? ` 이 유형은 /${TYPE_SKILL[data.type]} 스킬로 진행합니다.` : '')
      + (data.orchestrate ? ' 감독 모드는 /orchestrate 스킬 (또는 devtrack rules orchestrate) 대로 진행합니다.' : ''),
  ].filter((x) => x !== null).filter((x, i, arr) => x !== '' || (arr[i - 1] !== '' && i > 0)).join('\n');
  openModal({
    title: L('{ai}에게 보낼 작업 지시', { ai }),
    body: html`<p>${L('정적 모드에서는 웹에서 직접 저장할 수 없습니다. 아래 지시문을 {ai} 세션에 붙여넣으세요.', { ai })}</p>${data.dedicated ? staticDedicatedNote(data) : ''}${ghIssueBlock({ title: data.title, body: msg, ai, files: true })}${copyBlock(L('{ai}에게 보낼 메시지', { ai }), msg)}${copyBlock(L('또는 터미널에서 직접 등록'), cmd)}`,
  });
}

/** 정적 모드 새 작업 지시 창의 전용 대화 안내: 붙여 넣은 대화가 맡거나, 등록한 뒤 전용 실행기로 */
function staticDedicatedNote(data) {
  const how = dedicatedHow({ id: L('<작업 번호>'), agent: data.agent });
  return html`<div class="form-note">${icon('lock')}<span>${how.codex ? '' : html`${L('전용 대화: 지시문을 붙여 넣은 대화가 이 작업 전용이 됩니다 — 새 대화에 붙여 넣으세요.')} `}${LH('사람 없이 돌리려면 GitHub 이슈나 터미널 명령으로 등록한 뒤, 등록된 작업 번호로 전용 실행기를 켜 두세요 — <code>{cmd}</code> (이슈 답글에도 나옵니다).', { cmd: how.watchCmd })}</span></div>`;
}

// ====================================================================== 화면: 오류
function viewNotFound() {
  return html`<div class="card empty">${icon('alert')}<p>${L('페이지를 찾을 수 없습니다')}</p><p><a href="#/">${L('대시보드로 이동')}</a></p></div>`;
}
function viewError(e) {
  return html`<div class="alert alert-red">${icon('alert')}<div class="alert-body"><b>${L('화면을 그리는 중 오류가 발생했습니다')}</b><p>${e.message}</p></div></div>`;
}
function viewLoadError(e) {
  const file = location.protocol === 'file:';
  return html`<section class="card welcome">
    <h2>${icon('alert')} ${L('데이터를 불러올 수 없습니다')}</h2>
    <p class="muted"><code>data/index.json</code> — ${e.message}</p>
    <ol>
      ${file ? html`<li>${LH('<b>file:// 로 직접 연 경우 동작하지 않습니다.</b> 웹 서버로 열어주세요: <code>devtrack serve</code>')}</li>` : ''}
      <li>${LH('로컬: <code>devtrack serve</code> 실행 후 <code>http://localhost:8765</code> 접속')}</li>
      <li>${LH('정적 호스팅(웹 공개 폴더): <code>devtrack publish --to ~/www/devtrack</code> 로 웹과 데이터를 함께 배포했는지 확인')}</li>
      <li>${LH('데이터가 아직 없다면 <code>devtrack init</code> 또는 첫 작업을 <code>devtrack new</code> 로 생성')}</li>
    </ol>
  </section>`;
}

// ====================================================================== GitHub 이슈 우편함 (정적 웹 — devtrack mailbox)
// 정적 웹은 기록을 쓸 수 없어, 보내기 창의 메시지를 내용이 채워진 '새 이슈' 페이지로 연다. 사용자가 Submit 하면
// 이 컴퓨터의 devtrack(watch · 대기 모드)이 우편함 저장소를 읽어 기록한다 (devtrack/mailbox.py — 본문은 붙여 넣기 메시지 그대로).
const GH_URL_MAX = 7000; // GitHub 새 이슈 주소 길이 한도(약 8KB) 아래로 — 넘으면 본문은 클립보드로
const ghRepo = () => (state.mode !== 'live' && state.index?.mailbox?.github) || '';
const ghAgentLabel = (agent) => ({ claude: 'claude', codex: 'codex', muse: 'muse' })[String(agent || '').toLowerCase()];
function ghIssueUrl(repo, title, body, labels) {
  const q = new URLSearchParams({ title, body });
  if (labels) q.set('labels', labels);
  return `https://github.com/${repo}/issues/new?${q}`;
}
// 안드로이드: github.com 주소를 새 탭으로 열면 브라우저 · 설정에 따라 GitHub 앱으로 넘어가지 않는다 (삼성 인터넷 · Firefox 는
// '링크를 다른 앱에서 열기' 가 기본으로 꺼짐, 앱의 '지원되는 링크 열기' 를 끈 경우 등). 그래서 앱을 직접 정한 intent 주소로 열고,
// 앱이 없거나 그 주소를 받지 못하면 브라우저가 같은 웹 주소를 연다 (S.browser_fallback_url — Chrome · 삼성 인터넷 · Firefox).
const IS_ANDROID = /Android/i.test(navigator.userAgent || '');
const GH_ANDROID_APP = 'com.github.android';
const ghAppUrl = (url) => `intent://${url.replace(/^https:\/\//, '')}#Intent;scheme=https;package=${GH_ANDROID_APP};S.browser_fallback_url=${encodeURIComponent(url)};end`;
/** 파일 올리기 폴더 — 지시마다 따로 (inbox/<날짜>-<무작위>, mailbox.FOLDER_RE 와 같은 모양) */
function ghFolderId() {
  const d = new Date();
  const ymd = `${d.getFullYear()}${String(d.getMonth() + 1).padStart(2, '0')}${String(d.getDate()).padStart(2, '0')}`;
  const abc = 'abcdefghijkmnpqrstuvwxyz23456789';
  return `inbox/${ymd}-${Array.from(crypto.getRandomValues(new Uint8Array(6)), (b) => abc[b % abc.length]).join('')}`;
}
/** 정적 모드 보내기 창의 'GitHub 이슈로 보내기' (우편함을 정해 두었을 때만).
 *  files: 새 작업 · 메시지 창 — GitHub 업로드 화면을 이 지시 전용 폴더로 여는 '파일 올리기' 를 함께 두고, 이슈 본문에 그 폴더를 적는다 */
function ghIssueBlock({ title, body, ai, files = false }) {
  const repo = ghRepo();
  if (!repo) return '';
  const label = ghAgentLabel(ai) || ''; // 담당 AI 라벨 (claude · codex — mailbox 설정 때 만든 라벨) — 담당 미정이면 없음
  const site = location.origin + location.pathname.replace(/index\.html$/, '');
  const mb = state.index?.mailbox || {};
  let folder = '';
  if (files && mb.files !== false) { // 보내기 전에는 같은 폴더 — 창을 다시 열어도 이미 올린 파일이 이 지시에 붙는다
    folder = state.ghFolders.get(title) || ghFolderId();
    state.ghFolders.set(title, folder);
  }
  const upload = folder ? `https://github.com/${repo}/upload/${encodeURIComponent(mb.branch || 'main')}/${folder}` : '';
  const marks = `\n\n<!-- devtrack-site: ${site} -->${folder ? `\n<!-- devtrack-files: ${folder} -->` : ''}`;
  return html`<div class="gh-send">
    <div class="gh-send-btns">
      <button class="btn btn-primary" data-action="gh-issue" data-title="${title}" data-body="${body}" data-marks="${marks}" data-labels="${label}" title="${L('단축키: {key}', { key: SEND_KEY })}">${icon('github')} ${IS_ANDROID ? L('GitHub 앱으로 보내기') : L('GitHub 이슈로 보내기')}${kbdHint()}</button>
      ${IS_ANDROID ? html`<button class="btn" data-action="gh-issue" data-web="1" data-title="${title}" data-body="${body}" data-marks="${marks}" data-labels="${label}">${L('웹으로 보내기')}</button>` : ''}
      ${folder ? html`<button class="btn" data-action="gh-upload" data-url="${upload}">${icon('upload')} ${L('파일 올리기')}</button>` : ''}
    </div>
    <p class="hint">${LH('<b>{repo}</b> 에 내용이 채워진 새 이슈가 열립니다. 확인하고 <b>Submit</b> 하면 devtrack 이 1분 안에 받아 {ai}에게 넘깁니다 (devtrack watch 나 대기 모드가 켜져 있어야 함).', { repo, ai })}</p>
    ${IS_ANDROID ? html`<p class="hint">${LH('<b>GitHub 앱으로 보내기</b> 는 GitHub 앱에서 새 이슈를 엽니다 (앱이 없으면 이 탭에서 GitHub 웹). 앱에 내용이 비어 있으면 앱을 업데이트하거나 <b>웹으로 보내기</b> 를 쓰세요.')}</p>` : ''}
    ${folder ? html`<p class="hint">${LH('파일도 보내려면 먼저 <b>파일 올리기</b> 로 연 GitHub 화면에 파일을 끌어다 놓고 <b>Commit changes</b> 를 누른 뒤 이슈를 보내세요. 이 지시 전용 폴더(<code>{folder}</code>)에 올라가고, DevTrack 이 받아 작업의 보낸 파일로 올립니다.', { folder })}</p>` : ''}
  </div>`;
}

// ====================================================================== 휴대폰 · 좁은 화면: 맨 위 · 메시지 칸 · 맨 아래 버튼
// 한 단(1050px 이하 — .detail-grid 와 같은 폭)이 되면 오른쪽 단의 메시지 칸이 긴 기록 아래로 내려가므로, 떠 있는 버튼으로 바로 간다.
const FAB_MQ = matchMedia('(max-width: 1050px)');
let fabTick = false;
function syncScrollFab() {
  const box = document.getElementById('scroll-fab');
  if (!box) return;
  const rest = document.documentElement.scrollHeight - window.innerHeight; // 내려갈 수 있는 거리
  const typing = document.activeElement?.matches?.('input, textarea, select, [contenteditable]'); // 쓰는 중에는 가리지 않게
  box.hidden = !FAB_MQ.matches || rest < 240 || !!typing;
  if (box.hidden) return;
  const y = window.scrollY;
  const fb = $('#main .feedback-card')?.getBoundingClientRect();
  $('[data-fab="top"]', box).hidden = y < 160;
  $('[data-fab="msg"]', box).hidden = !fb || (fb.top < window.innerHeight && fb.bottom > 0); // 메시지 칸이 있고 안 보일 때만
  $('[data-fab="bottom"]', box).hidden = rest - y < 160;
}
function scheduleFab() {
  if (fabTick) return;
  fabTick = true;
  requestAnimationFrame(() => { fabTick = false; syncScrollFab(); });
}
function fabScroll(where) {
  const behavior = matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth';
  if (where === 'msg') $('#main .feedback-card')?.scrollIntoView({ behavior, block: 'start' });
  else window.scrollTo({ top: where === 'top' ? 0 : document.documentElement.scrollHeight, behavior });
}

// ====================================================================== 보내기 단축키 (⌘ + Enter · Ctrl + Enter)
// 메시지 칸에서는 '보내기', 정적 모드의 보내기 창이 열려 있으면 'GitHub 이슈로 보내기' (안드로이드는 'GitHub 앱으로 보내기') —
// 두 번 누르면 메시지가 채워진 GitHub 새 이슈까지 간다. 단추 옆 표시(kbdHint)는 키보드가 없는 화면에서 숨긴다 (CSS)
const IS_MAC = /Mac|iPhone|iPad/i.test(navigator.userAgentData?.platform || navigator.platform || navigator.userAgent || '');
const SEND_KEY = IS_MAC ? '⌘ + Enter' : 'Ctrl + Enter';
const kbdHint = () => html`<kbd class="kbd-hint" aria-hidden="true">${IS_MAC ? '⌘↵' : 'Ctrl ↵'}</kbd>`;

function sendShortcut(ev) {
  if (ev.key !== 'Enter' || !(ev.metaKey || ev.ctrlKey) || ev.shiftKey || ev.altKey) return;
  const modal = $('#modal-root .modal');
  const btn = modal ? $('[data-action="gh-issue"]:not([data-web])', modal)
    : ev.target.closest?.('.feedback-card')?.querySelector('[data-action="comment"]');
  if (!btn || btn.disabled) return;
  ev.preventDefault();
  if (!(ev.isComposing || ev.keyCode === 229)) { btn.click(); return; }
  // 한글 조합 중이면 조합이 끝난 뒤 누른다 (마지막 글자가 메시지에서 빠지지 않게)
  let done = false;
  const go = () => { if (!done) { done = true; btn.click(); } };
  ev.target.addEventListener('compositionend', () => setTimeout(go), { once: true });
  setTimeout(go, 300);
}

// ====================================================================== 모달 / 복사
function copyBlock(label, text, role = '') {
  return html`<div class="copy-block" data-role="${role}"><div class="lbl">${label}</div><pre>${text}</pre><button class="btn btn-sm" data-action="copy" data-copy="${text}">${icon('copy')} ${L('복사')}</button></div>`;
}

function openModal({ title, body }) {
  closeModal();
  const root = $('#modal-root');
  root.innerHTML = html`<div class="modal-back" data-action="modal-close-back"><div class="modal" role="dialog" aria-modal="true" aria-label="${title}">
    <div class="m-head"><h2>${title}</h2><button class="icon-btn" data-action="modal-close" aria-label="${L('닫기')}">${icon('x')}</button></div>
    <div class="m-body">${body}</div>
    <div class="m-foot"><button class="btn" data-action="modal-close">${L('닫기')}</button></div>
  </div></div>`.s;
  root.querySelector('.modal .btn')?.focus();
}
function closeModal() { $('#modal-root').innerHTML = ''; }

// ====================================================================== 액션
async function actDecide(btn) {
  const { task, ap, decision } = btn.dataset;
  const ta = document.getElementById(`cm-${task}-${ap}`);
  const comment = ta?.value.trim() || '';
  if (decision === 'changes' && !comment) {
    toast({ title: L('무엇을 수정해야 하는지 코멘트를 적어주세요'), tone: 'orange' });
    ta?.focus();
    return;
  }
  const box = document.querySelector(`.choice-box[data-choices="${task}/${ap}"]`);
  const selected = box ? $$('input[type="checkbox"]', box).filter((i) => i.checked).map((i) => i.value) : null;
  if (box && decision === 'approve' && !selected.length) {
    toast({ title: L('진행할 항목을 하나 이상 선택해주세요'), tone: 'orange' });
    return;
  }
  if (state.mode !== 'live') {
    const t = state.tasks.get(task);
    const a = t?.approvals.find((x) => x.id === ap);
    const label = DECISION[decision].labelKo; // AI 에게 보내는 메시지는 한국어로
    const sel = selected?.length ? selected : null;
    const cmd = `devtrack decide ${task} ${ap} ${decision}${sel ? ' --select ' + sel.join(' ') : ''}${comment ? ' -m ' + shellQuote(comment) : ''}`;
    const msg = `[DevTrack 결정] ${task} / ${ap} "${a?.title || ''}" → ${label}${sel ? `\n선택: ${sel.join(', ')}` : ''}${comment ? `\n코멘트: ${comment}` : ''}\n\n위 결정을 기록하고(${cmd}) 다음 단계를 진행해 주세요.`;
    const ai = aiName(t);
    openModal({
      title: `${DECISION[decision].label} — ${L('{ai}에게 전달', { ai })}`,
      body: html`<p>${LH('이 페이지는 <b>정적 모드(읽기 전용)</b>라 웹에서 직접 저장할 수 없습니다. 아래 메시지를 {ai} 세션에 붙여넣으면 결정이 기록되고 다음 단계가 진행됩니다.', { ai })}</p>${ghIssueBlock({ title: `${task} ${ap} ${label}`, body: msg, ai })}${copyBlock(L('{ai}에게 보낼 메시지', { ai }), msg)}${copyBlock(L('또는 터미널에서 직접 기록'), cmd)}`,
    });
    return;
  }
  const form = btn.closest('.decision-form');
  $$('button', form).forEach((b) => { b.disabled = true; });
  try {
    await api(`api/tasks/${task}/approvals/${ap}/decision`, selected ? { decision, comment, selected } : { decision, comment });
    if (ta) ta.value = '';
    toast({ title: L('{d} 처리했습니다', { d: DECISION[decision].label }), meta: `${task} ${ap} — ${L('{ai}에게 전달됩니다', { ai: aiName(state.tasks.get(task)) })}`, tone: DECISION[decision].tone });
    await poll({ force: true });
  } catch (e) {
    toast({ title: L('저장하지 못했습니다'), meta: e.message, tone: 'red' });
    $$('button', form).forEach((b) => { b.disabled = false; });
  }
}

// ---------------------------------------------------------------------- 작업 취소 · 삭제 (확인 창을 거친다)
function openCancelTask(id) {
  const t = state.tasks.get(id);
  if (!t) return;
  const pend = t.approvals.filter((a) => a.status === 'pending').length;
  openModal({
    title: `${L('작업 취소')} — ${t.id}`,
    body: html`<p>${LH('<b>{task}</b> 을(를) 취소할까요?', { task: `${t.id} · ${t.title}` })}</p>
      <ul class="m-list">
        <li>${LH('작업 상태가 <b>취소</b>로 바뀌고, 진행 중 목록에서 빠집니다. 기록과 결과물은 그대로 남습니다.')}</li>
        ${pend ? html`<li>${LH('결정을 기다리던 승인 요청 <b>{n}건</b>은 철회되어 알림에서 사라집니다.', { n: pend })}</li>` : ''}
        <li>${LH('{ai}에게 이 작업을 중단하라는 알림이 갑니다. <code>devtrack watch</code> 로 실행 중이면 바로, 대화 중인 AI 는 다음 명령을 실행하기 전에 멈춥니다 (훅 설치 시 — <a href="#/guide/s8">사용 방법 8단계</a>).', { ai: aiName(t) })}</li>
      </ul>
      <label class="field"><span>${L('취소 사유 (선택)')}</span><textarea id="cancel-reason" placeholder="${L('예: 다른 작업(T-0002)으로 대체')}"></textarea></label>
      <div class="m-actions"><button class="btn btn-reject" data-action="task-cancel-go" data-task="${t.id}">${icon('x-circle')} ${L('작업 취소하기')}</button>
        <span class="hint">${state.mode === 'live' ? '' : L('정적 모드: {ai}에게 보낼 메시지가 만들어집니다', { ai: aiName(t) })}</span></div>`,
  });
  setTimeout(() => $('#cancel-reason')?.focus(), 0);
}

async function actCancelTask(btn) {
  const id = btn.dataset.task;
  const t = state.tasks.get(id);
  const reason = $('#cancel-reason')?.value.trim() || '';
  if (state.mode !== 'live') {
    const cmd = `devtrack cancel ${id}${reason ? ' -m ' + shellQuote(reason) : ''}`;
    const msg = `[DevTrack 작업 취소] ${id} "${t?.title || ''}"${reason ? `\n사유: ${reason}` : ''}\n\n이 작업을 취소로 기록하고(${cmd}) 진행을 멈춰 주세요.`;
    const ai = aiName(t);
    openModal({ title: `${L('작업 취소')} — ${L('{ai}에게 전달', { ai })}`, body: html`<p>${L('정적 모드에서는 웹에서 직접 저장할 수 없습니다. 아래 메시지를 {ai} 세션에 붙여넣으세요.', { ai })}</p>${ghIssueBlock({ title: `${id} 취소`, body: msg, ai })}${copyBlock(L('{ai}에게 보낼 메시지', { ai }), msg)}${copyBlock(L('또는 터미널에서 직접 기록'), cmd)}` });
    return;
  }
  btn.disabled = true;
  try {
    await api(`api/tasks/${id}/cancel`, { reason });
    closeModal();
    state.tasks.delete(id);
    toast({ title: L('{id} 작업을 취소했습니다', { id }), meta: L('{ai}에게 중단 알림이 전달됩니다', { ai: aiName(t) }), tone: 'green' });
    await poll({ force: true });
  } catch (e) {
    toast({ title: L('취소하지 못했습니다'), meta: e.message, tone: 'red' });
    btn.disabled = false;
  }
}

// ---------------------------------------------------------------------- 취소한 작업 재개
function openResumeTask(id) {
  const t = state.tasks.get(id);
  if (!t) return;
  const ai = aiName(t);
  openModal({
    title: `${L('작업 재개')} — ${t.id}`,
    body: html`<p>${LH('<b>{task}</b> 을(를) 다시 시작할까요?', { task: `${t.id} · ${t.title}` })}</p>
      <ul class="m-list">
        <li>${LH('작업이 <b>대기</b>로 돌아가고, {ai}에게 <b>[재개]</b> 로 전달됩니다 (<code>devtrack watch</code> · 대기 모드면 바로).', { ai })}</li>
        <li>${L('{ai}는 처음부터 하지 않고 지난 기록 · 결과물 · 인계 메모를 보고 이어서 합니다. 취소 때 철회된 승인 요청은 필요하면 다시 올립니다.', { ai })}</li>
      </ul>
      <label class="field"><span>${L('재개 메모 (선택)')}</span><textarea id="resume-note" placeholder="${L('예: 범위를 줄여서 3단계부터 다시')}"></textarea></label>
      <div class="m-actions"><button class="btn btn-primary" data-action="task-resume-go" data-task="${t.id}">${icon('play')} ${L('작업 재개하기')}</button>
        <span class="hint">${state.mode === 'live' ? '' : L('정적 모드: {ai}에게 보낼 메시지가 만들어집니다', { ai })}</span></div>`,
  });
  setTimeout(() => $('#resume-note')?.focus(), 0);
}

async function actResumeTask(btn) {
  const id = btn.dataset.task;
  const t = state.tasks.get(id);
  const note = $('#resume-note')?.value.trim() || '';
  const ai = aiName(t);
  if (state.mode !== 'live') {
    const cmd = `devtrack resume ${id}${note ? ' -m ' + shellQuote(note) : ''}`;
    const msg = `[DevTrack 작업 재개] ${id} "${t?.title || ''}"${note ? `\n메모: ${note}` : ''}\n\n이 작업을 재개로 기록하고(${cmd}) devtrack start ${id} 로 시작해, 지난 기록 · 인계 메모(devtrack show ${id} --brief)를 보고 이어서 진행해 주세요.`;
    openModal({ title: `${L('작업 재개')} — ${L('{ai}에게 전달', { ai })}`, body: html`<p>${L('정적 모드에서는 웹에서 직접 저장할 수 없습니다. 아래 메시지를 {ai} 세션에 붙여넣으세요.', { ai })}</p>${ghIssueBlock({ title: `${id} 재개`, body: msg, ai })}${copyBlock(L('{ai}에게 보낼 메시지', { ai }), msg)}${copyBlock(L('또는 터미널에서 직접 기록'), cmd)}` });
    return;
  }
  btn.disabled = true;
  try {
    await api(`api/tasks/${id}/resume`, { note });
    closeModal();
    state.tasks.delete(id);
    toast({ title: L('{id} 작업을 재개했습니다', { id }), meta: L('{ai}에게 [재개] 로 전달됩니다', { ai }), tone: 'green' });
    await poll({ force: true });
  } catch (e) {
    toast({ title: L('재개하지 못했습니다'), meta: e.message, tone: 'red' });
    btn.disabled = false;
  }
}

function openAgentTask(id) {
  const t = state.tasks.get(id);
  if (!t) return;
  const d = dedicatedInfo(t);
  const how = dedicatedHow(t);
  openModal({
    title: `${L('담당 AI · 전용 대화')} — ${t.id}`,
    body: html`<p>${LH('<b>{task}</b> 을(를) 맡을 AI 와, 한 대화가 이 작업만 하게 할지 정합니다.', { task: `${t.id} · ${t.title}` })}</p>
      <div id="agent-form">
        <div class="field-row">${agentField(t.agent || '누구나', { hint: false })}</div>
        ${dedicatedField(!!d)}
        ${d?.bound ? html`<p class="form-note">${icon('lock')} <span>${LH('지금: {ai}의 한 대화가 맡고 있습니다 ({when}). 끄면 묶임이 풀려 담당 AI 의 어느 대화 · 실행기든 받습니다.', { ai: d.ai, when: ago(d.at) })}</span></p>` : ''}
      </div>
      <ul class="m-list">
        <li>${LH('전용 대화를 켜면 대기 모드로 기다리는 다른 대화와 기본 실행기는 이 작업을 받지 않습니다. <b>새 대화</b>를 열어 <b>"{ask}"</b> 라고 보내면 그 대화가 이 작업만 맡습니다.', { ask: how.ask })}</li>
        <li>${LH('사람 없이 돌리려면 터미널에서 <code>{cmd}</code> — 기본 실행기와 함께 켜 둘 수 있습니다.', { cmd: how.watchCmd })}</li>
        <li>${LH('담당 AI 를 직접 적은 이름(예: <code>Claude-long</code>)으로 바꾸면, 그 이름으로 켠 대화 · 실행기만 받습니다 (<code>DEVTRACK_AGENT=Claude-long claude</code> · <code>devtrack watch --agent Claude-long …</code>).')}</li>
      </ul>
      <div class="m-actions"><button class="btn btn-primary" data-action="task-agent-go" data-task="${t.id}">${icon('check')} ${L('저장')}</button>
        <span class="hint">${state.mode === 'live' ? '' : L('정적 모드: {ai}에게 보낼 메시지가 만들어집니다', { ai: aiName(t) })}</span></div>`,
  });
}

async function actAgentTask(btn) {
  const id = btn.dataset.task;
  const t = state.tasks.get(id);
  const box = $('#agent-form');
  if (!t || !box) return;
  const agent = agentValue(box) || '';
  if (!agent || (!isUnassigned(agent) && !AGENT_NAME_RE.test(agent))) {
    toast({ title: L('담당 AI 이름을 확인해 주세요'), meta: L('따옴표 · 셸 기호 없이 40자까지 (예: Claude-long)'), tone: 'red' });
    return;
  }
  const ded = box.querySelector('[name="dedicated"]').checked;
  const was = !!dedicatedInfo(t);
  const agentChanged = !(sameAgent(agent, t.agent) || (isUnassigned(agent) && isUnassigned(t.agent)));
  if (!agentChanged && ded === was) {
    closeModal();
    return;
  }
  if (state.mode !== 'live') {
    const cmd = ['devtrack assign', id, agentChanged ? shellQuote(agent) : '', ded !== was ? (ded ? '--dedicated' : '--shared') : '', '--by-user'].filter(Boolean).join(' ');
    const what = [agentChanged ? `담당 AI: ${agent}` : null, ded !== was ? `전용 대화: ${ded ? '켬' : '끔'}` : null].filter(Boolean).join(' · ');
    const msg = `[DevTrack 담당 지정] ${id} "${t.title || ''}" → ${what}\n\n이 지정을 기록해 주세요(${cmd}).${ded && !was ? ' 전용 대화로 정한 작업이므로 이 대화에서는 진행하지 마세요 — 사용자가 새 대화를 열어 맡깁니다.' : ''}`;
    const ai = aiName(t);
    openModal({ title: `${L('담당 AI · 전용 대화')} — ${L('{ai}에게 전달', { ai })}`, body: html`<p>${L('정적 모드에서는 웹에서 직접 저장할 수 없습니다. 아래 메시지를 {ai} 세션에 붙여넣으세요.', { ai })}</p>${ghIssueBlock({ title: `${id} 담당`, body: msg, ai })}${copyBlock(L('{ai}에게 보낼 메시지', { ai }), msg)}${copyBlock(L('또는 터미널에서 직접 기록'), cmd)}` });
    return;
  }
  btn.disabled = true;
  try {
    await api(`api/tasks/${id}/agent`, { ...(agentChanged ? { agent } : {}), ...(ded !== was ? { dedicated: ded } : {}) });
    closeModal();
    state.tasks.delete(id);
    toast({ title: L('{id} 담당: {ai}', { id, ai: isUnassigned(agent) ? L('담당 미정') : agent }), meta: ded !== was ? (ded ? L('전용 대화로 진행합니다') : L('전용 대화를 해제했습니다')) : '', tone: 'green' });
    await poll({ force: true });
  } catch (e) {
    toast({ title: L('저장하지 못했습니다'), meta: e.message, tone: 'red' });
    btn.disabled = false;
  }
}

function openModelTask(id) {
  const t = state.tasks.get(id);
  if (!t) return;
  openModal({
    title: `${L('모델 · 추론 강도')} — ${t.id}`,
    body: html`<p>${LH('<b>{task}</b> 을(를) 처리할 AI 모델과 추론 강도를 정합니다.', { task: `${t.id} · ${t.title}` })}</p>
      <ul class="m-list">
        <li>${LH('<code>devtrack watch</code> 실행기는 이 작업을 실행할 때마다 이 모델 · 강도로 AI 를 띄우고, 같은 작업의 다음 메시지는 같은 대화로 이어 갑니다.')}</li>
        <li>${L('대기 모드로 켜 둔 대화는 모델이나 강도가 다르면 이 작업을 받지 않습니다. 이미 진행 중이면 다음 메시지부터 적용됩니다.')}</li>
      </ul>
      <div id="model-form">${modelFields(t.agent, t.model || '', t.effort || '')}</div>
      <div class="m-actions"><button class="btn btn-primary" data-action="task-model-go" data-task="${t.id}">${icon('check')} ${L('저장')}</button>
        <span class="hint">${state.mode === 'live' ? '' : L('정적 모드: {ai}에게 보낼 메시지가 만들어집니다', { ai: aiName(t) })}</span></div>`,
  });
}

async function actModelTask(btn) {
  const id = btn.dataset.task;
  const t = state.tasks.get(id);
  const spec = readModelFields($('#model-form [data-model-fields]'));
  if (/\s/.test(spec.model)) {
    toast({ title: L('모델 이름에 공백을 넣을 수 없습니다'), meta: spec.model, tone: 'red' });
    return;
  }
  const label = specLabel(spec.model, spec.effort);
  if (state.mode !== 'live') {
    const cmd = `devtrack model ${id} ${spec.model || spec.effort ? [spec.model ? shellQuote(spec.model) : '', spec.effort ? `--effort ${spec.effort}` : ''].filter(Boolean).join(' ') : '--clear'} --by-user`;
    const msg = `[DevTrack 모델 지정] ${id} "${t?.title || ''}" → ${label || '지정 해제 (어떤 모델이든)'}\n\n이 지정을 기록해 주세요(${cmd}). 이 세션의 모델 · 강도가 다르면 이 작업은 더 진행하지 말고 알려 주세요.`;
    const ai = aiName(t);
    openModal({ title: `${L('모델 · 추론 강도')} — ${L('{ai}에게 전달', { ai })}`, body: html`<p>${L('정적 모드에서는 웹에서 직접 저장할 수 없습니다. 아래 메시지를 {ai} 세션에 붙여넣으세요.', { ai })}</p>${ghIssueBlock({ title: `${id} 모델`, body: msg, ai })}${copyBlock(L('{ai}에게 보낼 메시지', { ai }), msg)}${copyBlock(L('또는 터미널에서 직접 기록'), cmd)}` });
    return;
  }
  btn.disabled = true;
  try {
    await api(`api/tasks/${id}/model`, spec);
    closeModal();
    state.tasks.delete(id);
    toast({ title: label ? L('{id} 모델: {spec}', { id, spec: label }) : L('{id} 모델 지정을 해제했습니다', { id }), tone: 'green' });
    await poll({ force: true });
  } catch (e) {
    toast({ title: L('저장하지 못했습니다'), meta: e.message, tone: 'red' });
    btn.disabled = false;
  }
}

function openCompleteTask(id) {
  const t = state.tasks.get(id);
  if (!t) return;
  const pend = t.approvals.filter((a) => a.status === 'pending').length;
  openModal({
    title: `${L('완료로 처리')} — ${t.id}`,
    body: html`<p>${LH('<b>{task}</b> 을(를) 지금 완료로 처리할까요?', { task: `${t.id} · ${t.title}` })}</p>
      <ul class="m-list">
        <li>${LH('끝나지 않았더라도 상태가 <b>완료</b>(진행률 100%)로 바뀌고, 진행 중 목록에서 빠집니다. 기록과 결과물은 그대로 남습니다.')}</li>
        ${pend ? html`<li>${LH('결정을 기다리던 승인 요청 <b>{n}건</b>은 철회되어 알림에서 사라집니다. 커밋 요청이었다면 커밋되지 않습니다.', { n: pend })}</li>` : ''}
        <li>${LH('{ai}에게 이 작업을 멈추라는 알림이 갑니다. <code>devtrack watch</code> 로 실행 중이면 바로, 대화 중인 AI 는 다음 명령을 실행하기 전에 멈춥니다 (훅 설치 시 — <a href="#/guide/s8">사용 방법 8단계</a>).', { ai: aiName(t) })}</li>
      </ul>
      <label class="field"><span>${L('메모 (선택)')}</span><textarea id="complete-note" placeholder="${L('예: 남은 부분은 직접 마무리함')}"></textarea></label>
      <div class="m-actions"><button class="btn btn-approve" data-action="task-complete-go" data-task="${t.id}">${icon('check-circle')} ${L('완료로 처리하기')}</button>
        <span class="hint">${state.mode === 'live' ? '' : L('정적 모드: {ai}에게 보낼 메시지가 만들어집니다', { ai: aiName(t) })}</span></div>`,
  });
  setTimeout(() => $('#complete-note')?.focus(), 0);
}

async function actCompleteTask(btn) {
  const id = btn.dataset.task;
  const t = state.tasks.get(id);
  const note = $('#complete-note')?.value.trim() || '';
  if (state.mode !== 'live') {
    // AI 에게 보내는 메시지는 한국어로 (AI 규칙의 '[DevTrack 작업 완료]')
    const cmd = `devtrack done ${id} --by-user${note ? ' -m ' + shellQuote(note) : ''}`;
    const msg = `[DevTrack 작업 완료] ${id} "${t?.title || ''}"${note ? `\n메모: ${note}` : ''}\n\n사용자가 이 작업을 완료로 처리했습니다. 완료로 기록하고(${cmd}) 진행 중이었다면 멈춰 주세요.`;
    const ai = aiName(t);
    openModal({ title: `${L('완료로 처리')} — ${L('{ai}에게 전달', { ai })}`, body: html`<p>${L('정적 모드에서는 웹에서 직접 저장할 수 없습니다. 아래 메시지를 {ai} 세션에 붙여넣으세요.', { ai })}</p>${ghIssueBlock({ title: `${id} 완료`, body: msg, ai })}${copyBlock(L('{ai}에게 보낼 메시지', { ai }), msg)}${copyBlock(L('또는 터미널에서 직접 기록'), cmd)}` });
    return;
  }
  btn.disabled = true;
  try {
    await api(`api/tasks/${id}/complete`, { note });
    closeModal();
    state.tasks.delete(id);
    toast({ title: L('{id} 작업을 완료로 처리했습니다', { id }), meta: L('{ai}에게 멈추라는 알림이 전달됩니다', { ai: aiName(t) }), tone: 'green' });
    await poll({ force: true });
  } catch (e) {
    toast({ title: L('완료로 처리하지 못했습니다'), meta: e.message, tone: 'red' });
    btn.disabled = false;
  }
}

function openDeleteTask(id) {
  const t = state.tasks.get(id);
  if (!t) return;
  const pend = t.approvals.filter((a) => a.status === 'pending').length;
  const links = linksOf(t.id);
  openModal({
    title: `${L('작업 삭제')} — ${t.id}`,
    body: html`<div class="alert alert-red">${icon('alert')}<div class="alert-body"><b>${L('삭제하면 되돌릴 수 없습니다.')}</b>
        <p>${LH('기록을 남기고 멈추기만 하려면 삭제 대신 <b>작업 취소</b>를 쓰세요.')}</p></div></div>
      <p>${LH('<b>{task}</b> 의 다음 내용이 모두 지워집니다.', { task: `${t.id} · ${t.title}` })}</p>
      <ul class="m-list">
        <li>${L('진행 기록 {log}건, 문제 {issues}건', { log: t.log.length, issues: t.issues.length })}</li>
        <li>${L('결과물 {n}개 (파일 포함)', { n: t.artifacts.length })}</li>
        <li>${L('승인 요청 {n}건', { n: t.approvals.length })}${pend ? ` (${L('결정 대기 {n}건', { n: pend })})` : ''}</li>
        ${links.length ? html`<li>${L('관련 작업 연결 {ids} 해제', { ids: links.map((l) => l.id).join(', ') })}</li>` : ''}
      </ul>
      <p class="hint">${L('{ai}에게 이 작업을 중단하라는 알림이 갑니다 (작업 취소와 같은 방식으로 멈춥니다).', { ai: aiName(t) })}</p>
      <label class="field"><span>${LH('확인을 위해 작업 ID <b class="mono">{id}</b> 를 입력하세요', { id: t.id })}</span>
        <input type="text" id="del-confirm" autocomplete="off" spellcheck="false" placeholder="${t.id}"></label>
      <div class="m-actions"><button class="btn btn-danger" id="del-go" data-action="task-delete-go" data-task="${t.id}" disabled>${icon('trash')} ${L('영구 삭제')}</button>
        <span class="hint">${state.mode === 'live' ? '' : L('정적 모드: {ai}에게 보낼 메시지가 만들어집니다', { ai: aiName(t) })}</span></div>`,
  });
  setTimeout(() => $('#del-confirm')?.focus(), 0);
}

async function actDeleteTask(btn) {
  const id = btn.dataset.task;
  const typed = $('#del-confirm')?.value.trim().toUpperCase();
  if (typed !== id) { toast({ title: L('작업 ID 를 정확히 입력해주세요'), tone: 'orange' }); return; }
  const t = state.tasks.get(id);
  if (state.mode !== 'live') {
    const cmd = `devtrack delete ${id} --yes`;
    const msg = `[DevTrack 작업 삭제] ${id} "${t?.title || ''}"\n사용자가 삭제를 확인했습니다 (되돌릴 수 없음).\n\n이 작업을 삭제하고(${cmd}) 진행 중이었다면 멈춰 주세요.`;
    const ai = aiName(t);
    openModal({ title: `${L('작업 삭제')} — ${L('{ai}에게 전달', { ai })}`, body: html`<p>${L('정적 모드에서는 웹에서 직접 삭제할 수 없습니다. 아래 메시지를 {ai} 세션에 붙여넣으세요.', { ai })}</p>${copyBlock(L('{ai}에게 보낼 메시지', { ai }), msg)}${copyBlock(L('또는 터미널에서 직접 실행'), cmd)}` });
    return;
  }
  btn.disabled = true;
  try {
    await api(`api/tasks/${id}/delete`, { confirm: typed });
    closeModal();
    state.tasks.delete(id);
    toast({ title: L('{id} 작업을 삭제했습니다', { id }), tone: 'green' });
    if (parseRoute().rest[0] === id) location.hash = '#/tasks';
    await poll({ force: true });
  } catch (e) {
    toast({ title: L('삭제하지 못했습니다'), meta: e.message, tone: 'red' });
    btn.disabled = false;
  }
}

async function actComment(btn) {
  const task = btn.dataset.task;
  const fid = btn.dataset.artifact || ''; // 결과물 화면에서 보낸 메시지면 그 결과물
  const ta = document.getElementById(feedbackId(task, fid));
  const message = ta?.value.trim();
  if (!message) { ta?.focus(); return; }
  const t = state.tasks.get(task);
  const art = fid ? t?.artifacts.find((a) => a.id === fid) : null;
  if (state.mode !== 'live') {
    const ai = aiName(t);
    commentModal = { task, fid, art, message };
    const on = !!t?.fresh; // 이미 예약된 작업은 켠 채로 (공개된 기록이 늦을 수 있어 바꿀 수 있게)
    const tx = commentTexts(commentModal, on);
    openModal({
      title: L('{ai}에게 메시지 전달', { ai }),
      body: html`<p>${L('정적 모드에서는 웹에서 직접 저장할 수 없습니다. 아래 내용을 {ai} 세션에 붙여넣으세요.', { ai })}</p>${freshOpen(t) ? html`<label class="check-field fresh-check"><input type="checkbox" data-change="fresh-pick" ${on ? raw('checked') : ''}>
        <span><b>${icon('refresh')} ${L('이 메시지는 새 대화에서 처리')}</b> — ${FRESH_PICK_HINT()}</span></label>` : ''}${ghIssueBlock({ title: tx.title, body: tx.msg, ai, files: true })}${copyBlock(L('{ai}에게 보낼 메시지', { ai }), tx.msg, 'msg')}${copyBlock(L('또는 터미널에서 직접 기록'), tx.cmd, 'cmd')}`,
    });
    return;
  }
  const pick = btn.closest('.actions')?.querySelector('[data-fresh-pick]');
  const fresh = !!(pick && pick.checked && !pick.disabled);
  btn.disabled = true;
  try {
    await api(`api/tasks/${task}/comments`, { message, ...(fid ? { artifact: fid } : {}), ...(fresh ? { fresh: true } : {}) });
    ta.value = ''; // 다시 그릴 때 보낸 글이 초안으로 남지 않게 (saveDrafts)
    state.freshPick.delete(task);
    toast({ title: fresh ? L('메시지를 보냈습니다 — 새 대화에서 처리합니다') : L('메시지를 보냈습니다'), meta: `${task}${fid ? ` · ${fid}` : ''} — ${L('{ai}에게 devtrack inbox 로 전달됩니다', { ai: aiName(t) })}`, tone: 'green' });
    await poll({ force: true });
  } catch (e) {
    toast({ title: L('보내지 못했습니다'), meta: e.message, tone: 'red' });
    btn.disabled = false;
  }
}

function effectiveTheme() {
  return document.documentElement.dataset.theme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
}
function syncThemeIcon() {
  $('#theme-btn').innerHTML = String(icon(effectiveTheme() === 'dark' ? 'sun' : 'moon'));
}
/** 언어 단추: 누르면 바뀔 언어를 보여 준다 (한국어 화면이면 EN, 영어 화면이면 한) */
function syncLangBtn() {
  const btn = $('#lang-btn');
  const en = getLang() === 'en';
  btn.textContent = en ? '한' : 'EN';
  btn.title = en ? '한국어로 보기' : 'Switch to English';
  btn.setAttribute('aria-label', btn.title);
}

async function onAction(el, ev) {
  const a = el.dataset.action;
  switch (a) {
    case 'decide': return actDecide(el);
    case 'comment': return actComment(el);
    case 'visual-request': return fillVisualRequest(el.dataset.task);
    case 'fab': return fabScroll(el.dataset.fab);
    case 'note-edit': return actNote(el, 'edit');
    case 'note-cancel': return actNote(el, 'cancel');
    case 'fresh': return actFresh(el, true);
    case 'fresh-off': return actFresh(el, false);
    case 'note-save': return actNote(el, 'save');
    case 'run-stop': return actRunStop(el);
    case 'card-stop': return actCardStop(el);
    case 'card-result': { const { key } = el.dataset; if (!state.openCards.delete(key)) state.openCards.add(key); return render({ auto: true }); }
    case 'task-complete': return openCompleteTask(el.dataset.task);
    case 'task-complete-go': return actCompleteTask(el);
    case 'task-cancel': return openCancelTask(el.dataset.task);
    case 'task-cancel-go': return actCancelTask(el);
    case 'task-resume': return openResumeTask(el.dataset.task);
    case 'task-resume-go': return actResumeTask(el);
    case 'task-agent': return openAgentTask(el.dataset.task);
    case 'task-agent-go': return actAgentTask(el);
    case 'task-model': return openModelTask(el.dataset.task);
    case 'task-model-go': return actModelTask(el);
    case 'task-delete': return openDeleteTask(el.dataset.task);
    case 'task-delete-go': return actDeleteTask(el);
    case 'choices': {
      const box = el.closest('.choice-box');
      $$('input[type="checkbox"]', box).forEach((i) => { i.checked = el.dataset.mode === 'all'; });
      box.dataset.dirty = '1';
      syncChoiceCount(box);
      return;
    }
    case 'rel-remove': return removeRelated(el);
    case 'gh-upload': return void window.open(el.dataset.url, '_blank', 'noopener');
    case 'gh-issue': {
      const { title, body, labels, marks = '', web } = el.dataset;
      const repo = ghRepo();
      if (!repo) return;
      let url = ghIssueUrl(repo, title, body + marks, labels);
      if (url.length > GH_URL_MAX) { // 긴 지시: 본문은 클립보드로, 이슈에는 붙여 넣을 자리와 표시(웹 주소 · 파일 폴더)만
        const ok = await copyText(body);
        url = ghIssueUrl(repo, title, `<!-- devtrack-paste-here: 본문이 길어 클립보드에 복사했습니다. 이 줄 아래에 붙여 넣으세요 (Ctrl+V / ⌘V). Body copied to the clipboard — paste it below. -->\n${marks}`, labels);
        toast(ok ? { title: L('본문이 길어 클립보드에 복사했습니다'), meta: L('열린 이슈의 본문에 붙여 넣고 Submit 하세요'), tone: 'blue', sticky: true }
          : { title: L('본문을 복사하지 못했습니다'), meta: L('보내기 창의 메시지를 직접 복사해 이슈 본문에 붙여 넣으세요'), tone: 'orange', sticky: true });
      }
      if (IS_ANDROID && !web) location.href = ghAppUrl(url); // GitHub 앱으로 (없으면 같은 주소의 웹)
      else window.open(url, '_blank', 'noopener');
      state.ghFolders.delete(title);
      return;
    }
    case 'copy': {
      const ok = await copyText(el.dataset.copy || '');
      const prev = el.innerHTML;
      el.innerHTML = ok ? `${icon('check')} ${L('복사됨')}` : L('복사 실패');
      setTimeout(() => { el.innerHTML = prev; }, 1400);
      return;
    }
    case 'theme': {
      const next = effectiveTheme() === 'dark' ? 'light' : 'dark';
      document.documentElement.dataset.theme = next;
      LS.set('theme', next);
      syncThemeIcon();
      return;
    }
    case 'lock': forgetKey(); location.reload(); return;
    case 'lang': {
      setLang(getLang() === 'en' ? 'ko' : 'en');
      applyStatic();
      syncLangBtn();
      updateChrome();
      return render({ keepScroll: true });
    }
    case 'art-view': {
      LS.set('artView', el.dataset.view === 'list' ? 'list' : 'grid');
      return render({ keepScroll: true });
    }
    case 'dash-view': {
      LS.set('dashView', el.dataset.view === 'list' ? 'list' : 'grid');
      return render({ keepScroll: true });
    }
    case 'dash-more': {
      const k = el.dataset.key;
      const open = !state.dashMore.has(k);
      if (open) state.dashMore.add(k); else state.dashMore.delete(k);
      await render({ keepScroll: true });
      // 접으면 목록이 짧아져 단추가 화면 위로 사라질 수 있다 — 단추가 보이게
      if (!open) $$('[data-action="dash-more"]').find((b) => b.dataset.key === k)?.scrollIntoView({ block: 'nearest' });
      return;
    }
    case 'art-sort': {
      LS.set('artSort', el.dataset.sort === 'task' ? 'task' : 'time');
      return render({ keepScroll: true });
    }
    case 'refresh': return poll({ force: true });
    case 'draft-clear': clearNewDraft(); return render({ keepScroll: true });
    case 'apply-update': return render({ keepScroll: true });
    case 'bell': {
      const dd = $('#notif-dd');
      const open = !dd.classList.contains('open');
      dd.classList.toggle('open', open);
      if (open) { renderDropdown(); LS.set('seenTs', Date.now()); updateChrome(); renderDropdown(); }
      return;
    }
    case 'desktop-notify': {
      if (LS.get('desktopNotify', false) && Notification.permission === 'granted') {
        LS.set('desktopNotify', false);
      } else {
        const p = await Notification.requestPermission();
        LS.set('desktopNotify', p === 'granted');
        if (p === 'granted') toast({ title: L('데스크톱 알림을 켰습니다'), meta: L('새 승인 요청이 오면 알려드립니다'), tone: 'green' });
      }
      renderDropdown();
      return;
    }
    case 'menu': document.body.classList.toggle('nav-open'); return;
    case 'modal-close': closeModal(); return;
    case 'modal-close-back': if (ev.target === el && state.pressed === el) closeModal(); return; // 창 안에서 글을 끌어 고르다 바깥에서 놓은 것은 닫지 않는다
    default:
  }
}

// ====================================================================== 시작
function bindEvents() {
  document.addEventListener('click', (ev) => {
    const actionEl = ev.target.closest('[data-action]');
    if (actionEl) {
      if (actionEl.tagName === 'BUTTON') ev.preventDefault();
      onAction(actionEl, ev);
      if (actionEl.dataset.action !== 'bell' && !actionEl.closest('#notif-dd')) $('#notif-dd').classList.remove('open');
      return;
    }
    if (ev.target.closest('[data-close-dd]')) $('#notif-dd').classList.remove('open');
    else if (!ev.target.closest('#notif-dd')) $('#notif-dd').classList.remove('open');
    if (ev.target.closest('.sidebar a')) document.body.classList.remove('nav-open');
    const row = ev.target.closest('tr[data-href]');
    if (row && !ev.target.closest('a')) location.hash = row.dataset.href;
  });
  document.addEventListener('input', (ev) => {
    if (ev.target.matches('#new-task-form input[name="related"]')) return syncRelated(ev.target.form);
    if (ev.target.id !== 'del-confirm') return;
    const go = $('#del-go');
    if (go) go.disabled = ev.target.value.trim().toUpperCase() !== go.dataset.task;
  });
  document.addEventListener('change', (ev) => {
    const el = ev.target.closest('[data-change]');
    if (el?.dataset.change === 'type-filter') location.hash = tasksHref({ ...parseRoute().q, type: el.value });
    if (el?.dataset.change === 'fresh-pick') syncFreshPick(el.checked);
    if (ev.target.matches('[data-fresh-pick]')) state.freshPick[ev.target.checked ? 'add' : 'delete'](ev.target.dataset.freshPick);
    if (ev.target.matches('#new-task-form select[name="type"]')) syncTypeFields(ev.target.form);
    if (ev.target.matches('#new-task-form [data-rel-add]')) addRelated(ev.target);
    if (ev.target.matches('.agent-field select[name="agent"]')) syncAgentCustom(ev.target);
    if (ev.target.matches('#new-task-form select[name="agent"], #new-task-form input[name="agent_custom"]')) syncModelFields(ev.target.form.querySelector('[data-model-fields]:not([data-prefix])'), agentValue(ev.target.form));
    if (ev.target.matches('#new-task-form select[name="review_by"]')) syncReviewFields(ev.target.form);
    if (ev.target.closest('#new-task-form')) syncReviewSame(ev.target.closest('#new-task-form'));
    if (ev.target.matches('[data-model-fields] select[name$="model_pick"]')) onModelPick(ev.target);
    if (ev.target.matches('[data-model-fields] input[name$="model_custom"]')) syncEfforts(ev.target.closest('[data-model-fields]'));
    const box = ev.target.closest('.choice-box');
    if (box) { box.dataset.dirty = '1'; syncChoiceCount(box); }
  });
  document.addEventListener('toggle', (ev) => {
    const d = ev.target;
    if (d.matches?.('details[data-key]')) state.details.set(d.dataset.key, d.open);
  }, true);
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') { closeModal(); $('#notif-dd').classList.remove('open'); document.body.classList.remove('nav-open'); }
    sendShortcut(ev);
  });
  window.addEventListener('hashchange', () => {
    // 같은 화면에서 필터만 바뀌면 스크롤 위치 유지
    const r = parseRoute();
    const key = [r.name, ...r.rest].join('/');
    render({ keepScroll: key === state.routeKey });
  });
  let tocTick = false;
  window.addEventListener('scroll', () => {
    if (tocTick || !$('.guide-toc')) return;
    tocTick = true;
    requestAnimationFrame(() => { tocTick = false; syncGuideToc(); });
  }, { passive: true });
  window.addEventListener('scroll', scheduleFab, { passive: true });
  window.addEventListener('resize', scheduleFab);
  document.addEventListener('focusin', scheduleFab);
  document.addEventListener('focusout', scheduleFab);
  FAB_MQ.addEventListener?.('change', scheduleFab);
  if ('ResizeObserver' in window) new ResizeObserver(scheduleFab).observe(document.body); // 그림이 늦게 뜨거나 접힌 칸을 펼 때
  matchMedia('(prefers-color-scheme: dark)').addEventListener?.('change', syncThemeIcon);
  setInterval(() => {
    $$('time[data-ts]').forEach((t) => { if (t.dataset.ts) t.textContent = fmtRel(t.dataset.ts); });
  }, 30000);
}

async function init() {
  document.documentElement.lang = getLang();
  applyStatic();
  syncLangBtn();
  syncThemeIcon();
  bindEvents();
  state.access = await checkAccess();
  if (state.access.state === 'locked') return showLock(state.access.auth); // 맞는 비밀번호를 넣으면 다시 불러온다
  state.mode = await detectMode();
  await poll({ force: true });
  if (state.access.state === 'unprotected') {
    toast({ title: L('비밀번호를 정했지만 이 웹 서버는 기록을 막지 않습니다'), tone: 'red', sticky: true,
      meta: L('data/ 폴더를 누구나 읽을 수 있습니다 — .htaccess 를 읽는 Apache 서버에 올리거나 devtrack serve 로 여세요') });
  }
  setInterval(() => { if (!document.hidden) poll(); }, POLL_MS);
  // 다른 탭에 있다가 돌아오면 다음 폴링을 기다리지 않고 바로 확인
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
  // 입력 칸에서 나오거나 누르기를 마치면, 입력 중이라 미뤄 둔 갱신을 반영 (클릭이 끝날 틈을 둔다)
  const later = () => setTimeout(applyPending, 600);
  $('#main').addEventListener('focusout', later);
  window.addEventListener('pointerdown', (ev) => { state.pointerDown = true; state.pressed = ev.target; }, true);
  for (const type of ['pointerup', 'pointercancel']) {
    window.addEventListener(type, () => { state.pointerDown = false; later(); }, true);
  }
}

init();
