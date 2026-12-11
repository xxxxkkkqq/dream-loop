import { requestJson, subscribeEvents, paths } from './api.mjs';
import { RunStores, EventBatcher, visibleRange } from './stores.mjs';

const root = document.querySelector('#app');
const query = new URLSearchParams(location.search);
const desktop = Boolean(window.__TAURI_INTERNALS__);
const defaultBackend = location.port === '4173' || desktop ? 'http://127.0.0.1:8787' : location.origin;

function savedLang() {
  try { return localStorage.getItem('dreamloop_lang') === 'en' ? 'en' : 'zh'; } catch { return 'zh'; }
}

const I18N = {
  zh: {
    brandSub: 'Agent Harness',
    newTask: '＋ 新任务',
    library: '可复用资产',
    recentTasks: '最近任务',
    pastRuns: '历史运行',
    emptyTasks: '你的第一个任务，从这里开始。',
    emptyRuns: '运行后会保留记录',
    online: '本地服务已连接',
    offline: '本地服务未连接',
    workbenchTitle: 'Dream Loop 工作台',
    workbenchSub: '探索 · 回放 · 策略进化',
    refresh: '刷新',
    context: '上下文',
    connection: '连接',
    processing: '处理中…',
    heroTitle: '让下一次尝试，站在这一次之上。',
    heroIntro: '描述一个代码或形式化证明任务。Dream Loop 准备题面与裁判，在隔离沙盒中探索，再通过回放进化策略。',
    requestLabel: '你想解决什么问题？',
    requestPlaceholder: '写清目标、输入输出和验收条件。证明任务请附上完整命题…',
    noHarness: '无可用 Harness',
    unavailable: '（不可用）',
    effort: '思考',
    gateOn: '审核开',
    gateOff: '审核关',
    startPrep: '开始准备',
    offlineHint: '离线演示使用确定性内置任务，不调用模型；不会把演示结果当成真实任务已完成。',
    onlineHint: '审核开启时，确认题面、基线和裁判边界后才会运行。候选代码不接触 API 密钥。',
    demoTitle: '快速体验离线示例',
    demoSum: '整数列表求和',
    demoRev: '字符串反转',
    disconnectedNotice: '后端尚未连接。点击右上角「连接」配置本地服务后重试。',
    yourRequest: '你的需求',
    pastRun: '历史运行',
    reviewHeading: '开始之前，确认这三个要素',
    reviewBadge: '等待人工审核',
    reviewDesc: '检查系统理解的任务题面、初始基线与裁判边界。隐藏测试不对探索 Agent 开放；有误可修改需求后重新准备。',
    problem: ['任务题面', '目标、约束与接口'],
    baseline: ['初始实现', '探索的起点基线'],
    evaluator: ['裁判说明', '评分规则与反作弊自检'],
    view: '查看',
    manifestVersion: 'Manifest 版本',
    sanityCheck: '裁判自检',
    notRecorded: '未记录',
    statementHash: '声明指纹',
    approveStart: '通过并开始探索',
    editRequest: '修改要求',
    cancelTask: '取消任务',
    editLabel: '修改后的完整需求',
    reprepare: '重新准备并检查',
    keepOriginal: '保留原任务',
    nodesTitle: '探索发现节点',
    nodesSub: '点击节点查看源码与诊断',
    nodesCount: n => `${n} 个节点`,
    waitingNodes: '等待第一批候选结果…',
    timelineTitle: '运行时间线',
    sseConnected: '实时连接',
    sseReconnecting: '正在重连',
    sseResetting: '事件已过期，正在重建快照',
    sseError: '事件已断开，点击刷新重连',
    sseResetNotice: '较早的事件已过期，已重新获取运行与节点快照。',
    sseConnecting: '事件连接中',
    emptyEvents: '运行事件将在这里更新，重连后自动补发。',
    runControls: '运行控制',
    pause: '暂停',
    resume: '继续运行',
    cancelRun: '取消运行',
    retryRun: '重试运行',
    libTitle: '可复用资产库',
    libIntro: '按需检索经过独立验证的代码与引理。列表仅加载摘要，打开条目才会读取源码。',
    libPlaceholder: '输入名称、签名或关键词…',
    search: '检索',
    viewSource: '查看源码',
    emptyLib: '还没有匹配的资产。新任务产生的候选必须通过独立验证，才可进入复用库。',
    settingsTitle: '连接设置',
    contextTitle: '运行上下文',
    nodeDetailTitle: '节点详情',
    artifactSource: '资产源码',
    candidateDiff: '候选 Diff',
    loading: '正在加载…',
    tokenHint: '访问令牌只保存在当前页面内存中，不写入 URL 或浏览器存储。',
    backendUrl: '后端地址',
    backendToken: '访问令牌',
    tokenPlaceholder: '已设置时留空可保留',
    reconnect: '重新连接',
    desktopReconnect: '重新连接 / 启动后端',
    desktopRestart: '重新启动后端',
    desktopRestartConfirm: '重新启动会中断当前后端连接和正在执行的工作。确认重新启动本地后端？',
    desktopHint: '桌面版点击重新连接可领取最新地址与令牌，后端已退出时会重新启动；仍无法连接可手动重新启动。浏览器版需先启动本地服务。',
    taskStatus: '任务状态',
    model: '模型',
    humanGate: '人工审核',
    gateClosedAudit: '关闭（已审计）',
    gateOpen: '开启',
    capSnapshot: '能力快照',
    execBoundary: '执行边界',
    execBoundaryDesc: '真实候选默认要求强沙盒（dlbox）。题面与父节点只读，候选输出目录可写；隐藏裁判、其他会话与运行数据库不对候选开放。',
    node: '节点',
    score: '分数',
    state: '状态',
    candidateCode: '候选源码',
    diagnostics: '评测诊断',
    noDiagnostics: '无诊断',
    reviewDelivery: '审阅与交付',
    reviewDeliveryDesc: '先重新评测，再提升和导出补丁。导出不会修改你的仓库，也不会自动合并。',
    reviewState: '审阅状态',
    probeReview: '重新评测并审阅',
    promote: '通过并提升',
    generatePatch: '生成交付补丁',
    viewDiff: '查看 Diff',
    downloadPatch: '下载交付物',
    confirmDisableGate: '关闭审核后，系统将跳过题面、初始实现和裁判的人工检查，自动启动隔离运行。此选择会写入审计记录。确认关闭审核？',
    errNetwork: '无法连接本地后端。请在「连接」设置中检查地址、访问令牌与服务状态。',
    errUrl: '请输入不含路径、凭据或查询参数的 HTTP(S) 后端地址。',
    errOrigin: '工作台只连接本地服务或当前页面同源服务。',
    errTokenRemoved: 'URL 中的访问令牌已移除。请在「连接」设置中输入令牌。',
    errDesktopFail: '桌面后端启动失败。可在连接设置中重新连接或启动后端。',
    errDesktopNetwork: '本地后端已失联。点击刷新可重新连接或启动后端；连接设置中也可手动重新启动。',
    errDesktopTimeout: '桌面后端启动超时，请在连接设置中重试，并检查 Python 环境与启动日志。',
    labels: {
      idle: '准备运行', drafting: '准备任务', sanity_check: '检查裁判', awaiting_confirmation: '等待审核',
      preparing_worktrees: '准备隔离工作区', running_explore: '探索中', dreaming: '策略回放中',
      review_ready: '结果可审阅', probe_gate: '复验完成', promoted: '已通过', merge_pending: '交付物已生成',
      merged: '已交付', completed: '已完成', paused: '已暂停', cancelling: '取消中', cancelled: '已取消',
      failed: '运行失败', archived: '已归档', ready: '就绪',
    },
  },
  en: {
    brandSub: 'Agent Harness',
    newTask: '＋ New Task',
    library: 'Library',
    recentTasks: 'Recent Tasks',
    pastRuns: 'Past Runs',
    emptyTasks: 'Start your first task here.',
    emptyRuns: 'Completed runs appear here.',
    online: 'Local backend connected',
    offline: 'Backend disconnected',
    workbenchTitle: 'Dream Loop Workbench',
    workbenchSub: 'Explore · Replay · Evolve',
    refresh: 'Refresh',
    context: 'Context',
    connection: 'Connection',
    processing: 'Working…',
    heroTitle: 'Let the next attempt stand on this one.',
    heroIntro: 'Describe a coding or formal proof task. Dream Loop prepares the spec and evaluator, explores in an isolated sandbox, and evolves the policy via replay.',
    requestLabel: 'What would you like to solve?',
    requestPlaceholder: 'Specify the goal, inputs/outputs, and acceptance criteria. Include the full theorem for proof tasks…',
    noHarness: 'No Harness',
    unavailable: ' (unavailable)',
    effort: 'Effort',
    gateOn: 'Review On',
    gateOff: 'Review Off',
    startPrep: 'Start',
    offlineHint: 'Offline demo uses deterministic built-in tasks without LLM calls.',
    onlineHint: 'When review is enabled, you approve the spec, baseline, and evaluator before execution. Candidates never see API keys.',
    demoTitle: 'Try an offline demo',
    demoSum: 'Sum Integer List',
    demoRev: 'Reverse String',
    disconnectedNotice: 'Backend is not connected. Open Connection settings in the top right to configure the local server.',
    yourRequest: 'Your Request',
    pastRun: 'Past Run',
    reviewHeading: 'Confirm these 3 artifacts before starting',
    reviewBadge: 'Awaiting Approval',
    reviewDesc: 'Inspect the task specification, baseline implementation, and evaluator boundaries. Hidden tests are never exposed to the agent.',
    problem: ['Task Spec', 'Goal, constraints & interface'],
    baseline: ['Baseline', 'Starting implementation'],
    evaluator: ['Evaluator', 'Scoring rules & sanity check'],
    view: 'Inspect',
    manifestVersion: 'Manifest Version',
    sanityCheck: 'Sanity Check',
    notRecorded: 'Not recorded',
    statementHash: 'Statement Hash',
    approveStart: 'Approve & Explore',
    editRequest: 'Edit Request',
    cancelTask: 'Cancel Task',
    editLabel: 'Updated request',
    reprepare: 'Re-prepare & Check',
    keepOriginal: 'Keep Original',
    nodesTitle: 'Discovery Nodes',
    nodesSub: 'Click any node to inspect code & diagnostics',
    nodesCount: n => `${n} nodes`,
    waitingNodes: 'Waiting for first candidates…',
    timelineTitle: 'Execution Timeline',
    sseConnected: 'Live',
    sseReconnecting: 'Reconnecting',
    sseResetting: 'History expired; rebuilding snapshots',
    sseError: 'Events disconnected; refresh to reconnect',
    sseResetNotice: 'Older events expired. Run and node snapshots have been reloaded.',
    sseConnecting: 'Connecting',
    emptyEvents: 'Run events stream here and backfill automatically on reconnect.',
    runControls: 'Run Controls',
    pause: 'Pause',
    resume: 'Resume',
    cancelRun: 'Cancel Run',
    retryRun: 'Retry Run',
    libTitle: 'Reusable Library',
    libIntro: 'Search independently verified code and lemmas on demand. Full source is loaded only when opened.',
    libPlaceholder: 'Search by name, signature, or keyword…',
    search: 'Search',
    viewSource: 'View Source',
    emptyLib: 'No matching items yet. Candidates must pass independent verification before admission.',
    settingsTitle: 'Connection Settings',
    contextTitle: 'Run Context',
    nodeDetailTitle: 'Node Detail',
    artifactSource: 'Asset Source',
    candidateDiff: 'Candidate Diff',
    loading: 'Loading…',
    tokenHint: 'Access token is kept in memory only and never written to the URL or browser storage.',
    backendUrl: 'Backend URL',
    backendToken: 'Access Token',
    tokenPlaceholder: 'Leave blank to keep existing token',
    reconnect: 'Reconnect',
    desktopReconnect: 'Reconnect / Start Backend',
    desktopRestart: 'Restart Backend',
    desktopRestartConfirm: 'Restarting disconnects the current backend and interrupts ongoing work. Restart the local backend?',
    desktopHint: 'Reconnect obtains a fresh address and token, starting the managed backend if stopped. If it remains unreachable, restart it manually. Browser mode needs a running local server.',
    taskStatus: 'Status',
    model: 'Model',
    humanGate: 'Human Review',
    gateClosedAudit: 'Off (audited)',
    gateOpen: 'On',
    capSnapshot: 'Capability Snapshot',
    execBoundary: 'Isolation Boundary',
    execBoundaryDesc: 'Real candidates run inside dlbox strong sandbox. Spec and parent nodes are read-only; hidden evaluators, other sessions, and the DB are inaccessible.',
    node: 'Node',
    score: 'Score',
    state: 'Verdict',
    candidateCode: 'Candidate Source',
    diagnostics: 'Evaluator Diagnostics',
    noDiagnostics: 'No diagnostics',
    reviewDelivery: 'Review & Delivery',
    reviewDeliveryDesc: 'Re-verify with probe gate, promote, and export a human-apply patch. Your repository is never modified automatically.',
    reviewState: 'Review Status',
    probeReview: 'Re-verify & Review',
    promote: 'Approve & Promote',
    generatePatch: 'Generate Patch',
    viewDiff: 'View Diff',
    downloadPatch: 'Download Patch',
    confirmDisableGate: 'Disabling review skips manual inspection of the spec, baseline, and evaluator and starts isolated execution automatically. This choice is audited. Continue?',
    errNetwork: 'Cannot reach local backend. Check URL, access token, and server status in Connection settings.',
    errUrl: 'Enter a clean HTTP(S) backend origin without path, credentials, or query parameters.',
    errOrigin: 'Workbench only connects to localhost or same-origin backends.',
    errTokenRemoved: 'Token in URL was stripped. Enter it in Connection settings instead.',
    errDesktopFail: 'Desktop backend failed to start. Reconnect or start it from Connection settings.',
    errDesktopNetwork: 'Local backend disconnected. Refresh to reconnect or start it, or restart it from Connection settings.',
    errDesktopTimeout: 'Desktop backend startup timed out. Retry from Connection settings and check Python environment and logs.',
    labels: {
      idle: 'Ready', drafting: 'Drafting', sanity_check: 'Sanity Check', awaiting_confirmation: 'Awaiting Review',
      preparing_worktrees: 'Preparing Worktrees', running_explore: 'Exploring', dreaming: 'Dreaming',
      review_ready: 'Review Ready', probe_gate: 'Probe Verified', promoted: 'Promoted', merge_pending: 'Patch Ready',
      merged: 'Delivered', completed: 'Completed', paused: 'Paused', cancelling: 'Cancelling', cancelled: 'Cancelled',
      failed: 'Failed', archived: 'Archived', ready: 'Ready',
    },
  },
};

