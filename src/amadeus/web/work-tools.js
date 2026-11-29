/* Work tool events stay separate from character dialogue and speech. */
'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const MODES = new Set(['off', 'read-only', 'workspace-write']);
  const EXECUTORS = new Set(['codex', 'deepseek-harness']);
  const ROUTES = new Set(['auto', 'deepseek-account', 'coding-plan']);
  const TERMINAL = new Set(['completed', 'failed', 'denied', 'cancelled', 'timeout', 'redacted', 'unavailable']);
  const ERROR_MESSAGES = {
    timeout: '任务已超过总时限（含排队），已请求停止执行；请检查写入范围内的文件状态后重试。',
    idle_timeout: '执行器持续没有新输出，已请求停止本次执行；请检查本机连接后重试。',
    process_exit_timeout: '执行器已报告本轮结束，但未及时退出，已请求终止；请检查已完成的修改。',
    executor_unavailable: '所选执行器不可用，请安装或配置后重试；不会自动改用其他执行器。',
    deepseek_harness_unavailable: 'deepseek-harness 不可用，请检查安装或连接配置；不会自动改用 Codex。',
    configuration_required: '请在 DSH 原生 profile 和账户连接中检查凭据或登录；Amadeus 不读取或复制账户文件。',
    cancelled: '本次工具调用已取消；此前已完成的修改不会自动回滚。',
    quota_exceeded: 'DSH 当前可用模型路线的额度不足，请检查原生账户或稍后重试。',
    rate_limited: '模型服务正在限流，请稍后重试。',
    access_denied: '当前 DSH 模型路线没有访问权限，请检查原生 profile 的连接配置。',
    model_configuration_error: 'DSH 原生 profile 的模型连接或适配器不可用，请检查连接后重试。',
    tool_activation_failed: 'DSH 原生工具初始化失败，请检查其配置后重试。',
    session_store_locked: '会话存储被占用，请确认仅运行一个 Amadeus worker；若上次进程已退出，由管理员确认后处理对应锁。',
    session_store_invalid: 'Harness 会话存储不可用，请检查私有运行目录并保留现有会话文件。',
    session_cwd_mismatch: '当前目录与已绑定的 Harness 会话不同，请新建 Amadeus 会话后继续。',
    session_scope_mismatch: 'Harness 会话归属不匹配，已阻止使用其他主体的会话；请新建会话。',
    bridge_unavailable: '本机 DSH MCP 桥接不可用，请检查 Node 和 server 连接；不会自动改用 Codex。',
    process_error: '执行器连接或进程发生错误，本次调用未能正常结束。',
    invalid_process_output: '执行器返回了无法识别的协议数据，本次结果未被采用。',
    output_limit: '工具返回内容超过大小限制，本次结果未完整回传。',
    incomplete_response: '工具调用未返回完整结果，请核验已经发生的文件修改。',
    sensitive_output: '工具返回内容包含疑似凭据，已隐藏。',
    agent_failed: '执行器报告本次调用失败，请依据实际返回内容排查。',
    unsupported_permission_mode: '所选执行器不支持当前权限模式，请调整模式或手动选择其他执行器。',
  };
  const ERROR_ALIASES = {quota: 'quota_exceeded', account_quota: 'quota_exceeded', rate_limit: 'rate_limited',
    missing_credential: 'configuration_required', invalid_credential: 'configuration_required',
    account_sign_in_required: 'configuration_required', ark_access_denied: 'access_denied',
    catalog_error: 'model_configuration_error', unknown_model: 'model_configuration_error',
    no_adapter: 'model_configuration_error', unsupported_tools: 'model_configuration_error',
    session_store_unavailable: 'session_store_invalid', session_store_limit: 'session_store_invalid',
    session_store_write_failed: 'session_store_invalid', server_start_failed: 'bridge_unavailable',
    server_disconnected: 'bridge_unavailable', server_exited: 'bridge_unavailable',
    protocol_error: 'invalid_process_output', frame_limit: 'output_limit', request_timeout: 'timeout', rpc_error: 'bridge_unavailable'};
  const STATUS = {running: '正在执行', starting: '准备执行', queued: '等待执行', completed: '执行完成',
    failed: '执行失败', denied: '已拒绝', cancelled: '已停止等待', timeout: '等待超时', redacted: '结果已隐藏',
    unavailable: '工具不可用', approval_required: '等待批准'};
  const KIND_LABELS = {thinking: '思考', tool_call: '调用', tool_result: '结果', tool_error: '错误',
    text: '输出', status: '状态', error: '错误', event: '事件', truncated: '提示'};
  let api, getSession = null, onModeChange = () => {}, chatBusy = false, requestBusy = false, writable = false, active = false;
  let identityEpoch = 0, requestController = null, currentTurn = null, turnSequence = 0;
  const MODE_KEY = 'amadeus.workTools.mode.';
  const EXECUTOR_KEY = 'amadeus.workTools.executor.';
  const SETTINGS_KEY = 'amadeus.workTools.settingsChanged';
  let identityBinding = null, preferenceScope = null, identityReady = Promise.resolve();
  let requestPromise = null, lastSettings = null, effectiveWorkspace = '', pendingMode = null, pendingExecutor = null;
  let executorPreference = false;

  function label(value = mode()) {
    return {'off': '关闭', 'read-only': '只读检查', 'workspace-write': '允许修改写入范围'}[value] || '关闭';
  }
  function setMode(value, persist = true) {
    value = MODES.has(value) ? value : 'off';
    $('tool-mode').value = value;
    if ($('work-tools-chat-mode')) $('work-tools-chat-mode').value = value;
    if (persist && preferenceScope) {
      try { localStorage.setItem(MODE_KEY + preferenceScope, value); } catch (_) {}
    }
    modeHelp(); renderSettingsStatus(); onModeChange();
  }
  function executorLabel(value = executor()) { return value === 'deepseek-harness' ? 'deepseek-harness' : 'Codex'; }
  function executor() { return EXECUTORS.has($('tool-executor')?.value) ? $('tool-executor').value : 'codex'; }
  function dshRoute() { return ROUTES.has($('work-tools-dsh-route')?.value) ? $('work-tools-dsh-route').value : 'auto'; }
  function routeLabel(value = dshRoute()) {
    return {'auto': '自动（Coding Plan 优先，额度不足切 DeepSeek）',
      'deepseek-account': '仅 DeepSeek 账号（跳过 Coding Plan）',
      'coding-plan': '仅 Coding Plan（不自动切换）'}[value] || '自动';
  }
  function setDshRoute(value) {
    $('work-tools-dsh-route').value = ROUTES.has(value) ? value : 'auto';
    modeHelp(); renderSettingsStatus();
  }
  function setExecutor(value, persist = true) {
    value = EXECUTORS.has(value) ? value : 'codex';
    $('tool-executor').value = value; $('work-tools-executor').value = value;
    if (persist) {
      executorPreference = true;
      if (preferenceScope) {
        try { localStorage.setItem(EXECUTOR_KEY + preferenceScope, value); } catch (_) {}
      }
    }
    modeHelp(); renderSettingsStatus();
  }
  async function restoreIdentity(epoch, binding) {
    let scope = null;
    try {
      const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(binding));
      scope = Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('');
    } catch (_) {}
    if (epoch !== identityEpoch) return;
    preferenceScope = scope;
    let saved = 'off', savedExecutor = null;
    try {
      saved = scope ? localStorage.getItem(MODE_KEY + scope) || 'off' : 'off';
      savedExecutor = scope ? localStorage.getItem(EXECUTOR_KEY + scope) : null;
    } catch (_) {}
    executorPreference = EXECUTORS.has(savedExecutor);
    setExecutor(executorPreference ? savedExecutor : 'codex', false);
    setMode(saved, false);
  }
  async function setIdentity(identity) {
    if (!identity || !['tenant', 'user', 'agent'].every(key => typeof identity[key] === 'string' && identity[key])) return;
    const binding = JSON.stringify(['tenant', 'user', 'agent'].map(key => identity[key]));
    if (binding === identityBinding) return identityReady;
    identityBinding = binding;
    const epoch = ++identityEpoch;
    requestController?.abort(); requestController = null; requestPromise = null;
    requestBusy = writable = active = false;
    preferenceScope = null; lastSettings = null; effectiveWorkspace = ''; pendingMode = pendingExecutor = null;
    executorPreference = false; setExecutor('codex', false); setMode('off', false);
    identityReady = restoreIdentity(epoch, binding);
    await identityReady;
    if (epoch === identityEpoch) void refresh();
  }

  function mode() { return MODES.has($('tool-mode')?.value) ? $('tool-mode').value : 'off'; }
  function modeHelp() {
    const workspace = effectiveWorkspace ? ' · 写入范围：' + effectiveWorkspace : '';
    const selected = ' · 执行器：' + executorLabel() + (lastSettings ? '（' + executorStatus(executor()) + '）' : '')
      + (executor() === 'deepseek-harness' ? ' · DSH 路由：' + routeLabel() : '');
    const fileAccess = '可读取范围外参考文件；范围外业务文件不可写入、删除或移动。';
    $('tool-mode-help').textContent = mode() === 'off' ? '当前工作工具：关闭' + selected + workspace + '；已配置的 Feed 仍可查询。执行任务时' + fileAccess :
      '当前工作工具：' + label() + selected + workspace + '；' + fileAccess +
      (mode() === 'read-only' ? '本轮不修改业务文件。' : '本轮只修改写入范围内的业务文件。') + '本轮暂停自动联网和专属记忆。';
  }
  function controls() {
    $('tool-mode').disabled = chatBusy;
    $('tool-executor').disabled = chatBusy; $('work-tools-executor').disabled = chatBusy;
    $('work-tools-dsh-route').disabled = requestBusy || chatBusy || active || !writable;
    if ($('work-tools-chat-mode')) $('work-tools-chat-mode').disabled = chatBusy;
    $('work-tools-fields').disabled = requestBusy || chatBusy || active || !writable;
    $('work-tools-refresh').disabled = requestBusy;
    modeHelp();
  }
  function setBusy(value) {
    const previous = chatBusy; chatBusy = Boolean(value);
    if (previous && !chatBusy && pendingMode !== null) {
      const next = pendingMode; pendingMode = null; setMode(next, false);
    }
    if (previous && !chatBusy && pendingExecutor !== null) {
      const next = pendingExecutor; pendingExecutor = null;
      executorPreference = EXECUTORS.has(next); setExecutor(next || lastSettings?.settings?.executor, false);
    }
    controls();
  }
  function reason(value) {
    const known = {not_installed: '未安装', executable_not_found: '未找到程序', codex_not_found: '未找到 Codex 程序',
      cli_not_found: '未找到 dsh 程序', node_not_found: '未找到 Node.js', native_launcher_required: '启动方式不可用',
      server_not_found: '未找到本机 DSH MCP server', bridge_not_found: '未找到 Node MCP 桥接组件',
      desktop_runtime_not_found: '未找到受支持的 Harness Desktop 安装',
      windows_launcher_required: '当前受控启动器需要 Windows',
      mxc_unavailable: '本机无法启用 Codex 所需的 MXC 写入保护',
      boundary_adapter_unavailable: '缺少受支持的文件写入限制适配',
      executor_runtime_conflict: '执行器程序、依赖或控制文件位于业务写入范围内',
      executor_runtime_unavailable: '执行器私有运行目录不可用',
      workspace_unavailable: '写入范围不可用', closed: '已关闭',
      configuration_required: '需要配置', unsupported_permission_mode: '不支持当前权限模式', disabled: '已关闭'};
    return value ? (Object.hasOwn(known, value) ? known[value] : String(value).slice(0, 200)) : '';
  }
  function showSettings(value) {
    lastSettings = value;
    const settings = value.settings || {};
    effectiveWorkspace = value.file_access?.write_root || settings.workspace_root || '';
    $('work-tools-workspace').value = settings.workspace_root || '';
    if (!executorPreference) setExecutor(settings.executor, false);
    setDshRoute(settings.dsh_route || 'auto');
    writable = value.can_write !== false;
    active = Boolean(value.active);
    renderSettingsStatus(); controls();
  }
  function executorStatus(name) {
    const info = (name === 'codex' ? lastSettings?.codex : lastSettings?.deepseek_harness) || {};
    if (!info.available) return '不可用' + (info.reason ? ' · ' + reason(info.reason) : '');
    if (mode() !== 'off' && Array.isArray(info.supported_modes) && !info.supported_modes.includes(mode())) return '不支持当前权限模式';
    if (name === 'deepseek-harness') return (info.connected === true ? 'MCP 已连接' : 'MCP 待初始化')
      + ' · 路由：' + (info.route_label || routeLabel()) + ' · 模型凭据尚未验证';
    return '可用';
  }
  function renderSettingsStatus() {
    if (!lastSettings) return;
    const value = lastSettings, settings = value.settings || {};
    const lines = [
      '当前对话工具：' + label() + '（按当前身份保存）',
      '当前执行器：' + executorLabel() + '（按当前身份保存，不自动切换）',
      'DSH 路由：' + routeLabel(settings.dsh_route || 'auto') + '（本轮所有 DSH 子任务共用，不按子任务切换）',
      '已生效写入范围：' + (effectiveWorkspace || '尚未读取'),
      '可读取操作系统允许访问的范围外参考文件；参考路径不会扩大写入范围。',
      '范围外业务文件不可写入、删除或移动；' + (mode() === 'workspace-write' ? '当前仅允许修改写入范围内业务文件。' : '当前不修改业务文件。'),
      '宿主默认执行器：' + executorLabel(settings.executor),
      'Codex：' + executorStatus('codex'),
      'deepseek-harness：' + executorStatus('deepseek-harness'),
    ];
    if (value.deepseek_harness) lines.push('Harness 的原生 headless profile 与凭据由 DSH server 管理；连接初始化不代表模型认证或额度已验证。自动模式才使用 server 内部兜底，强制路由不会先尝试已耗尽的 Coding Plan。');
    if (active) lines.push('工具正在工作，结束后可修改连接设置。');
    if (value.configuration_error) lines.push('现有工作工具配置无法读取，请检查写入范围并重新保存。');
    if (!writable) lines.push('当前凭据只可查看设置。');
    $('work-tools-status').textContent = lines.join('\n');
  }
  function settingsError(error) {
    if (error.status === 401) return '需要有效访问凭据才能读取工作工具设置。';
    if (error.status === 403) return '当前访问凭据没有工作工具设置权限。';
    return error.name === 'AbortError' ? '' : error.message || '工作工具设置暂不可用。';
  }
  async function refresh() {
    if (!api) return;
    if (requestBusy) return requestPromise;
    const operation = performRefresh(); requestPromise = operation;
    try { return await operation; }
    finally { if (requestPromise === operation) requestPromise = null; }
  }
  async function performRefresh() {
    const epoch = identityEpoch;
    requestBusy = true; controls();
    $('work-tools-status').textContent = '正在检测工作工具…';
    const controller = new AbortController(); requestController = controller;
    try {
      const response = await api('/api/settings/work-tools', {signal: controller.signal});
      const result = await response.json();
      if (epoch === identityEpoch) showSettings(result);
    } catch (error) {
      if (epoch === identityEpoch) { writable = false; $('work-tools-status').textContent = settingsError(error); }
    } finally {
      if (epoch === identityEpoch) { requestBusy = false; requestController = null; controls(); }
    }
  }
  async function prepareTurn() {
    if (!identityBinding) {
      const config = await (await api('/api/config')).json();
      await setIdentity(config.identity);
    }
    await identityReady;
    if (requestPromise) await requestPromise;
    await refresh();
    return Object.freeze({tool_mode: mode(), executor: executor()});
  }
  async function save(event) {
    event.preventDefault();
    if (!api || requestBusy || chatBusy || active || !writable || !$('work-tools-form').reportValidity()) return;
    const operation = performSave(); requestPromise = operation;
    try { return await operation; }
    finally { if (requestPromise === operation) requestPromise = null; }
  }
  async function performSave() {
    const epoch = identityEpoch;
    const body = {workspace_root: $('work-tools-workspace').value.trim(), executor: executor(), dsh_route: dshRoute()};
    requestBusy = true; controls();
    $('work-tools-status').textContent = '正在保存工作工具设置…';
    const controller = new AbortController(); requestController = controller;
    try {
      const response = await api('/api/settings/work-tools', {method: 'PUT', body: JSON.stringify(body), signal: controller.signal});
      const result = await response.json();
      if (epoch === identityEpoch) {
        showSettings(result); setMode(mode()); setExecutor(executor());
        $('work-tools-status').textContent = '写入范围、默认执行器与 DSH 路由已应用。\n' + $('work-tools-status').textContent;
        try { localStorage.setItem(SETTINGS_KEY, String(Date.now()) + ':' + Math.random()); } catch (_) {}
      }
    } catch (error) {
      if (epoch === identityEpoch) {
        if (error.status === 401 || error.status === 403) writable = false;
        $('work-tools-status').textContent = settingsError(error);
      }
    } finally {
      if (epoch === identityEpoch) { requestBusy = false; requestController = null; controls(); }
    }
  }

  function disableApproval(card, label) {
    for (const button of card.buttons || []) button.disabled = true;
    card.pending = false;
    if (label && card.approvalStatus) card.approvalStatus.textContent = label;
  }
  function finishTurn({completed = false, cancelled = false} = {}) {
    if (!currentTurn || currentTurn.finished) return;
    currentTurn.finished = true;
    for (const card of currentTurn.cards.values()) {
      if (card.pending) disableApproval(card, '这次调用的批准已失效。');
      else disableApproval(card);
      if (!TERMINAL.has(card.status)) {
        card.element.dataset.status = cancelled ? 'cancelled' : 'failed';
        card.statusElement.textContent = cancelled ? '已停止等待。' : completed ? '等待已结束，未收到执行结果。' : '本次执行未完成。';
      }
    }
  }
  function resetEvents() {
    finishTurn({cancelled: true});
    currentTurn = null;
    $('tool-events').replaceChildren();
  }
  function beginTurn(sessionId) {
    resetEvents();
    currentTurn = {sessionId, sequence: ++turnSequence, cards: new Map(), finished: false};
  }
  const FILE_EXTENSIONS = 'txt|md|markdown|py|js|mjs|ts|tsx|jsx|json|jsonl|yaml|yml|toml|ini|cfg|conf|log|csv|tsv|html|css|xml|sh|ps1|bat|cmd|java|c|cc|cpp|h|hpp|go|rs|rb|php|sql|tex|ipynb';
  const FILE_EXTENSION_TEST = new RegExp(`\\.(?:${FILE_EXTENSIONS})$`, 'i');
  const BARE_FILE_TEST = new RegExp(`^[^<>:"|?*\\n]{1,160}\\.(?:${FILE_EXTENSIONS})$`, 'i');
  function looksLikeFile(value) {
    const text = String(value || '').trim();
    if (!text || /^https?:\/\//i.test(text)) return false;
    if (/^file:\/\//i.test(text)) return true;
    if (text.includes(':') && !/^[A-Za-z]:[\\/]/.test(text)) return false;
    if (/^(?:[A-Za-z]:[\\/]|\\\\|\/|\.{0,2}[\\/])/.test(text)) return FILE_EXTENSION_TEST.test(text);
    if (/[\\/]/.test(text)) return FILE_EXTENSION_TEST.test(text);
    return BARE_FILE_TEST.test(text) && !/[\r\n]/.test(text);
  }
  function cellFileTarget(value) {
    const text = String(value || '').trim();
    return text && /\s/.test(text) && looksLikeFile(text) ? text : null;
  }
  function formatBytes(value) {
    const size = Number(value);
    if (!Number.isFinite(size) || size < 0) return '';
    if (size < 1024) return size + ' B';
    if (size < 1024 * 1024) return (size / 1024).toFixed(1) + ' KB';
    return (size / (1024 * 1024)).toFixed(1) + ' MB';
  }
  function fileDialog() {
    let dialog = $('tool-file-viewer');
    if (dialog) return dialog;
    dialog = document.createElement('dialog');
    dialog.id = 'tool-file-viewer'; dialog.className = 'file-viewer';
    const head = document.createElement('div'); head.className = 'file-viewer-head';
    const title = document.createElement('strong'); title.dataset.fileTitle = '';
    const close = document.createElement('button'); close.type = 'button'; close.textContent = '关闭';
    head.append(title, close);
    const meta = document.createElement('p'); meta.className = 'hint'; meta.dataset.fileMeta = '';
    const content = document.createElement('pre'); content.dataset.fileContent = '';
    dialog.append(head, meta, content);
    document.body.append(dialog);
    close.onclick = () => dialog.close();
    dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
    return dialog;
  }
  async function openFileViewer(target) {
    const sessionId = typeof getSession === 'function' ? getSession() : null;
    const dialog = fileDialog();
    const title = dialog.querySelector('[data-file-title]');
    const meta = dialog.querySelector('[data-file-meta]');
    const content = dialog.querySelector('[data-file-content]');
    let path = String(target || '');
    if (/^file:\/\//i.test(path)) {
      try {
        path = decodeURIComponent(new URL(path).pathname);
        if (/^\/[A-Za-z]:/.test(path)) path = path.slice(1);
      } catch (_) { /* Keep the original path for the backend to reject. */ }
    }
    title.textContent = path;
    meta.textContent = '';
    content.textContent = '正在读取…';
    if (!dialog.open) dialog.showModal();
    else dialog.focus();
    if (!sessionId) { content.textContent = '当前没有可读取文件的会话。'; return; }
    try {
      const response = await api(`/api/work-tools/file?session_id=${encodeURIComponent(sessionId)}&path=${encodeURIComponent(path)}`);
      const result = await response.json();
      title.textContent = result.name || path;
      meta.textContent = [result.path || path, formatBytes(result.size),
        result.truncated ? '仅显示前 200,000 字符' : ''].filter(Boolean).join(' · ');
      content.textContent = typeof result.content === 'string' ? result.content : '';
    } catch (error) {
      title.textContent = path;
      content.textContent = error?.status === 403 ? '该文件属于本机私有配置，不能在页面内查看。'
        : error?.status === 415 ? '这是二进制文件，无法在页面内查看。'
        : error?.status === 413 ? '文件超过 2 MB，未在页面内打开。'
        : error?.status === 404 ? '文件不存在或不是普通文件。'
        : error?.message || '文件无法在页面内查看。';
    }
  }
  function fileLink(target, display) {
    if (/^https?:\/\//i.test(target)) {
      const link = document.createElement('a');
      link.href = target; link.textContent = display;
      link.target = '_blank'; link.rel = 'noopener noreferrer';
      return link;
    }
    const link = document.createElement('a');
    link.href = '#'; link.className = 'file-link'; link.textContent = display;
    link.title = '点击查看文件';
    link.onclick = event => { event.preventDefault(); event.stopPropagation(); void openFileViewer(target); };
    return link;
  }
  function trimUrl(value) {
    let url = String(value).replace(/[.,;:!?，。；：！？]+$/u, '');
    while (url && /[)\]}>]$/.test(url)) {
      const open = (url.match(/[(\[{<]/g) || []).length;
      const shut = (url.match(/[)\]}>]/g) || []).length;
      if (shut <= open) break;
      url = url.slice(0, -1);
    }
    return url;
  }
  const EXT = `(?:${FILE_EXTENSIONS})`;
  const PATH_END = '(?=$|[\\s,;。)）\\]】"\'`|])';
  const LINK_PATTERNS = [
    {kind: 'http', expression: /https?:\/\/[^\s<>"'`]+/iy},
    {kind: 'fileurl', expression: /file:\/\/\/?[^\s<>"'`]+/iy},
    {kind: 'quoted', quote: '`', expression: /`([^`\n]{1,500})`/y},
    {kind: 'quoted', quote: '"', expression: /"([^"\n]{1,500})"/y},
    {kind: 'quoted', quote: "'", expression: /'([^'\n]{1,500})'/y},
    {kind: 'table', expression: new RegExp('\\|[ \\t]*([^|\\n]{1,160}?\\.' + EXT + ')(?=\\s*\\|)', 'iy')},
    {kind: 'path', expression: new RegExp('(?:[A-Za-z]:[\\\\/]|\\\\\\\\|\\.{0,2}[\\\\/]|[\\w.@-]+[\\\\/])[^\\n<>"|?*]{0,300}?\\.' + EXT + PATH_END, 'iy')},
    {kind: 'path', expression: new RegExp('(?<![\\w./\\\\])[\\w@.-]+\\.' + EXT + '(?![A-Za-z0-9_])', 'iy')},
  ];
  function buildLinkCandidate(pattern, match, index) {
    const whole = match[0];
    if (pattern.kind === 'http' || pattern.kind === 'fileurl') {
      const target = trimUrl(whole);
      if (!target) return null;
      return {start: index, end: index + target.length, target, display: target, prefix: '', suffix: ''};
    }
    if (pattern.kind === 'quoted') {
      const inner = match[1];
      if (!looksLikeFile(inner)) return null;
      return {start: index, end: index + whole.length, target: inner, display: inner,
        prefix: pattern.quote, suffix: pattern.quote};
    }
    if (pattern.kind === 'table') {
      const target = match[1].trim();
      if (!target || !looksLikeFile(target)) return null;
      const start = index + whole.indexOf(target);
      return {start, end: start + target.length, target, display: target, prefix: '', suffix: ''};
    }
    const target = whole;
    if (!looksLikeFile(target)) return null;
    return {start: index, end: index + whole.length, target, display: target, prefix: '', suffix: ''};
  }
  function findTextLinks(value) {
    const text = String(value ?? '');
    const links = [];
    for (let index = 0; index < text.length; index += 1) {
      let best = null;
      for (const pattern of LINK_PATTERNS) {
        pattern.expression.lastIndex = index;
        const match = pattern.expression.exec(text);
        if (!match || match.index !== index) continue;
        const candidate = buildLinkCandidate(pattern, match, index);
        if (!candidate) continue;
        if (!best || candidate.end - candidate.start > best.end - best.start) best = candidate;
      }
      if (best) {
        links.push(best);
        index = best.end - 1;
      }
    }
    return links;
  }
  function linkify(root) {
    if (!root || typeof document.createTreeWalker !== 'function' || typeof NodeFilter === 'undefined') return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        const parent = node.parentElement;
        if (!parent || parent.closest('a, code, pre')) return NodeFilter.FILTER_REJECT;
        return node.nodeValue && node.nodeValue.trim() ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT;
      },
    });
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const node of nodes) {
      const text = node.nodeValue;
      const cell = node.parentElement?.closest?.('td, th');
      const cellTarget = cell ? cellFileTarget(text) : null;
      if (cellTarget) {
        node.replaceWith(fileLink(cellTarget, cellTarget));
        continue;
      }
      const links = findTextLinks(text);
      if (!links.length) continue;
      const fragment = document.createDocumentFragment();
      let last = 0;
      for (const link of links) {
        if (link.start > last) fragment.append(document.createTextNode(text.slice(last, link.start)));
        if (link.prefix) fragment.append(document.createTextNode(link.prefix));
        fragment.append(fileLink(link.target, link.display));
        if (link.suffix) fragment.append(document.createTextNode(link.suffix));
        last = link.end;
      }
      if (last < text.length) fragment.append(document.createTextNode(text.slice(last)));
      node.replaceWith(fragment);
    }
  }
  function renderLinkedText(container, text) {
    const value = String(text ?? '');
    let last = 0;
    for (const link of findTextLinks(value)) {
      if (link.start > last) container.append(document.createTextNode(value.slice(last, link.start)));
      if (link.prefix) container.append(document.createTextNode(link.prefix));
      container.append(fileLink(link.target, link.display));
      if (link.suffix) container.append(document.createTextNode(link.suffix));
      last = link.end;
    }
    if (last < value.length) container.append(document.createTextNode(value.slice(last)));
  }
  function stepPreview(entry) {
    const text = String(entry.text || '').trim();
    if (entry.kind === 'tool_call') {
      try {
        const parsed = JSON.parse(text);
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          const command = parsed.command || parsed.cmd || parsed.path || parsed.file || parsed.query;
          if (typeof command === 'string' && command.trim()) return command.trim().slice(0, 120);
        }
      } catch (_) { /* Fall back to the first line. */ }
    }
    return text.split('\n')[0].slice(0, 120);
  }
  function appendStep(container, entry, open) {
    if (!entry || typeof entry !== 'object' || !Object.hasOwn(KIND_LABELS, entry.kind)) return null;
    const kind = entry.kind;
    const step = document.createElement('details');
    step.className = 'tool-step'; step.dataset.kind = kind; step.open = Boolean(open);
    const summary = document.createElement('summary'); summary.className = 'tool-step-summary';
    const tag = document.createElement('span'); tag.className = 'tool-line-kind'; tag.textContent = KIND_LABELS[kind];
    summary.append(tag);
    if (typeof entry.tool === 'string' && entry.tool) {
      const tool = document.createElement('span'); tool.className = 'tool-line-tool'; tool.textContent = entry.tool;
      summary.append(tool);
    }
    const preview = document.createElement('span'); preview.className = 'tool-step-preview';
    preview.textContent = stepPreview(entry);
    summary.append(preview);
    const body = document.createElement('div'); body.className = 'tool-step-body';
    // Execution steps are a record, not clickable evidence. File links belong
    // only to the final output produced by the run.
    body.textContent = String(entry.text || '');
    step.append(summary, body);
    container.append(step);
    return step;
  }
  function appendLine(card, entry, options = {}) {
    const step = appendStep(card.transcript, entry, options.open !== false);
    if (!step) return;
    card.trace.hidden = false;
    card.trace.open = true;
    card.transcript.scrollTop = card.transcript.scrollHeight;
    card.traceSummary.textContent = `DSH 执行过程 · ${card.transcript.querySelectorAll('details.tool-step').length} 条`;
    followConversation();
  }
  function collapseTranscript(card) {
    for (const step of card.transcript.querySelectorAll('details.tool-step')) step.open = false;
    card.trace.open = false;
  }
  function followConversation() {
    const messages = $('messages');
    if (messages && messages.scrollHeight - messages.scrollTop - messages.clientHeight < 180) {
      messages.scrollTop = messages.scrollHeight;
    }
  }
  function getCard(event) {
    const key = String(event.call_id || event.request_id || 'current');
    let card = currentTurn.cards.get(key);
    if (card) return card;
    const element = document.createElement('article'); element.className = 'card tool-event'; element.dataset.callId = key;
    const heading = document.createElement('h3'); heading.textContent = event.tool || '工作工具';
    const statusElement = document.createElement('p'); statusElement.className = 'tool-event-status';
    const trace = document.createElement('details'); trace.className = 'tool-trace'; trace.hidden = true;
    const traceSummary = document.createElement('summary'); traceSummary.textContent = 'DSH 执行过程';
    const transcript = document.createElement('div'); transcript.className = 'tool-transcript';
    transcript.setAttribute('role', 'log'); transcript.setAttribute('aria-label', 'DSH 执行过程');
    trace.append(traceSummary, transcript);
    const result = document.createElement('details'); result.hidden = true;
    const summary = document.createElement('summary'); summary.textContent = 'DSH 最终输出';
    const resultText = document.createElement('pre'); result.append(summary, resultText);
    element.append(heading, statusElement, trace, result);
    $('tool-events').append(element);
    card = {element, heading, statusElement, trace, traceSummary, transcript, result,
      resultSummary: summary, resultText, tool: event.tool || '工作工具', status: '', buttons: []};
    currentTurn.cards.set(key, card);
    return card;
  }
  function resultText(value) {
    if (typeof value === 'string') return value.slice(0, 14000);
    if (!value || typeof value !== 'object') return '';
    const parts = [];
    if (typeof value.text === 'string' && value.text) parts.push(value.text.slice(0, 12000));
    if (value.error) {
      const code = String(value.error).slice(0, 200);
      const normalized = code.toLowerCase(), key = ERROR_ALIASES[normalized] || normalized;
      const safeCode = /^[a-z0-9_]{1,80}$/i.test(code) ? code : '';
      parts.push('错误：' + (ERROR_MESSAGES[key] || '工具调用失败，请检查连接状态。') + (safeCode ? '（' + safeCode + '）' : ''));
    }
    if (value.reused_result) parts.push('已复用本轮相同调用的结果。');
    return parts.join('\n');
  }
  function renderTool(event) {
    const card = getCard(event);
    card.tool = event.tool || card.tool; card.heading.textContent = card.tool;
    card.status = event.status || 'running';
    card.element.dataset.status = Object.hasOwn(STATUS, card.status) ? card.status : 'running';
    card.statusElement.textContent = event.label || STATUS[card.status] || '工具已返回。';
    if (event.kind && typeof event.detail === 'string' && event.detail.trim()) {
      appendLine(card, {kind: event.kind, text: event.detail, tool: event.tool_name});
    }
    if (event.result?.completion_scope === 'tool_call') {
      card.resultSummary.textContent = 'DSH 最终输出';
      if (card.status === 'completed') card.statusElement.textContent = 'DSH 输出已返回';
    }
    if (event.result) {
      if (Array.isArray(event.result.transcript) && event.result.transcript.length) {
        card.transcript.replaceChildren();
        for (const entry of event.result.transcript) appendStep(card.transcript, entry, false);
        card.trace.hidden = !card.transcript.querySelector('details.tool-step');
        card.traceSummary.textContent = `DSH 执行过程 · ${card.transcript.querySelectorAll('details.tool-step').length} 条`;
      }
      const text = resultText(event.result);
      card.result.hidden = !text;
      card.resultText.replaceChildren();
      if (text) renderLinkedText(card.resultText, text);
    }
    if (TERMINAL.has(card.status)) {
      // After completion every step is collapsed; the user expands the part
      // they care about. While streaming, steps stay open for readability.
      collapseTranscript(card);
      disableApproval(card, card.pending ? '这次调用已结束，批准不再有效。' : '');
    }
  }
  function renderHistory(host, executions) {
    if (!Array.isArray(executions) || !executions.length) return;
    for (const execution of executions) {
      if (!execution || typeof execution !== 'object') continue;
      const card = document.createElement('article');
      card.className = 'card tool-event';
      card.dataset.status = Object.hasOwn(STATUS, execution.status) ? execution.status : 'completed';
      const heading = document.createElement('h3'); heading.textContent = execution.tool || '工作工具';
      const status = document.createElement('p'); status.className = 'tool-event-status';
      status.textContent = STATUS[execution.status] || '执行完成';
      const trace = document.createElement('details'); trace.className = 'tool-trace';
      const traceSummary = document.createElement('summary');
      const transcript = document.createElement('div'); transcript.className = 'tool-transcript';
      transcript.setAttribute('role', 'log'); transcript.setAttribute('aria-label', 'DSH 执行过程');
      let count = 0;
      for (const entry of Array.isArray(execution.transcript) ? execution.transcript : []) {
        if (appendStep(transcript, entry, false)) count += 1;
      }
      traceSummary.textContent = `DSH 执行过程 · ${count} 条`;
      if (count) {
        trace.append(traceSummary, transcript);
        card.append(heading, status, trace);
      } else {
        card.append(heading, status);
      }
      host.append(card);
    }
  }
  function renderApproval(event) {
    const card = getCard(event);
    if (card.approvalRequest === event.request_id || !event.request_id) return;
    if (card.pending) disableApproval(card, '这项批准请求已由新的调用替代。');
    const turn = currentTurn, epoch = identityEpoch;
    const section = document.createElement('section'); section.className = 'tool-approval';
    const title = document.createElement('p'); title.textContent = '此操作需要批准';
    const target = document.createElement('p'); target.className = 'muted';
    target.textContent = `${event.server || '外部工具'} · ${event.tool || card.tool}`;
    const argumentsText = document.createElement('pre'); argumentsText.textContent = JSON.stringify(event.arguments || {}, null, 2);
    const buttons = document.createElement('div'); buttons.className = 'row wrap';
    const allowed = document.createElement('button'); allowed.type = 'button'; allowed.className = 'primary'; allowed.textContent = '允许这次调用'; allowed.dataset.toolApproval = 'allow';
    const denied = document.createElement('button'); denied.type = 'button'; denied.textContent = '拒绝'; denied.dataset.toolApproval = 'deny';
    const status = document.createElement('p'); status.className = 'muted'; status.setAttribute('role', 'status');
    buttons.append(allowed, denied); section.append(title, target, argumentsText, buttons, status); card.element.append(section);
    card.approval = section; card.approvalRequest = event.request_id;
    card.approvalStatus = status; card.buttons = [allowed, denied]; card.pending = true;
    card.status = 'approval_required'; card.element.dataset.status = card.status; card.statusElement.textContent = '等待你批准下面的具体调用。';
    async function decide(approved) {
      if (!card.pending || turn !== currentTurn || turn.finished || epoch !== identityEpoch) return;
      disableApproval(card, '正在提交决定…');
      try {
        await api(`/api/sessions/${encodeURIComponent(turn.sessionId)}/tool-approvals/${encodeURIComponent(event.request_id)}`,
          {method: 'POST', body: JSON.stringify({approved})});
        if (turn === currentTurn && !turn.finished && epoch === identityEpoch) status.textContent = approved ? '已批准，等待工具执行。' : '已拒绝这次调用。';
      } catch (error) {
        if (turn !== currentTurn || turn.finished || epoch !== identityEpoch) return;
        status.textContent = [404, 409].includes(error.status) ? '批准请求已结束或失效。' :
          error.status === 403 || error.status === 401 ? '当前凭据无权批准此调用。' : '未能确认批准状态，请停止本轮后重试。';
      }
    }
    allowed.onclick = () => void decide(true); denied.onclick = () => void decide(false);
  }
  function handleEvent(event) {
    if (!currentTurn || currentTurn.finished || (event.session_id && event.session_id !== currentTurn.sessionId)) return;
    if (event.type === 'tool') renderTool(event);
    if (event.type === 'tool_approval') renderApproval(event);
  }
  function resetIdentity() {
    identityEpoch += 1; requestController?.abort(); requestController = null;
    requestPromise = null; lastSettings = null; effectiveWorkspace = ''; pendingMode = pendingExecutor = null; preferenceScope = null; identityBinding = null;
    executorPreference = false;
    requestBusy = writable = active = false;
    $('work-tools-workspace').value = ''; setExecutor('codex', false); setDshRoute('auto');
    $('work-tools-status').textContent = '打开设置后读取…'; $('tool-mode').value = 'off';
    resetEvents(); controls(); onModeChange();
    identityReady = Promise.resolve(); return identityReady;
  }
  function init(options) {
    api = options.api; getSession = options.getSession || null; onModeChange = options.onModeChange || (() => {});
    const labelElement = document.createElement('label'); labelElement.textContent = '对话工具模式';
    const settingMode = $('tool-mode').cloneNode(true); settingMode.id = 'work-tools-chat-mode';
    settingMode.removeAttribute('aria-describedby'); labelElement.append(settingMode);
    $('work-tools-form').insertBefore(labelElement, $('work-tools-fields'));
    const help = document.createElement('p'); help.className = 'muted';
    help.textContent = '模式、执行器与 DSH 路由分别按当前身份保存，并与聊天页同步；当前消息开始后冻结选择，执行器不会由模型自动切换。';
    labelElement.after(help);
    $('tool-mode').onchange = () => setMode(mode());
    settingMode.onchange = () => setMode(settingMode.value);
    $('tool-executor').onchange = () => setExecutor(executor());
    $('work-tools-executor').onchange = () => setExecutor($('work-tools-executor').value);
    $('work-tools-dsh-route').onchange = () => setDshRoute(dshRoute());
    $('work-tools-form').onsubmit = event => void save(event);
    $('work-tools-refresh').onclick = () => void refresh();
    window.addEventListener('storage', event => {
      if (preferenceScope && event.key === MODE_KEY + preferenceScope) {
        const next = MODES.has(event.newValue) ? event.newValue : 'off';
        if (chatBusy) pendingMode = next; else setMode(next, false);
      }
      if (preferenceScope && event.key === EXECUTOR_KEY + preferenceScope) {
        const next = EXECUTORS.has(event.newValue) ? event.newValue : '';
        if (chatBusy) pendingExecutor = next;
        else { executorPreference = Boolean(next); setExecutor(next || lastSettings?.settings?.executor, false); }
      }
      if (event.key === SETTINGS_KEY) void refresh();
    });
    window.addEventListener('focus', () => { if (!chatBusy) void refresh(); });
    controls();
  }
  window.AmadeusFileLinks = {find: findTextLinks, looksLikeFile, cellFileTarget, linkify};
  window.AmadeusWorkTools = {init, mode, executor, setIdentity, setBusy, beginTurn, finishTurn, handleEvent, refresh, prepareTurn, resetEvents, resetIdentity, renderHistory};
})();