const state = {
  lang: savedLang(),
  baseUrl: defaultBackend, token: '', connected: false, connection: 'closed', error: '', loading: false,
  capabilities: [], tasks: [], runs: [], task: null, run: null, page: 'workspace', menu: false,
  stores: new RunStores(), closeEvents: null, batcher: null, worker: null, topologyMetrics: null,
  epoch: 0, refreshTimer: null,
  runController: null, selectedController: null, connectionController: null, disposed: false,
  drawerController: null, drawer: null, detail: null, review: null,
  draft: { request: '', harness: '', model: '', effort: '', humanGate: true, acknowledged: false },
  editRequest: null, library: [], libraryQuery: '', frame: null, returnFocus: null,
};

const t = () => I18N[state.lang];
const terminal = new Set(['review_ready', 'probe_gate', 'promoted', 'merge_pending', 'merged', 'completed', 'cancelled', 'failed', 'archived']);
const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
const short = (value, length = 50) => String(value ?? '').slice(0, length);
const status = value => t().labels[value] || value || t().labels.ready;
const api = (path, options = {}) => requestJson(state.baseUrl, path, { ...options, token: state.token });
const post = (path, body) => api(path, { method: 'POST', body: JSON.stringify(body) });
const kv = (label, value) => `<div class="kv"><span>${esc(label)}</span><b>${esc(value)}</b></div>`;
const actionButton = (action, label, className = 'pill-btn', extra = '') =>
  `<button type="button" data-action="${action}" class="${className}" ${state.loading ? 'disabled' : ''} ${extra}>${label}</button>`;

function statusClass(val) {
  if (val === 'failed') return 'fail';
  if (['awaiting_confirmation', 'paused'].includes(val)) return 'warn';
  if (['completed', 'promoted', 'merged', 'review_ready', 'probe_gate', 'running_explore', 'dreaming'].includes(val)) return 'ok';
  return '';
}

function errorMessage(error) {
  if (error?.name === 'AbortError' || state.disposed) return;
  state.error = error?.message || String(error);
  if (error instanceof TypeError && /fetch|network/i.test(state.error)) {
    state.connected = false;
    state.error = desktop ? t().errDesktopNetwork : t().errNetwork;
  }
  if ([401, 403].includes(error?.status)) state.connected = false;
  queueRender();
}
function queueRender() { if (!state.disposed && state.frame === null) state.frame = requestAnimationFrame(() => { state.frame = null; render(); }); }
function selectedHarness() { return state.capabilities.find(item => item.id === state.draft.harness); }
function selectedModel() { return selectedHarness()?.models?.find(item => item.id === state.draft.model); }
function normalizeDraft() {
  const ready = state.capabilities.filter(item => item.installed && item.status === 'ready' && item.models?.length);
  if (!ready.some(item => item.id === state.draft.harness)) state.draft.harness = ready[0]?.id || '';
  const models = selectedHarness()?.models || [];
  if (!models.some(item => item.id === state.draft.model)) state.draft.model = models[0]?.id || '';
  const efforts = selectedModel()?.reasoning_effort || [];
  if (!efforts.includes(state.draft.effort)) state.draft.effort = efforts.includes('medium') ? 'medium' : efforts[0] || '';
}

function composer() {
  const tr = t();
  const harness = selectedHarness();
  const ready = state.capabilities.filter(item => item.models?.length);
  const models = harness?.models || [];
  const efforts = selectedModel()?.reasoning_effort || [];
  const offline = /mock|deterministic|demo/.test(`${harness?.id} ${state.draft.model}`);
  return `<div class="hero">
    <h1>${esc(tr.heroTitle)}</h1>
    <p class="hero-intro">${esc(tr.heroIntro)}</p>
    <form id="bootstrap-form" class="composer">
      <label class="request-label" for="request">${esc(tr.requestLabel)}</label>
      <textarea id="request" name="request" required maxlength="20000" placeholder="${esc(tr.requestPlaceholder)}" ${state.loading ? 'disabled' : ''}>${esc(state.draft.request)}</textarea>
      <div class="controls">
        <div class="controls-left">
          <label class="ctrl-pill">
            <span class="dot ${state.connected && state.draft.harness ? 'online' : 'offline'}"></span>
            <select id="harness" name="harness" ${state.loading ? 'disabled' : ''}>${ready.map(item => `<option value="${esc(item.id)}" ${item.id === state.draft.harness ? 'selected' : ''} ${!item.installed || item.status !== 'ready' ? 'disabled' : ''}>${esc(item.display_name)}${item.status !== 'ready' ? tr.unavailable : ''}</option>`).join('') || `<option value="">${esc(tr.noHarness)}</option>`}</select>
          </label>
          <label class="ctrl-pill">
            <select id="model" name="model" ${state.loading ? 'disabled' : ''}>${models.map(item => `<option value="${esc(item.id)}" ${item.id === state.draft.model ? 'selected' : ''}>${esc(item.display_name || item.id)}</option>`).join('')}</select>
          </label>
          ${efforts.length ? `<label class="ctrl-pill">${esc(tr.effort)} · <select id="effort" name="effort">${efforts.map(item => `<option ${item === state.draft.effort ? 'selected' : ''}>${esc(item)}</option>`).join('')}</select></label>` : ''}
          <label class="ctrl-pill ${state.draft.humanGate ? 'gate-on' : ''}">
            <select id="human-gate" name="human_gate">
              <option value="true" ${state.draft.humanGate ? 'selected' : ''}>${esc(tr.gateOn)}</option>
              <option value="false" ${!state.draft.humanGate ? 'selected' : ''}>${esc(tr.gateOff)}</option>
            </select>
            <span class="num-chip">${state.draft.humanGate ? '1' : '0'}</span>
          </label>
        </div>
        <button class="send-circle" type="submit" title="${esc(tr.startPrep)}" aria-label="${esc(tr.startPrep)}" ${state.loading || !state.connected || !state.draft.harness ? 'disabled' : ''}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><path d="M12 19V5M5 12l7-7 7 7"/></svg>
        </button>
      </div>
    </form>
    <p class="hint">${esc(offline ? tr.offlineHint : tr.onlineHint)}</p>
    ${harness?.id === 'mock' ? `<div class="demo-shortcuts" aria-label="${esc(tr.demoTitle)}"><small>${esc(tr.demoTitle)}</small><div><button type="button" data-demo="demo:python-sum">${esc(tr.demoSum)}</button><button type="button" data-demo="demo:python-reverse">${esc(tr.demoRev)}</button></div></div>` : ''}
    ${!state.connected ? `<div class="notice">${esc(tr.disconnectedNotice)}</div>` : ''}
  </div>`;
}

function reviewCard(task) {
  const tr = t();
  const manifest = task.metadata?.manifest || {};
  return `<section class="review" aria-labelledby="review-heading">
    <div class="review-head">
      <h2 id="review-heading">${esc(tr.reviewHeading)}</h2>
      <span class="status warn">${esc(tr.reviewBadge)}</span>
    </div>
    <div class="review-body">
      <p>${esc(tr.reviewDesc)}</p>
      <div class="review-files">${[['problem', ...tr.problem], ['baseline', ...tr.baseline], ['evaluator', ...tr.evaluator]].map(([kind, title, desc]) =>
        `<div class="review-file"><div><b>${esc(title)}</b><small>${esc(desc)}</small></div><button class="pill-btn" type="button" data-artifact="${kind}">${esc(tr.view)}</button></div>`).join('')}</div>
      ${kv(tr.manifestVersion, manifest.version || 1)}
      ${kv(tr.sanityCheck, manifest.sanity?.status || tr.notRecorded)}
      ${manifest.statement_hash ? kv(tr.statementHash, short(manifest.statement_hash, 26) + '…') : ''}
      ${state.editRequest !== null ? `<form id="edit-form" class="edit-form"><label for="edit-request">${esc(tr.editLabel)}</label><textarea id="edit-request" required maxlength="20000">${esc(state.editRequest)}</textarea><div class="actions"><button class="primary" ${state.loading ? 'disabled' : ''}>${esc(tr.reprepare)}</button>${actionButton('cancel-edit', tr.keepOriginal, 'pill-btn')}</div></form>` : ''}
    </div>
    <div class="review-foot">
      <div class="actions">${actionButton('confirm', tr.approveStart, 'primary')}${actionButton('edit', tr.editRequest, 'pill-btn')}${actionButton('cancel-task', tr.cancelTask, 'pill-btn')}</div>
    </div>
  </section>`;
}

function eventJournalMarkup() {
  const tr = t();
  const lines = state.stores.logs.recent(50);
  return lines.length ? lines.map(event => `<div class="journal-entry"><time>${esc(event.time || '')}</time><span class="event-type">${esc(event.type)}</span><p>${esc(event.text)}</p></div>`).join('') : `<p class="empty">${esc(tr.emptyEvents)}</p>`;
}

function eventJournal() {
  const tr = t();
  const lines = state.stores.logs.recent(50);
  return `<div id="event-journal" class="${lines.length ? 'journal' : ''}" role="log" aria-label="${esc(tr.timelineTitle)}">${eventJournalMarkup()}</div>`;
}

function taskContent() {
  const tr = t(), task = state.task, run = state.run;
  if (!task && !run) return composer();
  return `<div class="chat-column">
    <div class="request-message"><small>${esc(task ? tr.yourRequest : tr.pastRun)}</small>${esc(task?.request || run?.task_id || run?.run_id)}</div>
    ${task?.status === 'awaiting_confirmation' ? reviewCard(task) : ''}
    ${task && !run && task.status !== 'awaiting_confirmation' ? `<div class="notice">${esc(status(task.status))}${task.metadata?.error ? `：${esc(task.metadata.error)}` : ''}</div>` : ''}
    ${run ? `
      ${run.metadata?.error ? `<p class="error">${esc(run.metadata.error)}</p>` : ''}
      <div class="panel-card">
        <div class="panel-head"><h2>${esc(tr.nodesTitle)}</h2><small id="node-count">${esc(run.source || '')} · ${esc(tr.nodesCount(state.stores.topology.nodes.size))}${state.topologyMetrics?.bestScore > 0 ? ` · best ${state.topologyMetrics.bestScore.toFixed(3)}` : ''}</small></div>
        <div id="node-viewport" class="node-viewport" role="region" aria-label="${esc(tr.nodesTitle)}" tabindex="0"><div id="node-space" class="node-space"></div></div>
      </div>
      <div class="panel-card">
        <div class="panel-head"><h2>${esc(tr.timelineTitle)}</h2><small>${esc(({ connected: tr.sseConnected, reconnecting: tr.sseReconnecting, resetting: tr.sseResetting, error: tr.sseError, closed: tr.sseError })[state.connection] || tr.sseConnecting)}</small></div>
        ${eventJournal()}
      </div>
      <details class="run-controls"><summary>${esc(tr.runControls)}</summary><div class="actions">${['running_explore', 'dreaming'].includes(run.status) ? actionButton('pause', tr.pause) : ''}${run.status === 'paused' ? actionButton('resume', tr.resume, 'primary') : ''}${!terminal.has(run.status) && run.status !== 'cancelling' ? actionButton('cancel', tr.cancelRun, 'danger') : ''}${['failed', 'cancelled'].includes(run.status) ? actionButton('start', tr.retryRun) : ''}</div></details>
    ` : ''}
  </div>`;
}

function libraryContent() {
  const tr = t();
  return `<div class="lib-container">
    <h1>${esc(tr.libTitle)}</h1>
    <p class="muted">${esc(tr.libIntro)}</p>
    <form id="library-form" class="library-search">
      <input id="library-query" aria-label="${esc(tr.search)}" placeholder="${esc(tr.libPlaceholder)}" value="${esc(state.libraryQuery)}">
      <button class="primary" type="submit">${esc(tr.search)}</button>
    </form>
    ${state.library.length ? state.library.map(item => `<article class="library-item"><h2>${esc(item.name)}</h2><code>${esc(item.signature)}</code><p>${esc(item.summary)}</p><button class="pill-btn" data-library="${esc(item.item_id)}" type="button">${esc(tr.viewSource)}</button></article>`).join('') : `<p class="empty">${esc(tr.emptyLib)}</p>`}
  </div>`;
}

function drawerContent() {
  const tr = t(), drawer = state.drawer;
  if (!drawer) return '';
  let body = '';
  if (drawer.kind === 'settings') body = `<form id="settings-form" class="settings"><p class="muted">${esc(tr.tokenHint)}</p><label for="backend-url">${esc(tr.backendUrl)}<input id="backend-url" type="url" value="${esc(state.baseUrl)}" required ${desktop ? 'readonly' : ''}></label><label for="backend-token">${esc(tr.backendToken)}<input id="backend-token" type="password" autocomplete="off" placeholder="${esc(tr.tokenPlaceholder)}" ${desktop ? 'disabled' : ''}></label><button class="primary" type="submit" ${state.loading ? 'disabled' : ''}>${esc(desktop ? tr.desktopReconnect : tr.reconnect)}</button>${desktop ? actionButton('restart-backend', esc(tr.desktopRestart)) : ''}<small>${esc(tr.desktopHint)}</small></form>`;
  else if (drawer.kind === 'context') body = `${kv(tr.taskStatus, status(state.task?.status || state.run?.status))}${kv('Harness', state.task?.metadata?.harness_id || '—')}${kv(tr.model, state.task?.metadata?.model_id || '—')}${kv(tr.humanGate, state.task?.human_gate === false ? tr.gateClosedAudit : tr.gateOpen)}${kv(tr.capSnapshot, short(state.task?.metadata?.capability_snapshot_hash || tr.notRecorded, 26))}<h3>${esc(tr.execBoundary)}</h3><p class="muted">${esc(tr.execBoundaryDesc)}</p>${state.run ? kv('Run', state.run.run_id) : ''}`;
  else if (state.detail === null) body = `<p class="muted" role="status">${esc(tr.loading)}</p>`;
  else if (drawer.kind === 'node') body = nodeContent();
  else body = `${state.detail.summary ? `<p class="muted">${esc(state.detail.summary)}</p>` : ''}<pre>${esc(state.detail.content ?? state.detail.body ?? state.detail)}</pre>`;
  return `<div class="drawer-backdrop" data-action="close-drawer"></div><aside class="drawer" role="dialog" aria-modal="true" aria-label="${esc(drawer.title)}"><header class="drawer-head"><h2>${esc(drawer.title)}</h2><button class="pill-btn" data-action="close-drawer" type="button" aria-label="Close">✕</button></header><div class="drawer-body">${body}</div></aside>`;
}

function nodeContent() {
  const tr = t(), detail = state.detail, review = state.review, run = state.run;
  const canReview = ['review_ready', 'probe_gate', 'promoted', 'merge_pending'].includes(run?.status);
  return `${kv(tr.node, detail.node_id)}${kv(tr.score, Number(detail.score || 0).toFixed(4))}${kv(tr.state, detail.verdict || detail.status)}<h3>${esc(tr.candidateCode)}</h3><pre>${esc(detail.artifact || '')}</pre><h3>${esc(tr.diagnostics)}</h3><pre>${esc(detail.diagnostics || tr.noDiagnostics)}</pre>
    ${canReview ? `<h3>${esc(tr.reviewDelivery)}</h3><p class="muted">${esc(tr.reviewDeliveryDesc)}</p>${review ? kv(tr.reviewState, status(review.status)) : ''}${review?.metadata?.probe ? `<pre>${esc(JSON.stringify(review.metadata.probe, null, 2))}</pre>` : ''}
    <div class="actions">${!review ? actionButton('probe', tr.probeReview) : ''}${review?.status === 'probe_gate' ? actionButton('promote', tr.promote, 'primary') : ''}${review?.status === 'promoted' ? actionButton('merge', tr.generatePatch, 'primary') : ''}${review ? actionButton('show-diff', tr.viewDiff) : ''}${review?.status === 'merge_pending' ? actionButton('download', tr.downloadPatch, 'primary') : ''}</div>` : ''}`;
}

function render() {
  const tr = t();
  const active = document.activeElement;
  const focusKey = active?.id || (active?.dataset?.action ? `[data-action="${active.dataset.action}"]` : null);
  const selection = active?.tagName === 'TEXTAREA' ? [active.selectionStart, active.selectionEnd] : null;
  const contentScroll = document.querySelector('.content')?.scrollTop || 0;
  const nodesScroll = document.querySelector('#node-viewport')?.scrollTop || 0;
  const drawerScroll = document.querySelector('.drawer-body')?.scrollTop || 0;
  const currentStatus = state.run?.status || state.task?.status;
  const activeHarness = selectedHarness();

  root.innerHTML = `<div class="app ${state.menu ? 'menu-open' : ''}" ${state.loading ? 'aria-busy="true"' : ''}>
    <aside class="left" aria-label="Sidebar">
      <div class="sidebar-top">
        <div class="sidebar-head">
          <div class="brand"><span class="brand-mark">D</span>Dream Loop</div>
          <span class="count-pill">${esc(tr.brandSub)}</span>
        </div>
        <nav class="nav">
          ${actionButton('new-task', esc(tr.newTask), `nav-btn ${state.page === 'workspace' && !state.task && !state.run ? 'active' : ''}`)}
          ${actionButton('library', `<span>${esc(tr.library)}</span><span class="count-pill">${state.library.length}</span>`, `nav-btn ${state.page === 'library' ? 'active' : ''}`)}
        </nav>
        <div class="task-list">
          <h2 class="sidebar-heading">${esc(tr.recentTasks)}</h2>
          ${state.tasks.slice(0, 100).map(task => `<button type="button" class="session ${task.task_id === state.task?.task_id ? 'active' : ''}" title="${esc(short(task.request, 150))}" data-task="${esc(task.task_id)}"><span class="thread-name">${esc(short(task.request || task.task_id, 34))}</span><span class="thread-meta">${esc(status(task.status))}</span></button>`).join('') || `<p class="empty">${esc(tr.emptyTasks)}</p>`}
          <h2 class="sidebar-heading">${esc(tr.pastRuns)}</h2>
          ${(() => { const taskIds = new Set(state.tasks.map(task => task.task_id)); return state.runs.filter(item => !taskIds.has(item.task_id)).slice(0, 20).map(run => `<button class="run-link ${run.run_id === state.run?.run_id ? 'active' : ''}" data-run="${esc(run.run_id)}"><span class="thread-name">${esc(short(run.task_id || run.run_id, 28))}</span><span class="thread-meta">${esc(status(run.status))}</span></button>`).join('') || `<p class="empty">${esc(tr.emptyRuns)}</p>`; })()}
        </div>
      </div>
      <div class="sidebar-footer">
        <button type="button" class="harness-quota-box" data-action="settings">
          <div class="harness-box-row">
            <span>${esc(activeHarness?.display_name || 'Workbench')}</span>
            <span class="dot ${state.connected ? 'online' : 'offline'}"></span>
          </div>
          <div class="harness-box-sub">${esc(state.connected ? (state.draft.model || tr.online) : tr.offline)}</div>
        </button>
      </div>
    </aside>
    <main class="center" id="main">
      <header class="top">
        <div class="top-left">
          <button class="mobile-menu" data-action="menu" aria-label="Menu" type="button">☰</button>
          <div class="top-title">
            <b>${esc(short(state.task?.request || (state.page === 'library' ? tr.libTitle : state.run?.task_id || tr.workbenchTitle), 80))}</b>
            <small>${esc(state.task?.task_id || state.run?.run_id || tr.workbenchSub)}</small>
          </div>
        </div>
        <div class="top-actions">
          <span class="status ${statusClass(currentStatus)}" role="status">${state.loading ? esc(tr.processing) : esc(status(currentStatus))}</span>
          ${actionButton('toggle-lang', state.lang === 'zh' ? 'EN' : '中文', 'pill-btn')}
          ${actionButton('refresh', esc(tr.refresh), 'pill-btn')}
          ${actionButton('context', esc(tr.context), 'pill-btn')}
          ${actionButton('settings', esc(tr.connection), 'pill-btn')}
        </div>
      </header>
      <section class="content">
        <div id="error" class="error" role="alert">${esc(state.error)}</div>
        ${state.page === 'library' ? libraryContent() : taskContent()}
      </section>
    </main>
    ${drawerContent()}
  </div>`;

  document.documentElement.lang = state.lang === 'zh' ? 'zh-CN' : 'en';
  document.querySelector('.content').scrollTop = contentScroll;
  if (document.querySelector('#node-viewport')) { document.querySelector('#node-viewport').scrollTop = nodesScroll; renderNodes(); }
  if (document.querySelector('.drawer-body')) document.querySelector('.drawer-body').scrollTop = drawerScroll;
  if (focusKey) {
    const next = focusKey.startsWith('[') ? root.querySelector(focusKey) : document.getElementById(focusKey);
    next?.focus({ preventScroll: true });
    if (selection && next?.setSelectionRange) next.setSelectionRange(...selection);
  }
}

function renderNodes() {
  const viewport = document.querySelector('#node-viewport'), space = document.querySelector('#node-space');
  if (!viewport || !space) return;
  const nodes = state.stores.topology.reversedView();
  const range = visibleRange(nodes.length, viewport.scrollTop, viewport.clientHeight || 300);
  space.style.height = `${Math.max(range.height, 56)}px`;
  space.innerHTML = nodes.length ? nodes.slice(range.start, range.end).map((node, index) => `<button class="node-row" style="top:${(index + range.start) * 56}px" data-node="${esc(node.node_id)}" aria-label="${esc(node.node_id)}"><span class="node-label"><b>${esc(node.node_id)}</b><small>${esc(node.summary || node.status)}</small></span><span class="node-score">${Number(node.score || 0).toFixed(3)}</span></button>`).join('') : `<p class="empty">${esc(t().waitingNodes)}</p>`;
}

function renderStreamingUpdate() {
  const nodeCount = document.querySelector('#node-count');
  const journal = document.querySelector('#event-journal');
  if (!nodeCount || !journal || !state.run) { queueRender(); return; }
  const tr = t();
  nodeCount.textContent = `${state.run.source || ''} · ${tr.nodesCount(state.stores.topology.nodes.size)}${state.topologyMetrics?.bestScore > 0 ? ` · best ${state.topologyMetrics.bestScore.toFixed(3)}` : ''}`;
  journal.className = state.stores.logs.lines.length ? 'journal' : '';
  journal.innerHTML = eventJournalMarkup();
  renderNodes();
}

function requestTopologyMetrics(epoch) {
  if (!state.worker) return;
  try {
    state.worker.postMessage({ id: epoch, op: 'topology_metrics', payload: state.stores.topology.snapshot() });
  } catch {}
}

function terminateWorker() {
  if (state.worker) { try { state.worker.terminate(); } catch {} state.worker = null; }
  state.topologyMetrics = null;
}

function createRunWorker(epoch) {
  terminateWorker();
  if (typeof Worker !== 'function') return;
  try {
    const worker = new Worker('./src/worker.mjs', { type: 'module' });
    worker.addEventListener('message', event => {
      if (state.disposed || event.data?.id !== epoch || !event.data?.ok) return;
      state.topologyMetrics = event.data.result;
      renderStreamingUpdate();
    });
    state.worker = worker;
  } catch {}
}

async function work(fn) {
  if (state.loading || state.disposed) return;
  state.loading = true; state.error = ''; render();
  try { await fn(); } catch (error) { errorMessage(error); } finally { state.loading = false; if (!state.disposed) render(); }
}
function closeRun() {
  state.epoch++;
  terminateWorker();
  state.closeEvents?.(); state.closeEvents = null;
  state.batcher?.dispose(); state.batcher = null;
  state.runController?.abort(); state.runController = null;
  state.selectedController?.abort(); state.selectedController = null;
  clearTimeout(state.refreshTimer); state.refreshTimer = null;
  state.stores.dispose(); closeDrawer(false); state.connection = 'closed';
}
function abortError() { return new DOMException('Operation cancelled', 'AbortError'); }
function checkActive(signal) { if (state.disposed || signal?.aborted) throw abortError(); }
function waitForBackend(delay, signal) {
  checkActive(signal);
  return new Promise((resolve, reject) => {
    const abort = () => { clearTimeout(timer); reject(abortError()); };
    const timer = setTimeout(() => { signal.removeEventListener('abort', abort); resolve(); }, delay);
    signal.addEventListener('abort', abort, { once: true });
  });
}
async function desktopBackend({ restart = false, signal } = {}) {
  checkActive(signal);
  // The bridge exposes only these fixed commands; configuration stays at the
  // Rust defaults (managed workspace, dynamic port, no user-selected command).
  const invoke = async (command, args) => {
    checkActive(signal);
    const handle = await window.__TAURI_INTERNALS__.invoke(command, args);
    checkActive(signal);
    return handle;
  };
  if (restart) await invoke('stop_backend');
  let handle = await invoke('backend_status'), started = false;
  if (!handle.running && !['starting', 'stopping'].includes(handle.state)) {
    handle = await invoke('start_backend', { config: null }); started = true;
  }
  let delay = 200;
  for (let elapsed = 0; ; ) {
    if (handle.running && handle.base_url && handle.token) {
      const baseUrl = validateBackend(handle.base_url);
      if (!['127.0.0.1', 'localhost', '[::1]'].includes(new URL(baseUrl).hostname)) throw new Error(t().errOrigin);
      state.baseUrl = baseUrl; state.token = handle.token;
      return;
    }
    if (handle.state === 'failed' || handle.last_error) throw new Error(handle.last_error || t().errDesktopFail);
    if (elapsed + delay > 30000) throw new Error(t().errDesktopTimeout);
    await waitForBackend(delay, signal); elapsed += delay; delay = Math.min(delay * 2, 1000);
    handle = await invoke('backend_status');
    if (!handle.running && handle.state === 'stopped') {
      if (started) throw new Error(t().errDesktopFail);
      handle = await invoke('start_backend', { config: null }); started = true;
    }
  }
}
async function refreshLists(signal) {
  try {
    const [capabilities, tasks, runs] = await Promise.all([api('/api/harnesses', { signal }), api('/api/tasks', { signal }), api(paths.runs(), { signal })]);
    checkActive(signal);
    state.capabilities = capabilities.items || []; state.tasks = tasks.items || []; state.runs = Array.isArray(runs) ? runs : runs.items || [];
    state.connected = true; normalizeDraft();
  } catch (error) { if (!signal?.aborted) state.connected = false; throw error; }
}
function taskRun(id) { return state.runs.filter(item => item.task_id === id).sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)))[0] || null; }
async function refreshSelected(signal) {
  state.selectedController?.abort();
  const controller = new AbortController(); state.selectedController = controller;
  const abort = () => controller.abort();
  signal?.addEventListener('abort', abort, { once: true });
  if (signal?.aborted) controller.abort();
  const epoch = state.epoch, taskId = state.task?.task_id, runId = state.run?.run_id;
  try {
    const [task, run] = await Promise.all([taskId ? api(`/api/tasks/${encodeURIComponent(taskId)}`, { signal: controller.signal }) : null, runId ? api(paths.run(runId), { signal: controller.signal }) : null]);
    if (epoch !== state.epoch || controller.signal.aborted || state.disposed) return;
    if (task) state.task = task;
    if (run) state.run = run;
  } finally {
    signal?.removeEventListener('abort', abort); controller.abort();
    if (state.selectedController === controller) state.selectedController = null;
  }
}
async function refresh({ signal } = {}) {
  const epoch = state.epoch;
  await refreshLists(signal);
  if (epoch !== state.epoch) return;
  await refreshSelected(signal);
  if (epoch !== state.epoch) return;
  checkActive(signal);
  const run = state.task ? taskRun(state.task.task_id) : state.run;
  if (run && (run.run_id !== state.stores.runId || ['error', 'closed'].includes(state.connection))) {
    state.run = run; connectRun(run);
  }
}
async function reconnectBackend({ restart = false } = {}) {
  state.connectionController?.abort();
  closeRun(); state.connected = false;
  const controller = new AbortController(); state.connectionController = controller;
  try {
    if (desktop) {
      state.token = '';
      await desktopBackend({ restart, signal: controller.signal });
    }
    await refresh({ signal: controller.signal });
  } catch (error) {
    if (!controller.signal.aborted) state.connected = false;
    throw error;
  } finally {
    controller.abort();
    if (state.connectionController === controller) state.connectionController = null;
  }
}
function scheduleSelectedRefresh() {
  if (state.refreshTimer) return;
  const epoch = state.epoch;
  state.refreshTimer = setTimeout(async () => {
    state.refreshTimer = null;
    try { await refreshSelected(); if (epoch === state.epoch) queueRender(); } catch (error) { if (epoch === state.epoch) errorMessage(error); }
  }, 160);
}
function connectRun(run) {
  closeRun(); state.stores.switchRun(run.run_id); state.connection = 'connecting';
  const epoch = state.epoch, controller = new AbortController(); state.runController = controller;
  createRunWorker(epoch);
  const active = () => epoch === state.epoch && !controller.signal.aborted && !state.disposed;
  const batcher = new EventBatcher((events, cursor) => {
    if (!active()) return;
    state.stores.topology.apply(events, cursor);
    state.stores.logs.append(events.map(event => ({ type: event.type || event.event_type || 'event', time: String(event.occurred_at || event.created_at || '').slice(11, 19), text: short(typeof event.summary === 'string' ? event.summary : JSON.stringify(event.summary || {}), 400) })));
    requestTopologyMetrics(epoch);
    scheduleSelectedRefresh(); renderStreamingUpdate();
  });
  state.batcher = batcher;
  const loadTopology = async signal => {
    const nodes = [];
    let after = '', pages = 0;
    do {
      const page = await api(paths.topology(run.run_id, after), { signal });
      checkActive(signal);
      if (!active()) throw abortError();
      nodes.push(...(page.items || []));
      const next = page.next_cursor ?? page.next_after;
      if (!next || next === after || ++pages >= 20) break;
      after = next;
    } while (!signal.aborted);
    return nodes;
  };
  void (async () => {
    // Finish the initial load first, so a late initial page cannot overwrite a
    // cursor-expiry rebuild or a newer run's topology.
    const nodes = await loadTopology(controller.signal);
    if (!active()) return;
    state.stores.topology.load(nodes); requestTopologyMetrics(epoch); queueRender();
    state.closeEvents = subscribeEvents(state.baseUrl, run.run_id, 0,
      event => { if (active()) batcher.push(event); },
      error => { if (active()) errorMessage(error); }, state.token,
      connection => {
        if (active() && connection !== state.connection) {
          state.connection = connection;
          if (connection === 'connected') { state.connected = true; scheduleSelectedRefresh(); }
          queueRender();
        }
      },
      async (error, { signal }) => {
        if (!active()) throw abortError();
        const resume = Number(error.newest);
        if (!Number.isSafeInteger(resume) || resume < 1) return undefined;
        batcher.dispose();
        clearTimeout(state.refreshTimer); state.refreshTimer = null;
        state.selectedController?.abort(); state.selectedController = null;
        // newest was sampled before these snapshots. Replaying after it keeps
        // all events generated during the rebuild, rather than skipping them.
        const [snapshot, topology] = await Promise.all([
          api(paths.run(run.run_id), { signal }), loadTopology(signal),
        ]);
        checkActive(signal);
        if (!active()) throw abortError();
        state.stores.topology.clear(); state.stores.topology.load(topology);
        state.stores.topology.apply([], resume); state.stores.details.clear();
        state.stores.logs.clear(); state.stores.logs.append([{ type: 'stream.reset', text: t().sseResetNotice }]);
        if (state.drawer?.kind === 'node') closeDrawer(false);
        state.run = snapshot; requestTopologyMetrics(epoch); queueRender();
        return resume;
      });
  })().catch(error => {
    if (active()) { state.connection = 'error'; controller.abort(); errorMessage(error); }
  });
}
async function selectTask(taskId) {
  closeRun(); state.task = null; state.run = null; state.page = 'workspace'; state.menu = false; state.editRequest = null;
  const epoch = state.epoch, controller = new AbortController(); state.runController = controller;
  const task = await api(`/api/tasks/${encodeURIComponent(taskId)}`, { signal: controller.signal });
  if (epoch !== state.epoch || controller.signal.aborted || state.disposed) return;
  state.task = task; state.run = taskRun(taskId);
  if (state.run) connectRun(state.run);
}
async function selectRun(runId) {
  closeRun(); state.task = null; state.run = null; state.page = 'workspace'; state.menu = false;
  const epoch = state.epoch, controller = new AbortController(); state.runController = controller;
  const run = await api(paths.run(runId), { signal: controller.signal });
  if (epoch !== state.epoch || controller.signal.aborted || state.disposed) return;
  state.run = run; connectRun(run);
}
function closeDrawer(restoreFocus = true) {
  state.drawerController?.abort(); state.drawerController = null;
  state.drawer = null; state.detail = null; state.review = null;
  if (restoreFocus) { queueRender(); setTimeout(() => state.returnFocus?.isConnected && state.returnFocus.focus(), 0); }
}
async function openDrawer(kind, title, id, path) {
  closeDrawer(false); state.returnFocus = document.activeElement;
  state.drawer = { kind, title, id };
  state.detail = kind === 'node' ? state.stores.details.get(id) ?? null : null;
  const identity = state.drawer, epoch = state.epoch;
  if (!path) { render(); root.querySelector('.drawer button')?.focus(); return; }
  const controller = new AbortController(); state.drawerController = controller;
  render(); root.querySelector('.drawer button')?.focus();
  try {
    if (state.detail === null) {
      const detail = await api(path, { signal: controller.signal });
      if (controller.signal.aborted || epoch !== state.epoch || identity !== state.drawer) return;
      state.detail = detail;
      if (kind === 'node') state.stores.details.set(id, detail);
    }
    if (kind === 'node') {
      const reviews = await api(`/api/runs/${encodeURIComponent(state.run.run_id)}/reviews`, { signal: controller.signal });
      if (identity === state.drawer) state.review = (reviews.items || reviews || []).find(item => item.node_id === id) || null;
    }
  } catch (error) { if (epoch === state.epoch && identity === state.drawer) errorMessage(error); }
  finally { if (identity === state.drawer) queueRender(); }
}
async function taskAction(action, extra = {}) {
  const task = state.task;
  const body = { expected_version: task.version, task_manifest_version: task.metadata?.manifest?.version || 1, command_id: crypto.randomUUID(), ...extra };
  const hash = task.metadata?.manifest?.statement_hash;
  if (hash) body.statement_hash = hash;
  state.task = await post(`/api/tasks/${encodeURIComponent(task.task_id)}/${action}`, body);
  state.editRequest = null;
  await refresh();
}
async function reviewAction(action) {
  const run = state.run, nodeId = state.drawer?.id;
  if (!run || !nodeId) return;
  if (action === 'probe') state.review = await post(`/api/runs/${encodeURIComponent(run.run_id)}/reviews/probe`, { node_id: nodeId, command_id: crypto.randomUUID() });
  else if (state.review) state.review = await post(`/api/reviews/${encodeURIComponent(state.review.review_id)}/${action}`, { expected_version: state.review.version, command_id: crypto.randomUUID() });
  state.run = await api(paths.run(run.run_id));
}
async function downloadArtifact() {
  if (!state.review) return;
  const payload = await api(`/api/reviews/${encodeURIComponent(state.review.review_id)}/artifact`);
  const blob = new Blob([payload.content ?? payload.patch ?? ''], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob), link = document.createElement('a');
  link.href = url; link.download = payload.filename || `${state.review.review_id}.patch`; link.click();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}
function validateBackend(value) {
  const url = new URL(value);
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.pathname !== '/' || url.search || url.hash) throw new Error(t().errUrl);
  if (!['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname) && url.origin !== location.origin) throw new Error(t().errOrigin);
  return url.origin;
}
root.addEventListener('input', event => {
  if (event.target.id === 'request') state.draft.request = event.target.value;
  if (event.target.id === 'edit-request') state.editRequest = event.target.value;
  if (event.target.id === 'library-query') state.libraryQuery = event.target.value;
});
root.addEventListener('change', event => {
  const { id, value } = event.target;
  if (id === 'harness') { state.draft.harness = value; normalizeDraft(); render(); }
  if (id === 'model') { state.draft.model = value; normalizeDraft(); render(); }
  if (id === 'effort') state.draft.effort = value;
  if (id === 'human-gate') {
    if (value === 'false' && !state.draft.acknowledged) {
      state.draft.acknowledged = window.confirm(t().confirmDisableGate);
      state.draft.humanGate = !state.draft.acknowledged;
    } else state.draft.humanGate = value === 'true';
    render();
  }
});
root.addEventListener('submit', event => {
  event.preventDefault(); const formId = event.target.id;
  if (formId === 'bootstrap-form') void work(async () => {
    const draft = state.draft;
    const body = { request: draft.request, harness_id: draft.harness, model_id: draft.model, human_gate: draft.humanGate, auto_confirm_acknowledged: draft.acknowledged, command_id: crypto.randomUUID() };
    if (draft.effort) body.reasoning_effort = draft.effort;
    state.task = await post('/api/tasks/bootstrap', body); state.run = null;
    await refresh();
  });
  if (formId === 'edit-form') void work(() => taskAction('edit-request', { request: state.editRequest }));
  if (formId === 'library-form') void work(async () => { const result = await api(paths.librarySearch(state.libraryQuery)); state.library = result.items || result || []; });
  if (formId === 'settings-form') {
    const base = document.querySelector('#backend-url').value, token = document.querySelector('#backend-token').value;
    void work(async () => {
      if (!desktop) {
        const next = validateBackend(base);
        if (next !== state.baseUrl) state.token = '';
        state.baseUrl = next; if (token) state.token = token;
      }
      await reconnectBackend(); closeDrawer(false);
    });
  }
});
root.addEventListener('scroll', event => { if (event.target.id === 'node-viewport') renderNodes(); }, true);
root.addEventListener('click', event => {
  const tr = t();
  const button = event.target.closest('button,[data-action]');
  if (!button || button.disabled) return;
  if (button.dataset.task) return void work(() => selectTask(button.dataset.task));
  if (button.dataset.run) return void work(() => selectRun(button.dataset.run));
  if (button.dataset.node) return void openDrawer('node', tr.nodeDetailTitle, button.dataset.node, paths.node(state.run.run_id, button.dataset.node));
  if (button.dataset.artifact && state.task) return void openDrawer('artifact', ({ problem: tr.problem[0], baseline: tr.baseline[0], evaluator: tr.evaluator[0] })[button.dataset.artifact], button.dataset.artifact, `/api/tasks/${encodeURIComponent(state.task.task_id)}/artifacts/${button.dataset.artifact}`);
  if (button.dataset.library) return void openDrawer('library', tr.artifactSource, button.dataset.library, paths.libraryBody(button.dataset.library));
  if (button.dataset.demo) { state.draft.request = button.dataset.demo; render(); document.querySelector('#request')?.focus(); return; }
  const action = button.dataset.action;
  if (action === 'toggle-lang') {
    state.lang = state.lang === 'zh' ? 'en' : 'zh';
    try { localStorage.setItem('dreamloop_lang', state.lang); } catch {}
    render(); return;
  }
  if (action === 'new-task') { closeRun(); state.task = null; state.run = null; state.page = 'workspace'; state.menu = false; state.error = ''; state.editRequest = null; render(); return; }
  if (action === 'library') { closeRun(); state.task = null; state.run = null; state.page = 'library'; state.menu = false; render(); return; }
  if (action === 'menu') { state.menu = !state.menu; render(); return; }
  if (action === 'close-drawer') { closeDrawer(); return; }
  if (action === 'settings' || action === 'context') return void openDrawer(action, action === 'settings' ? tr.settingsTitle : tr.contextTitle);
  if (action === 'edit') { state.editRequest = state.task.request; render(); document.querySelector('#edit-request')?.focus(); return; }
  if (action === 'cancel-edit') { state.editRequest = null; render(); return; }
  if (action === 'refresh') return void work(() => reconnectBackend());
  if (action === 'restart-backend' && desktop) {
    if (window.confirm(tr.desktopRestartConfirm)) return void work(() => reconnectBackend({ restart: true }));
    return;
  }
  if (action === 'confirm') return void work(() => taskAction('confirm'));
  if (action === 'cancel-task') return void work(() => taskAction('cancel'));
  if (['pause', 'resume', 'cancel', 'start'].includes(action) && state.run) return void work(async () => { state.run = await post(`/api/runs/${encodeURIComponent(state.run.run_id)}/${action}`, { expected_version: state.run.version, command_id: crypto.randomUUID() }); if (action === 'start') connectRun(state.run); });
  if (['probe', 'promote', 'merge'].includes(action)) return void work(() => reviewAction(action));
  if (action === 'download') return void work(downloadArtifact);
  if (action === 'show-diff' && state.review) return void openDrawer('diff', tr.candidateDiff, state.review.review_id, `/api/reviews/${encodeURIComponent(state.review.review_id)}/diff`);
});
document.addEventListener('keydown', event => {
  if (event.key === 'Escape') { if (state.drawer) closeDrawer(); else { state.menu = false; render(); } }
  if (event.key === 'Tab' && state.drawer) {
    const focusables = [...root.querySelectorAll('.drawer button:not(:disabled),.drawer input:not(:disabled),.drawer textarea,.drawer select')];
    const first = focusables[0], last = focusables.at(-1);
    if (event.shiftKey && (document.activeElement === first || !document.activeElement.closest('.drawer'))) { event.preventDefault(); last?.focus(); }
    else if (!event.shiftKey && (document.activeElement === last || !document.activeElement.closest('.drawer'))) { event.preventDefault(); first?.focus(); }
  }
});
window.addEventListener('pagehide', () => {
  state.disposed = true; state.connectionController?.abort(); state.connectionController = null;
  closeRun(); if (desktop) state.token = '';
  if (state.frame !== null) { cancelAnimationFrame(state.frame); state.frame = null; }
});
window.addEventListener('pageshow', event => {
  if (event.persisted && state.disposed) { state.disposed = false; void initialize(); }
});
async function initialize() {
  state.loading = true;
  try {
    if (query.has('token')) { query.delete('token'); history.replaceState(null, '', `${location.pathname}${query.size ? `?${query}` : ''}${location.hash}`); state.error = t().errTokenRemoved; }
    if (!desktop && query.has('backend')) state.baseUrl = validateBackend(query.get('backend'));
    await reconnectBackend();
  } catch (error) { state.connected = false; errorMessage(error); }
  finally { state.loading = false; if (!state.disposed) render(); }
}
render(); void initialize();
