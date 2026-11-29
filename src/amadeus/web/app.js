'use strict';
const $ = id => document.getElementById(id);
const webSearchPreferenceKey = 'amadeus.webSearchEnabled';
const touchPreferenceKey = 'amadeus.touchEnabled';
const mobileEntry = new URLSearchParams(location.search).get('mobile') === '1';
const touchActions = Object.freeze({head: '（我伸出手，摸了摸你的额头。）', cheek: '（我伸出手，轻轻戳了戳你的脸颊。）', shoulder: '（我轻轻拍了拍你的肩膀。）', hand: '（我轻轻拉了拉你的衣袖。）', chest: '（我伸出手，轻碰了一下你的胸前。）'});
let touchCooldownUntil = 0;
function preferredWebSearch() { try { return localStorage.getItem(webSearchPreferenceKey) !== 'false'; } catch (_) { return true; } }
const state = {session: null, mode: 'research', modePending: false, chatPreparing: false, task: null, token: '', mobile: false, controller: null, chatStatus: '', chatWarnings: [], webSearchCalls: new Set(), webSearchAvailable: true, webSearchPreference: preferredWebSearch(), showArchived: false, dragSession: null, dragProject: null, dragCategory: null, dragPinned: false};
let mobileHistory = [];
let mobileView = {tab: 'chat', item: null}, restoringMobileView = false;
const settingsTabs = [...$('settings-tabs').querySelectorAll('[role="tab"]')];
let settingsPanel = settingsTabs[0].getAttribute('aria-controls');
const popovers = [
  ['chat-more-panel', 'chat-more'], ['composer-tray', 'composer-more'],
  ['call-menu', 'call-menu-toggle'],
];
const llmSettingsState = {loaded: false, allowed: false, busy: false};
const searchSettingsState = {loaded: false, allowed: false, busy: false, timeout: 20};
const speechSettingsState = {loaded: false, allowed: false, busy: false, status: null};
let characterMemoryWritable = false;
const researchState = {status: null, run: null, actionPending: false, pollTimer: null, observer: null, acceptanceDirty: false};
const acceptanceLevels = ['loose', 'moderate', 'strict'];
const acceptanceOptions = [
  {label: '宽松', description: '先建立大致认识，允许资料较少或部分覆盖，回答会说明局限。'},
  {label: '中等', description: '比较主要方法，要求多条相关来源；可以保留部分覆盖缺口。'},
  {label: '严苛', description: '要求充分文献与必要方面覆盖，资料不足时暂不完成综述。'},
];
function selectedAcceptanceLevel() { return acceptanceLevels[Number($('research-acceptance').value)] || 'loose'; }
function renderAcceptanceLevel() {
  const option = acceptanceOptions[Number($('research-acceptance').value)] || acceptanceOptions[0];
  $('research-acceptance-label').textContent = option.label;
  $('research-acceptance-help').textContent = option.description;
  $('research-acceptance').setAttribute('aria-valuetext', option.label);
}
const json = value => JSON.stringify(value, null, 2);
const list = (value, ...keys) => Array.isArray(value) ? value : keys.map(key => value?.[key]).find(Array.isArray) || [];
function notice(text = '') { $('notice').textContent = text; $('notice').hidden = !text; }
function safe(fn) { return async event => { event?.preventDefault(); try { await fn(event); } catch (error) { notice(error.name === 'AbortError' ? '已停止本次生成。' : error.message); } }; }
async function api(path, options = {}) {
  const headers = {'Content-Type': 'application/json', ...(state.token ? {Authorization: `Bearer ${state.token}`} : {}),
    ...(mobileEntry || state.mobile ? {'X-Amadeus-Client': 'mobile'} : {})};
  const response = await fetch(path, {...options, headers: {...headers, ...options.headers}});
  if (!response.ok) {
    let message = `请求失败 (${response.status})`;
    try { const body = await response.json(); message += `：${body.error || body.detail || ''}`; } catch (_) {}
    const error = new Error(message); error.status = response.status; throw error;
  }
  return response;
}
async function get(path) { return (await api(path)).json(); }
async function post(path, body) { return (await api(path, {method: 'POST', body: JSON.stringify(body)})).json(); }
function showSettingsPanel(panel) {
  settingsPanel = panel;
  for (const button of settingsTabs) {
    const id = button.getAttribute('aria-controls');
    const selected = id === panel;
    button.setAttribute('aria-selected', String(selected));
    button.tabIndex = selected ? 0 : -1;
    $(id).hidden = !selected;
  }
  window.scrollTo(0, 0);
}
async function refreshSettingsPanel(panel) {
  switch (panel) {
    case 'settings-models':
      await Promise.all([refreshLLMSettings(), refreshSearchSettings()]);
      break;
    case 'settings-character':
      await Promise.all([refreshSpeechSettings(), refreshPromptSettings()]);
      break;
    case 'settings-memory':
      await Promise.all([refreshSessionNotes(), refreshMemories(), refreshCharacterMemory()]);
      break;
    case 'settings-services':
      await Promise.all([window.AmadeusWorkTools?.refresh(), window.AmadeusMessageFeed?.refresh(), refreshHealth()]);
      break;
  }
}
settingsTabs.forEach((button, index) => {
  button.onclick = () => {
    const panel = button.getAttribute('aria-controls');
    if (panel === settingsPanel) return;
    showSettingsPanel(panel);
    rememberMobileView('memory');
    window.AmadeusLive2DSettings?.updatePreview();
    window.AmadeusMobile?.updateConnections();
    void safe(() => refreshSettingsPanel(panel))();
  };
  button.onkeydown = event => {
    const count = settingsTabs.length;
    const destination = {ArrowLeft: (index + count - 1) % count, ArrowRight: (index + 1) % count, Home: 0, End: count - 1};
    if (!Object.hasOwn(destination, event.key)) return;
    event.preventDefault();
    const next = settingsTabs[destination[event.key]];
    next.focus();
    next.click();
  };
});
function tab(name) {
  if (name !== 'chat' && window.AmadeusMobile?.active) window.AmadeusMobile.hangup();
  document.querySelectorAll('.tab').forEach(el => el.classList.toggle('active', el.id === `tab-${name}`));
  document.querySelectorAll('nav button').forEach(el => el.classList.toggle('selected', el.dataset.tab === name));
  document.body.classList.toggle('chat-active', name === 'chat');
  closeRail();
  closePopovers();
  renderChatPresentation();
  if (name === 'chat') syncMobileSheet();
  window.AmadeusLive2DSettings?.updatePreview();
  rememberMobileView(name);
  window.AmadeusMobile?.updateConnections();
  if (name === 'research') safe(refreshTasks)();
  if (name === 'memory') void safe(() => refreshSettingsPanel(settingsPanel))();
}
function closeRail() {
  setRail(false);
}
function setRail(open) {
  $('rail').classList.toggle('open', open);
  $('rail-backdrop').hidden = !open;
  $('rail-toggle').setAttribute('aria-expanded', String(open));
  if (open) requestAnimationFrame(fitSessionTitles);
}
function rememberMobileView(tab) {
  if (!state.mobile) return;
  const item = tab === 'chat' ? state.session : tab === 'memory' ? settingsPanel
    : tab === 'research' && !$('task-detail').hidden ? state.task : null;
  if (mobileView.tab === tab && mobileView.item === item) return;
  if (!restoringMobileView) {
    mobileHistory.push(mobileView);
    if (mobileHistory.length > 40) mobileHistory.shift();
  }
  mobileView = {tab, item};
}
async function restoreMobileView() {
  const previous = mobileHistory.at(-1);
  if (!previous || restoringMobileView) return;
  const changingSession = previous.tab === 'chat' && previous.item !== state.session;
  if (changingSession && (chatBusy() || window.AmadeusMobile?.mediaBusy)) {
    notice('请等当前操作完成后再切换对话。');
    return;
  }
  restoringMobileView = true;
  try {
    if (changingSession && previous.item) {
      await loadSession(previous.item);
    } else {
      if (changingSession) {
        window.AmadeusMedia?.reset();
        window.AmadeusWorkTools?.resetEvents();
        window.AmadeusAvatar?.setExpression?.('neutral');
        state.session = null;
        $('message-list').replaceChildren();
        $('sources').replaceChildren();
        resetChatPresentation(state.mode);
        await refreshSessions();
      }
      if (previous.tab === 'research' && previous.item !== state.task) {
        if (previous.item) await loadTask(previous.item);
        else {
          stopResearchObserver();
          state.task = null;
          state.taskWorkflow = null;
          researchState.status = null;
          $('task-detail').hidden = true;
          syncResearchControls();
        }
      }
      if (previous.tab === 'memory') showSettingsPanel(previous.item);
      tab(previous.tab);
    }
    mobileHistory.pop();
  } catch (error) {
    if ([403, 404].includes(error.status)) mobileHistory.pop();
    notice(error.message);
  } finally { restoringMobileView = false; }
}
window.AmadeusNavigation = {
  openMenu() {
    if (state.mobile && !$('rail').classList.contains('open') && !document.querySelector('dialog[open]')
        && $('rail-toggle').offsetWidth) setRail(true);
  },
  back() {
    if (!state.mobile) return;
    const dialog = document.querySelector('dialog[open]');
    if (dialog) dialog.close();
    else if (document.querySelector('#sessions .session-actions:not([hidden])')) closeSessionMenus();
    else if ($('rail').classList.contains('open')) closeRail();
    else if (hasOpenPopover()) closePopovers();
    else void restoreMobileView();
  },
};
function closePopovers() {
  for (const [panel, button] of popovers) {
    $(panel).hidden = true;
    $(button).setAttribute('aria-expanded', 'false');
  }
}
function hasOpenPopover() { return popovers.some(([panel]) => !$(panel).hidden); }
function togglePopover(panel, button) {
  const willOpen = $(panel).hidden;
  closePopovers();
  $(panel).hidden = !willOpen;
  $(button).setAttribute('aria-expanded', String(willOpen));
}
function renderWelcome() {
  const messages = $('message-list');
  if (messages.children.length && !messages.querySelector('.welcome')) return;
  const welcome = document.createElement('div'); welcome.className = 'welcome';
  const heading = document.createElement('h2');
  const description = document.createElement('p');
  if (state.mode === 'immersive') {
    heading.textContent = '……你来了。';
    description.textContent = '有什么想说的就说吧，我在听。先说好，不许再叫我助手。';
    welcome.append(heading, description);
  } else {
    heading.textContent = '你好，我是 Amadeus。';
    description.textContent = '一起梳理问题、核查证据、设计实验。不同意的地方，我会直说。';
    welcome.append(heading, description);
  }
  messages.replaceChildren(welcome);
}
function renderChatPresentation() {
  const immersive = state.mode === 'immersive';
  const showDetails = !immersive || $('chat-details').checked;
  $('chat-details-control').hidden = !immersive;
  $('sources').hidden = !showDetails;
  $('chat-status').hidden = !showDetails;
  $('chat-status').textContent = state.chatStatus || 'Enter 发送 · Shift + Enter 换行';
  $('chat-warnings').textContent = state.chatWarnings.join('\n');
  $('chat-warnings').hidden = !showDetails || !state.chatWarnings.length;
  $('message').placeholder = immersive ? '想说什么？' : '说点什么，或交代一件要一起完成的事…';
  renderWelcome();
}
function syncChatControls() {
  const mobileBusy = Boolean(window.AmadeusMobile?.mediaBusy);
  const busy = chatBusy() || mobileBusy;
  const toolsEnabled = (window.AmadeusWorkTools?.mode() || 'off') !== 'off';
  for (const id of ['mode', 'send', 'new-session', 'delete-session', 'web-search']) $(id).disabled = busy;
  $('web-search').disabled = busy || !state.webSearchAvailable || toolsEnabled;
  $('web-search').checked = state.webSearchAvailable && state.webSearchPreference && !toolsEnabled;
  document.querySelectorAll('#sessions .session-open').forEach(button => { button.disabled = busy; });
  $('stop').hidden = !state.controller || Boolean(window.AmadeusMobile?.active);
  window.AmadeusMedia?.setChatBusy(Boolean(state.controller) || state.chatPreparing || state.modePending, Boolean(window.AmadeusMobile?.active));
  window.AmadeusWorkTools?.setBusy(busy);
  window.AmadeusMobile?.controls();
  syncTouchControls(busy);
}
function chatBusy() {
  return Boolean(state.controller || state.chatPreparing || state.modePending || window.AmadeusMedia?.busy);
}
function syncTouchControls(busy = Boolean(state.controller) || state.chatPreparing || state.modePending || Boolean(window.AmadeusMedia?.busy)) {
  const enabled = $('avatar-touch-enabled').checked;
  const ready = $('avatar-canvas').dataset.avatarReady === 'true';
  const editorPending = $('avatar-canvas').dataset.avatarAnimationStatus === 'pending-cubism-editor';
  window.AmadeusAvatar?.setInteractionEnabled?.(enabled && !busy);
  for (const button of document.querySelectorAll('[data-touch-region]')) button.disabled = !enabled || busy || !ready;
  for (const button of document.querySelectorAll('[data-avatar-expression-preview]')) {
    button.disabled = busy || !ready || editorPending;
    button.setAttribute('aria-pressed', String(button.dataset.avatarExpressionPreview === $('avatar-canvas').dataset.avatarExpression));
  }
  $('avatar-touch-hint').textContent = !enabled ? '触摸互动已关闭。' : busy ? '等这次回应结束后，再碰她吧。' : '轻触头部、脸颊、肩膀或衣袖。';
}
async function touchAvatar(region) {
  if (!Object.hasOwn(touchActions, region) || !$('avatar-touch-enabled').checked || $('avatar-canvas').dataset.avatarReady !== 'true' || state.controller || state.chatPreparing || state.modePending || window.AmadeusMedia?.busy || performance.now() < touchCooldownUntil) return;
  touchCooldownUntil = performance.now() + 1200;
  await sendChat({interaction: region});
}
function updateWebSearchStatus(event) {
  if (!event) state.webSearchCalls.clear();
  else if (event.status === 'searching') state.webSearchCalls.add(event.call_id || 'active');
  else if (event.status === 'completed') {
    if (event.call_id) state.webSearchCalls.delete(event.call_id);
    else state.webSearchCalls.clear();
  }
  $('web-search-status').hidden = !state.webSearchCalls.size;
  $('web-search-status').textContent = state.webSearchCalls.size ? '正在联网查找资料…' : '';
}
function resetChatPresentation(mode) {
  state.mode = mode === 'immersive' ? 'immersive' : 'research';
  state.chatStatus = ''; state.chatWarnings = [];
  updateWebSearchStatus();
  $('mode').value = state.mode;
  renderChatPresentation();
}
async function changeMode() {
  const requested = $('mode').value;
  if (state.controller || state.modePending) { $('mode').value = state.mode; return; }
  if (requested === state.mode) return;
  if (!state.session) { resetChatPresentation(requested); return; }
  state.modePending = true; syncChatControls(); notice();
  try {
    const response = await api(`/api/sessions/${encodeURIComponent(state.session)}`, {method: 'PATCH', body: JSON.stringify({mode: requested})});
    const updated = await response.json();
    resetChatPresentation(updated.mode || updated.options?.mode || requested);
    await refreshSessions();
  } catch (error) {
    $('mode').value = state.mode;
    throw error;
  } finally { state.modePending = false; syncChatControls(); }
}
function message(role, text, attachments = [], extras = {}) {
  const list = $('message-list');
  if (list.querySelector('.welcome')) list.replaceChildren();
  const element = document.createElement('div'); element.className = `message ${role === 'user' ? 'user' : 'assistant'}`;
  const name = document.createElement('span'); name.className = 'role'; name.textContent = role === 'user' ? 'YOU' : 'AMADEUS';
  const body = document.createElement('div'); body.className = 'message-body';
  if (window.AmadeusMarkdown) window.AmadeusMarkdown.renderInto(body, text || '');
  else body.textContent = text || '';
  if (role !== 'user') window.AmadeusFileLinks?.linkify?.(body);
  element.append(name, body);
  if (attachments.length) { const files = document.createElement('small'); files.className = 'attachment-caption'; files.textContent = attachments.map(item => `▧ ${item.filename || '附件'}`).join('\n'); element.append(files); }
  if (Array.isArray(extras.toolExecutions) && extras.toolExecutions.length && window.AmadeusWorkTools?.renderHistory) {
    const history = document.createElement('div'); history.className = 'tool-history';
    element.append(history); window.AmadeusWorkTools.renderHistory(history, extras.toolExecutions);
  }
  list.append(element); $('messages').scrollTop = $('messages').scrollHeight;
  return body;
}
function evidenceCard(item) {
  const card = document.createElement('div'); card.className = 'card';
  const heading = document.createElement('h3'); heading.textContent = `[${item.citation_id || item.chunk_id || '来源'}] ${item.title || item.source_id || ''}`;
  const text = document.createElement('p'); text.textContent = item.text || '';
  const meta = document.createElement('small'); meta.textContent = item.metadata?.origin === 'user_upload' ? '用户上传附件 · 尚未独立核验' : item.source_type === 'web' ? '网络 · 联网搜索来源' : `${item.source_type || ''} · score ${Number(item.score || 0).toFixed(3)} · ${item.parent_id || ''}`;
  card.append(heading, text, meta);
  const url = item.metadata?.url;
  if (url) { try { const parsed = new URL(url); if (['http:', 'https:'].includes(parsed.protocol)) { const a = document.createElement('a'); a.href = parsed.href; a.textContent = ' 查看原始来源'; a.target = '_blank'; a.rel = 'noopener noreferrer'; card.append(a); } } catch (_) {} }
  return card;
}
function updateChatSources(items) {
  for (const item of items) {
    const key = String(item.citation_id || item.chunk_id || item.source_id || item.metadata?.url || '');
    const card = evidenceCard(item); card.dataset.sourceId = key;
    const previous = key && [...$('sources').children].find(child => child.dataset.sourceId === key);
    if (previous) previous.replaceWith(card);
    else $('sources').append(card);
  }
}
const SESSION_CATEGORY_LABELS = {research: '科研', immersive: '角色'};
function sessionCategory(item) {
  if (item.category === 'research' || item.category === '科研') return 'research';
  if (item.category === 'immersive' || item.category === '角色') return 'immersive';
  return item.mode === 'immersive' ? 'immersive' : 'research';
}
function sessionProject(item) {
  return String(item.project || '未归类').trim() || '未归类';
}
function sessionTitle(item) {
  const id = item.session_id || item.id;
  return item.title || item.summary || `${SESSION_CATEGORY_LABELS[sessionCategory(item)]} · ${String(item.created_at || id).slice(0, 19)}`;
}
function closeSessionMenus(except = null) {
  document.querySelectorAll('#sessions .session-actions').forEach(menu => {
    if (menu !== except) menu.hidden = true;
  });
}
function openSessionMenu(menu, anchor) {
  const show = menu.hidden;
  closeSessionMenus(menu);
  if (!show) { menu.hidden = true; return; }
  menu.style.position = 'fixed';
  menu.style.right = 'auto';
  menu.style.bottom = 'auto';
  menu.style.visibility = 'hidden';
  menu.hidden = false;
  const rect = anchor.getBoundingClientRect();
  const box = menu.getBoundingClientRect();
  const left = Math.max(8, Math.min(rect.right - box.width, window.innerWidth - box.width - 8));
  const below = rect.bottom + 4;
  const above = rect.top - box.height - 4;
  menu.style.left = `${Math.round(left)}px`;
  menu.style.top = `${Math.round(below + box.height <= window.innerHeight - 8
    ? below : Math.max(8, above))}px`;
  menu.style.visibility = '';
}
async function patchSessionMetadata(id, changes) {
  return (await api(`/api/sessions/${encodeURIComponent(id)}/metadata`, {
    method: 'PATCH', body: JSON.stringify(changes),
  })).json();
}
function fitSessionTitle(text) {
  const box = text.parentElement;
  if (!box) return;
  text.title = text.textContent;
  text.classList.remove('is-scrolling');
  const overflow = text.scrollWidth - box.clientWidth;
  if (overflow <= 2) return;
  text.style.setProperty('--session-scroll-distance', `-${overflow}px`);
  text.style.setProperty('--session-scroll-duration', `${Math.max(4, Math.min(12, overflow / 18))}s`);
  text.classList.add('is-scrolling');
}
function fitSessionTitles() {
  document.querySelectorAll('#sessions .session-title-text').forEach(fitSessionTitle);
}
function sessionAction(label, handler) {
  const button = document.createElement('button');
  button.type = 'button'; button.className = 'session-action'; button.textContent = label;
  button.onclick = safe(async event => { event.stopPropagation(); await handler(); });
  return button;
}
function beginSessionRename(row, item) {
  if (row.dataset.renaming === '1') return;
  row.dataset.renaming = '1';
  const open = row.querySelector('.session-open');
  const input = document.createElement('input');
  input.className = 'session-rename-input'; input.value = item.title || ''; input.maxLength = 80;
  open.hidden = true; row.append(input); input.focus(); input.select();
  let done = false;
  const restore = () => {
    if (done) return;
    done = true; input.remove(); open.hidden = false; delete row.dataset.renaming;
  };
  const finish = async commit => {
    if (done) return;
    const value = input.value.trim();
    if (!commit || !value || value === item.title) { restore(); return; }
    done = true;
    try {
      await patchSessionMetadata(item.session_id || item.id, {title: value});
      await refreshSessions();
    } catch (error) {
      done = false; restore(); notice(error.message);
    }
  };
  input.onkeydown = event => {
    if (event.key === 'Enter') { event.preventDefault(); void finish(true); }
    else if (event.key === 'Escape') { event.preventDefault(); void finish(false); }
  };
  input.onblur = () => { if (!done) void finish(false); };
}
function renderSessionRow(item) {
  const id = item.session_id || item.id;
  const row = document.createElement('div');
  row.className = 'session-row'; row.dataset.sessionId = id; row.draggable = true;
  if (item.archived) row.classList.add('archived');
  const open = document.createElement('button');
  open.type = 'button'; open.className = 'session-open';
  open.classList.toggle('active', id === state.session);
  if (item.pinned) {
    const pin = document.createElement('span');
    pin.className = 'session-pin-mark'; pin.textContent = '★'; pin.title = '已置顶';
    open.append(pin);
  }
  const titleBox = document.createElement('span'); titleBox.className = 'session-title';
  const titleText = document.createElement('span'); titleText.className = 'session-title-text';
  titleText.textContent = sessionTitle(item); titleBox.append(titleText); open.append(titleBox);
  let clickTimer = null;
  open.onclick = event => {
    event.stopPropagation();
    if (event.detail > 1) { clearTimeout(clickTimer); return; }
    clickTimer = setTimeout(() => { clickTimer = null; void loadSession(id).catch(error => notice(error.message)); }, 260);
  };
  titleText.ondblclick = event => {
    event.preventDefault(); event.stopPropagation(); clearTimeout(clickTimer);
    beginSessionRename(row, item);
  };
  const more = document.createElement('button');
  more.type = 'button'; more.className = 'session-more'; more.textContent = '⋯';
  more.setAttribute('aria-label', '会话操作');
  const menu = document.createElement('div');
  menu.className = 'session-actions'; menu.hidden = true;
  menu.onclick = event => event.stopPropagation();
  menu.append(
    sessionAction('重命名', async () => { closeSessionMenus(); beginSessionRename(row, item); }),
    sessionAction(item.pinned ? '取消置顶' : '置顶', async () => {
      await patchSessionMetadata(id, {pinned: !item.pinned});
      notice(item.pinned ? '已取消置顶。' : '已置顶。');
      await refreshSessions();
    }),
    sessionAction(item.archived ? '取消归档' : '归档', async () => {
      await patchSessionMetadata(id, {archived: !item.archived});
      notice(item.archived ? '已取消归档。' : '已归档；可在列表底部显示已归档。');
      await refreshSessions();
    }),
  );
  const noteButton = document.createElement('button');
  noteButton.type = 'button'; noteButton.className = 'session-action'; noteButton.textContent = '记注此对话';
  noteButton.onclick = safe(async event => {
    event.stopPropagation();
    noteButton.disabled = true; noteButton.textContent = '保存中…';
    try {
      await post(`/api/sessions/${encodeURIComponent(id)}/notes`, {note: ''});
      noteButton.textContent = '已记注'; notice('已保存到本地记忆库。');
      setTimeout(() => { noteButton.textContent = '记注此对话'; noteButton.disabled = false; }, 1200);
    } catch (error) {
      noteButton.textContent = '记注此对话'; noteButton.disabled = false; throw error;
    }
  });
  menu.append(noteButton);
  more.onclick = event => {
    event.stopPropagation();
    openSessionMenu(menu, more);
  };
  row.addEventListener('contextmenu', event => {
    event.preventDefault(); event.stopPropagation();
    openSessionMenu(menu, more);
  });
  row.addEventListener('dragstart', event => {
    if (row.dataset.renaming === '1') { event.preventDefault(); return; }
    state.dragSession = id; state.dragProject = sessionProject(item);
    state.dragCategory = sessionCategory(item); state.dragPinned = Boolean(item.pinned);
    event.dataTransfer.effectAllowed = 'move'; event.dataTransfer.setData('text/plain', id);
    row.classList.add('dragging');
  });
  row.addEventListener('dragend', () => {
    state.dragSession = null; state.dragProject = null; state.dragCategory = null;
    state.dragPinned = false; row.classList.remove('dragging');
    document.querySelectorAll('#sessions .drop-target').forEach(el => el.classList.remove('drop-target'));
  });
  row.append(open, more, menu);
  return row;
}
function renderProjectGroup(category, project, items) {
  const block = document.createElement('div');
  block.className = 'session-project'; block.dataset.project = project; block.dataset.category = category;
  if (project === '未归类') block.classList.add('unclassified');
  const heading = document.createElement('div'); heading.className = 'session-project-title'; heading.textContent = project;
  const list = document.createElement('div'); list.className = 'session-project-items';
  items.sort((a, b) => Number(b.pinned) - Number(a.pinned) || Number(a.archived) - Number(b.archived));
  items.forEach(item => list.append(renderSessionRow(item)));
  block.append(heading, list);
  block.addEventListener('dragover', event => {
    if (!state.dragSession) return;
    event.preventDefault(); event.dataTransfer.dropEffect = 'move'; block.classList.add('drop-target');
  });
  block.addEventListener('dragleave', event => {
    if (!block.contains(event.relatedTarget)) block.classList.remove('drop-target');
  });
  block.addEventListener('drop', event => {
    event.preventDefault(); block.classList.remove('drop-target');
    const id = state.dragSession; const previous = state.dragProject;
    const previousCategory = state.dragCategory; const wasPinned = state.dragPinned;
    state.dragSession = null; state.dragProject = null; state.dragCategory = null; state.dragPinned = false;
    if (!id) return;
    if (previous === project && previousCategory === category) {
      notice(`已经在「${project}」分组。`); return;
    }
    void (async () => {
      try {
        await patchSessionMetadata(id, {category, project});
        notice(wasPinned
          ? `已更新归类为「${SESSION_CATEGORY_LABELS[category]} · ${project}」；会话仍在置顶区，取消置顶后会显示在该分组。`
          : `已移动到「${SESSION_CATEGORY_LABELS[category]} · ${project}」；后续标题归类不再自动覆盖。`);
        await refreshSessions();
      } catch (error) { notice(error.message); }
    })();
  });
  return block;
}
function renderArchivedToggle() {
  const button = document.createElement('button');
  button.type = 'button'; button.className = 'session-archive-toggle';
  button.textContent = state.showArchived ? '隐藏已归档' : '显示已归档';
  button.onclick = safe(async () => { state.showArchived = !state.showArchived; await refreshSessions(); });
  $('sessions').append(button);
}
function requestSessionTitle() {
  if (!state.session) return;
  void post(`/api/sessions/${encodeURIComponent(state.session)}/title`, {})
    .then(() => refreshSessions())
    .catch(() => {});
}
async function refreshSessionNotes() {
  const host = $('session-notes'), status = $('session-notes-status');
  if (!host) return;
  status.textContent = '正在读取本地会话记忆…';
  try {
    const result = await get('/api/session-notes');
    const notes = Array.isArray(result) ? result : list(result, 'notes', 'items');
    host.replaceChildren();
    for (const note of notes) {
      const card = document.createElement('div'); card.className = 'card session-note';
      const head = document.createElement('div'); head.className = 'session-note-head';
      const title = document.createElement('h3'); title.textContent = note.title || '未命名会话';
      const meta = document.createElement('small');
      const stamp = note.updated ? String(note.updated).slice(0, 16).replace('T', ' ') : '';
      meta.textContent = [note.category, note.project, note.message_count ? `${note.message_count} 条消息` : '', stamp].filter(Boolean).join(' · ');
      head.append(title, meta);
      const body = document.createElement('p'); body.textContent = note.note || '（无备注，已保存自动摘要）';
      const details = document.createElement('details');
      const summary = document.createElement('summary'); summary.textContent = '查看保存的消息片段';
      const excerpt = document.createElement('pre'); excerpt.textContent = note.excerpt || '（没有可显示的消息片段）';
      details.append(summary, excerpt);
      const remove = document.createElement('button');
      remove.type = 'button'; remove.className = 'quiet danger'; remove.textContent = '删除这条记忆';
      remove.onclick = safe(async () => {
        if (!confirm('从本地记忆库删除这条会话记忆？')) return;
        await api(`/api/session-notes/${encodeURIComponent(note.note_id)}`, {method: 'DELETE'});
        notice('已删除会话记忆。'); await refreshSessionNotes();
      });
      card.append(head, body, details, remove);
      host.append(card);
    }
    status.textContent = notes.length
      ? `${notes.length} 条本地会话记忆。`
      : '还没有会话记忆；在左侧会话菜单里点“记注此对话”。';
  } catch (error) {
    status.textContent = error.message;
  }
}
async function refreshSessions() {
  const query = state.showArchived ? '?include_archived=true' : '';
  const result = await get('/api/sessions' + query);
  const host = $('sessions'); host.replaceChildren();
  const items = list(result, 'sessions', 'items').filter(item => !item.archived || state.showArchived);
  const pinned = items.filter(item => item.pinned && !item.archived);
  if (pinned.length) {
    const section = document.createElement('section');
    section.className = 'session-group pinned'; section.dataset.category = 'pinned';
    const heading = document.createElement('div'); heading.className = 'session-group-title';
    heading.textContent = '置顶'; section.append(heading);
    const list = document.createElement('div'); list.className = 'session-project-items';
    pinned.forEach(item => list.append(renderSessionRow(item)));
    section.append(list); host.append(section);
  }
  const groups = new Map([['research', new Map()], ['immersive', new Map()]]);
  for (const item of items) {
    if (item.pinned && !item.archived) continue;
    const category = sessionCategory(item); const project = sessionProject(item);
    const projects = groups.get(category);
    if (!projects.has(project)) projects.set(project, []);
    projects.get(project).push(item);
  }
  for (const category of ['research', 'immersive']) {
    const projects = groups.get(category);
    if (!projects.size) continue;
    const section = document.createElement('section');
    section.className = 'session-group'; section.dataset.category = category;
    const heading = document.createElement('div'); heading.className = 'session-group-title';
    heading.textContent = SESSION_CATEGORY_LABELS[category]; section.append(heading);
    const names = [...projects.keys()].filter(name => name !== '未归类');
    if (projects.has('未归类')) names.push('未归类');
    names.forEach(name => section.append(renderProjectGroup(category, name, projects.get(name))));
    host.append(section);
  }
  renderArchivedToggle();
  syncChatControls();
  requestAnimationFrame(fitSessionTitles);
}
async function newSession() {
  if (state.controller || state.modePending || window.AmadeusMedia?.busy) return;
  window.AmadeusMedia?.reset();
  window.AmadeusWorkTools?.resetEvents();
  window.AmadeusAvatar?.setExpression?.('neutral');
  const result = await post('/api/sessions', {mode: $('mode').value, timeline: $('timeline').value || 'all', spoilers: $('spoilers').checked, task_id: $('session-task').value.trim() || null});
  state.session = result.session_id || result.id; $('message-list').replaceChildren(); $('sources').replaceChildren(); resetChatPresentation(result.mode || $('mode').value); await refreshSessions(); tab('chat'); return state.session;
}
async function loadSession(id) {
  if (state.controller || state.modePending || window.AmadeusMedia?.busy || window.AmadeusMobile?.mediaBusy) return;
  window.AmadeusMedia?.reset();
  window.AmadeusWorkTools?.resetEvents();
  window.AmadeusAvatar?.setExpression?.('neutral');
  const result = await get(`/api/sessions/${encodeURIComponent(id)}`); state.session = id;
  $('message-list').replaceChildren(); $('sources').replaceChildren();
  resetChatPresentation(result.mode || result.options?.mode || 'research');
  $('spoilers').checked = result.spoilers ?? result.options?.spoilers ?? true;
  $('timeline').value = result.timeline || result.options?.timeline || 'all';
  $('session-task').value = result.task_id || '';
  const history = Array.isArray(result.messages) ? result.messages : [];
  for (const item of history) message(item.role, item.content || item.text || '', item.attachments || [], {toolExecutions: item.tool_executions || []});
  const latestAssistant = [...history].reverse().find(item => item.role === 'assistant');
  if (Array.isArray(latestAssistant?.sources)) updateChatSources(latestAssistant.sources);
  window.AmadeusMedia?.setLatest(latestAssistant?.status === 'failed' ? '' : latestAssistant?.content || '', id);
  await refreshSessions(); tab('chat');
}
function handles() { return $('chat-handles').value.split(',').map(s => s.trim()).filter(Boolean); }
async function sendChat(options = {}) {
  const inCall = options.call === true;
  if (chatBusy() || (window.AmadeusMobile?.mediaBusy && !inCall) || options.signal?.aborted) return;
  closePopovers();
  const interaction = !inCall && Object.hasOwn(touchActions, options.interaction) ? options.interaction : null;
  let turnTools = Object.freeze({tool_mode: 'off', executor: window.AmadeusWorkTools?.executor() || 'codex'});
  const draft = $('message').value;
  const text = inCall ? options.text : interaction ? touchActions[interaction] : draft.trim();
  const attachments = inCall ? options.attachments : interaction ? [] : window.AmadeusMedia?.attachments || [];
  if (!text && !attachments.length) return; notice();
  const phoneScreen = Boolean(!interaction && !inCall && text && window.AmadeusMobile?.screenToolEnabled());
  const phoneTools = Boolean(!interaction && !inCall && text && window.AmadeusMobile?.phoneToolEnabled());
  const usePhone = phoneTools || phoneScreen;
  window.AmadeusMedia?.stopSpeech();
  window.AmadeusMedia?.primeAudio().catch(() => {});
  state.chatPreparing = true; syncChatControls();
  try {
    if (!interaction && !inCall && !usePhone) turnTools = await window.AmadeusWorkTools?.prepareTurn() || turnTools;
    if (!state.session) await newSession();
  }
  catch (error) { state.chatPreparing = false; syncChatControls(); throw error; }
  const {tool_mode: toolMode, executor} = turnTools;
  message('user', text || '请分析我上传的附件。', attachments);
  if (!interaction && !inCall) $('message').value = '';
  const output = message('assistant', ''); $('sources').replaceChildren();
  const controller = new AbortController(); state.controller = controller; state.chatPreparing = false; syncChatControls();
  window.AmadeusWorkTools?.beginTurn(state.session);
  window.AmadeusAvatar?.setExpression?.('neutral');
  window.AmadeusAvatar?.setState?.('thinking');
  if (interaction) void window.AmadeusAvatar?.playEvent?.(interaction);
  updateWebSearchStatus();
  state.chatStatus = '检索证据并准备回答…'; state.chatWarnings = []; renderChatPresentation();
  let buffer = ''; let completed = false; let requestError = null;
  let rawOutput = ''; let renderTimer = null;
  const renderOutput = () => {
    if (window.AmadeusMarkdown) window.AmadeusMarkdown.renderInto(output, rawOutput);
    else output.textContent = rawOutput;
    $('messages').scrollTop = $('messages').scrollHeight;
  };
  const scheduleOutput = () => {
    if (renderTimer !== null) return;
    renderTimer = setTimeout(() => { renderTimer = null; renderOutput(); }, 70);
  };
  const flushOutput = () => {
    if (renderTimer !== null) { clearTimeout(renderTimer); renderTimer = null; }
    renderOutput();
  };
  try {
    const signal = options.signal ? AbortSignal.any([controller.signal, options.signal]) : controller.signal;
    const response = await api(`/api/sessions/${encodeURIComponent(state.session)}/chat`, {method: 'POST', body: JSON.stringify({message: text, context_handles: inCall ? [] : handles(), web_search: inCall || interaction || usePhone || toolMode !== 'off' ? false : $('web-search').checked, tool_mode: toolMode, executor, attachments: attachments.map(item => item.attachment_id), ...(interaction ? {interaction} : {}), ...(usePhone ? {phone_tools: phoneTools, phone_screen: phoneScreen} : {})}), signal});
    if (!interaction && !inCall) window.AmadeusMedia?.clearSent();
    const reader = response.body.getReader(); const decoder = new TextDecoder();
    while (true) {
      const {done, value} = await reader.read(); buffer += decoder.decode(value || new Uint8Array(), {stream: !done});
      buffer = buffer.replace(/\r\n/g, '\n');
      let split;
      while ((split = buffer.indexOf('\n\n')) >= 0) {
        const block = buffer.slice(0, split); buffer = buffer.slice(split + 2);
        const payload = block.split('\n').filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n');
        if (!payload) continue; const event = JSON.parse(payload);
        if ((event.type === 'meta' || event.type === 'done') && ['research', 'immersive'].includes(event.mode)) { state.mode = event.mode; $('mode').value = event.mode; }
        if (event.type === 'delta') { rawOutput += event.text || ''; scheduleOutput(); }
        if (event.type === 'avatar') window.AmadeusAvatar?.setExpression?.(event.expression, {duration: 14000});
        if (event.type === 'sources') updateChatSources(event.sources || event.evidence || []);
        if (event.type === 'web_search') updateWebSearchStatus(event);
        if (event.type === 'tool' || event.type === 'tool_approval') window.AmadeusWorkTools?.handleEvent(event);
        if (event.type === 'phone_tool' && usePhone) {
          state.chatStatus = event.request.params.name === 'phone_screen_step'
            ? '正在操作已选 App…' : '请在手机上确认操作。';
          renderChatPresentation();
          void window.AmadeusMobile.handlePhoneTool(event.request, signal).catch(error => {
            if (!signal.aborted && error.status !== 404) notice(error.message);
          });
        }
        if (event.type === 'tool_phase') { state.chatStatus = event.label || '正在整理查询结果…'; renderChatPresentation(); }
        if (event.type === 'meta') { state.chatStatus = `正在回答 · trace ${event.trace_id || ''}`; renderChatPresentation(); }
        if (event.type === 'done') { completed = !event.status || event.status === 'completed'; updateWebSearchStatus(); state.chatStatus = `${completed ? '完成' : '未完成'} · trace ${event.trace_id || ''}${event.usage ? ' · tokens ' + (event.usage.total_tokens || json(event.usage)) : ''}${event.web_search?.calls ? ` · 联网搜索 ${event.web_search.calls} 次 / ${event.web_search.source_count || 0} 个来源` : ''}`; state.chatWarnings = event.warnings || []; renderChatPresentation(); }
        if (event.type === 'error') throw new Error(event.message || event.error || '本次生成未完成');
      }
      if (done) break;
    }
    flushOutput();
    window.AmadeusFileLinks?.linkify?.(output);
    if (!completed) throw new Error('本次回答未完成，请重试；已有对话已保留。');
  } catch (error) {
    requestError = error;
    flushOutput();
    if (!rawOutput.trim()) output.parentElement.remove();
    else output.parentElement.dataset.status = 'failed';
    // A draft typed during generation belongs to the user; never overwrite it.
    if (!interaction && !inCall && !$('message').value && draft) $('message').value = draft;
    window.AmadeusAvatar?.setExpression?.('neutral');
    state.chatStatus = error.name === 'AbortError' ? '已停止本次生成' : '本次回答未完成';
    renderChatPresentation();
    throw error;
  } finally {
    if (phoneScreen) window.AmadeusMobile?.stopScreenTools();
    if (renderTimer !== null) { clearTimeout(renderTimer); renderTimer = null; }
    window.AmadeusWorkTools?.finishTurn({completed, cancelled: requestError?.name === 'AbortError'});
    updateWebSearchStatus(); state.controller = null; syncChatControls();
    window.AmadeusAvatar?.setState?.('idle');
    try { await refreshSessions(); } catch (error) { if (!requestError) throw error; }
  }
  if (completed && rawOutput.trim()) {
    const spoken = (output.innerText || window.AmadeusMarkdown?.plainText(rawOutput) || rawOutput).trim();
    if (inCall) {
      if (!options.signal?.aborted) await window.AmadeusMedia?.speakCallReply(spoken, state.session);
    } else window.AmadeusMedia?.onReply(spoken, state.session);
  }
  if (completed) requestSessionTitle();
}
async function refreshTasks() {
  const result = await get('/api/research'); $('tasks').replaceChildren();
  for (const item of list(result, 'tasks', 'items')) { const card = document.createElement('div'); card.className = 'card'; const button = document.createElement('button'); button.textContent = `${item.objective || item.title || item.task_id} · ${researchStatusLabel(item.status)}`; button.onclick = safe(() => loadTask(item.task_id || item.id)); card.append(button); $('tasks').append(card); }
}
const incompleteResearchStates = new Set(['needs_sources', 'evidence_insufficient', 'insufficient_evidence']);
function researchStatusLabel(status) {
  return {draft: '草案', ready: '计划就绪', running: '运行中', paused: '已暂停', failed: '执行失败', completed: '已完成', cancelled: '已取消', needs_sources: '资料不足，未完成', evidence_insufficient: '资料不足，未完成', insufficient_evidence: '资料不足，未完成'}[status] || status || '';
}
function researchProblem(task) {
  if (incompleteResearchStates.has(task.status)) return task.error?.message || '相关文献不足，综述尚未完成。请调整检索计划或补充论文后重试。';
  if (task.status === 'failed') return task.error?.message || '科研任务失败，未生成结果；查看任务进度后可恢复重试。';
  return '';
}
function renderResearchResult(task) {
  const target = $('task-result'); target.replaceChildren();
  const result = task.result;
  if (!result) return;
  const append = (tag, text) => { const element = document.createElement(tag); element.textContent = text; target.append(element); return element; };
  const section = (title, text) => { if (!text) return; append('h3', title); append('p', text); };
  if (incompleteResearchStates.has(task.status)) section('检索尚未完成', researchProblem(task));
  const review = result.review || {};
  if (review.title) append('h2', review.title);
  section('摘要', review.abstract || result.summary);
  for (const item of review.sections || []) section(item.heading || '研究讨论', item.body);
  section('结论', review.conclusion);
  if (result.claims?.length) {
    append('h3', '证据与判断');
    const items = append('ol', '');
    const labels = {fact: '事实', source_conclusion: '来源结论', inference: '推断', hypothesis: '待验证假设', unknown: '尚未确定'};
    for (const claim of result.claims) { const item = document.createElement('li'); item.textContent = `${claim.text || ''}（${labels[claim.status] || claim.status || '待核验'}）${(claim.citation_ids || []).map(id => ` [${id}]`).join('')}`; items.append(item); }
  }
  for (const [key, label] of [['conflicts', '分歧与冲突'], ['limitations', '局限'], ['open_questions', '后续研究问题']]) {
    if (!result[key]?.length) continue;
    append('h3', label); const values = append('ul', '');
    for (const text of result[key]) { const item = document.createElement('li'); item.textContent = text; values.append(item); }
  }
  if (result.analysis) section('分析结果', json(result.analysis.result || result.analysis));
  if (result.experiment) section('实验设计', json(result.experiment));
  if (result.citations?.length) {
    append('h3', '参考文献');
    for (const source of result.citations) { const paragraph = append('p', `[${source.citation_id || ''}] ${source.title || ''} `); const value = source.metadata?.url; if (value) { try { const url = new URL(value); if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) { const link = document.createElement('a'); link.href = url.href; link.textContent = '原始来源'; link.target = '_blank'; link.rel = 'noopener noreferrer'; paragraph.append(link); } } catch (_) {} } }
  }
  $('task-raw-result').textContent = json(result);
}
function syncResearchControls() {
  const allowed = {confirm: ['draft', 'ready', 'paused', 'failed', 'completed', ...incompleteResearchStates], pause: ['ready', 'running'], resume: ['paused', 'failed', ...incompleteResearchStates], cancel: ['draft', 'ready', 'running', 'paused', 'failed', ...incompleteResearchStates]};
  const active = researchState.run?.taskId === state.task;
  for (const button of document.querySelectorAll('[data-action]')) {
    button.disabled = researchState.actionPending || !allowed[button.dataset.action]?.includes(researchState.status) || (active && ['confirm', 'resume'].includes(button.dataset.action));
  }
  $('synthesize').disabled = researchState.status !== 'ready' || Boolean(researchState.run) || researchState.actionPending;
  $('export-task').disabled = $('export-task-format').value !== 'json' && researchState.status !== 'completed';
  $('task-plan').disabled = researchState.status === 'running' || active || researchState.actionPending;
  $('analysis-data').disabled = $('task-plan').disabled;
  $('research-acceptance').disabled = researchState.status === 'running' || active || researchState.actionPending;
  $('research-web-search').disabled = state.taskWorkflow === 'analysis' || !state.webSearchAvailable || researchState.status === 'running' || active || researchState.actionPending;
  if (state.taskWorkflow === 'analysis' || !state.webSearchAvailable) $('research-web-search').checked = false;
}
function renderResearchTask(task, id, preservePlan = false) {
  const changedTask = state.task !== id;
  if (changedTask) { $('research-web-search').checked = false; researchState.acceptanceDirty = false; }
  if (changedTask || !researchState.acceptanceDirty) {
    const index = acceptanceLevels.indexOf(task.acceptance_level || 'loose');
    $('research-acceptance').value = String(Math.max(0, index));
  }
  renderAcceptanceLevel();
  $('research-acceptance-control').hidden = task.workflow !== 'review';
  state.task = id; state.taskWorkflow = task.workflow;
  researchState.status = task.status;
  $('task-detail').hidden = false; $('task-title').textContent = task.objective; $('task-status').textContent = researchStatusLabel(task.status); $('task-status').dataset.state = task.status;
  $('task-id').textContent = id;
  $('analysis-data-label').hidden = task.workflow !== 'analysis';
  $('synthesize').textContent = task.workflow === 'analysis' ? '执行已确认数据的描述统计（本地）' : '执行证据综合（调用模型）';
  const checkpoints = task.checkpoints || [];
  const stages = {plan: '计划草案已生成，请确认计划后执行', confirm: '计划已确认，等待执行', retrieving: '正在检索本地科研资料', query_planning: '正在将研究目标拆分为检索词', query_refinement: '正在根据证据缺口补充检索词', web_search: '正在搜索网页并读取资料', source_screening: '正在检查论文与目标的相关性', sources_screened: '来源筛选已完成，正在检查覆盖范围', screening: '正在检查论文与目标的相关性', evidence_screening: '正在检查论文与目标的相关性', evidence_selected: '资料已选取，正在等待模型综合', synthesis: '正在生成科研结果', completed: '任务已完成', failed: '任务执行失败', needs_sources: '相关资料不足，综述尚未完成', evidence_insufficient: '相关资料不足，综述尚未完成', pause: '任务已暂停', resume: '任务已恢复，可重新执行', cancel: '任务已取消'};
  const latestStage = checkpoints.at(-1)?.stage;
  const progress = (task.status === 'failed' ? '执行失败：' : '') + (researchProblem(task) || (task.status === 'completed' ? '科研任务已完成。' : stages[latestStage] || `任务状态：${researchStatusLabel(task.status)}`));
  $('task-progress').textContent = progress + '\n\n' + json({status: task.status, error: task.error || null, warnings: task.warnings || [], checkpoints});
  if (!preservePlan) $('task-plan').value = json(task.plan || {});
  $('task-raw-result').textContent = ''; renderResearchResult(task); $('context-task').value = id;
  syncResearchControls();
}
async function loadTask(id) {
  stopResearchObserver();
  const task = await get(`/api/research/${encodeURIComponent(id)}`);
  renderResearchTask(task, id);
  if ($('tab-research').classList.contains('active')) rememberMobileView('research');
  if (task.status === 'running' && researchState.run?.taskId !== id) observeResearch(id);
}
function stopResearchObserver() {
  if (researchState.observer) clearTimeout(researchState.observer.timer);
  researchState.observer = null;
}
function observeResearch(taskId) {
  stopResearchObserver();
  const observer = {taskId, timer: null}; researchState.observer = observer;
  const tick = async () => {
    if (researchState.observer !== observer || state.task !== taskId) return;
    try {
      const task = await get(`/api/research/${encodeURIComponent(taskId)}`);
      if (researchState.observer !== observer || state.task !== taskId) return;
      renderResearchTask(task, taskId, true);
      if (task.status !== 'running') {
        stopResearchObserver();
        if (researchProblem(task)) notice(researchProblem(task));
        await refreshTasks();
        return;
      }
    } catch (error) {
      if ([401, 403, 404].includes(error.status)) { stopResearchObserver(); return; }
    }
    if (researchState.observer === observer && state.task === taskId) observer.timer = setTimeout(() => void tick(), 1000);
  };
  observer.timer = setTimeout(() => void tick(), 1000);
}
async function pollResearch(run) {
  if (researchState.run !== run) return;
  try {
    const task = await get(`/api/research/${encodeURIComponent(run.taskId)}`);
    if (researchState.run === run && state.task === run.taskId) renderResearchTask(task, run.taskId, true);
  } catch (_) { /* The final POST/refresh reports connection errors without replacing the last checkpoint. */ }
  if (researchState.run === run) researchState.pollTimer = setTimeout(() => void pollResearch(run), 1000);
}
async function runResearch() {
  if (!state.task || researchState.run || researchState.status !== 'ready') return;
  stopResearchObserver();
  const taskId = state.task;
  const webSearch = !$('research-web-search').disabled && $('research-web-search').checked;
  const acceptanceLevel = selectedAcceptanceLevel();
  const run = {taskId}; researchState.run = run; researchState.status = 'running'; syncResearchControls();
  $('task-status').textContent = researchStatusLabel('running'); $('task-status').dataset.state = 'running';
  $('task-progress').textContent = '请求已提交，正在准备科研资料…';
  notice(webSearch ? '正在联网补充资料并综合证据；可用“暂停”或“取消”控制任务。' : '正在综合已导入的证据；可用“暂停”或“取消”控制任务。');
  researchState.pollTimer = setTimeout(() => void pollResearch(run), 700);
  let failure = null;
  try {
    const payload = {context_handles: handles(), web_search: webSearch};
    if (state.taskWorkflow === 'review') payload.acceptance_level = acceptanceLevel;
    const task = await post(`/api/research/${encodeURIComponent(taskId)}/synthesize`, payload);
    if (task.acceptance_level === acceptanceLevel && state.task === taskId) researchState.acceptanceDirty = false;
    if (state.task === taskId) renderResearchTask(task, taskId);
    if (researchProblem(task)) throw new Error(researchProblem(task));
    notice(task.status === 'completed' ? '科研任务已完成。' : task.status === 'paused' ? '任务已暂停，点击“继续”后可重新执行。' : task.status === 'cancelled' ? '任务已取消。' : '');
  } catch (error) { failure = error; }
  finally {
    clearTimeout(researchState.pollTimer); researchState.pollTimer = null; researchState.run = null;
    try { if (state.task === taskId) await loadTask(taskId); await refreshTasks(); }
    catch (error) { if (!failure) failure = error; }
    syncResearchControls();
  }
  if (failure) throw failure;
}
async function refreshMemories() {
  const result = await get('/api/memories'); $('memories').replaceChildren();
  for (const item of list(result, 'memories', 'items')) { const card = document.createElement('div'); card.className = 'card'; const text = document.createElement('p'); text.textContent = `${item.key || item.name || ''}：${item.value || item.content || ''}`; const button = document.createElement('button'); button.textContent = '删除'; button.onclick = safe(async () => { await api(`/api/memories/${encodeURIComponent(item.memory_id || item.id)}`, {method: 'DELETE'}); await refreshMemories(); }); card.append(text, button); $('memories').append(card); }
}
function characterMemoryControls(enabled) {
  for (const id of ['character-memory-enabled', 'character-memory-save', 'character-memory-clear']) $(id).disabled = !enabled;
}
function showCharacterMemory(value) {
  characterMemoryWritable = Boolean(value.available && value.can_write !== false);
  $('character-memory-enabled').checked = Boolean(value.enabled);
  characterMemoryControls(characterMemoryWritable);
  $('character-memory-status').textContent = value.available ? `${value.enabled ? '已启用' : '已关闭'} · ${value.entry_count} 条专属记忆${value.can_write === false ? ' · 当前凭据只可读取状态' : ''}` : '专属记忆存储暂不可用，普通对话仍可使用。';
}
const promptSettingsState = {modes: {}, mode: 'research', loaded: false, busy: false, allowed: false,
  maxChars: 20000, fixedNote: '', message: '', draft: null};
function promptItem() {
  return promptSettingsState.modes[promptSettingsState.mode] || {};
}
function renderPromptSettings() {
  const item = promptItem();
  const saved = item.effective || item.builtin || '';
  const text = promptSettingsState.draft ?? saved;
  const busy = promptSettingsState.busy;
  const allowed = promptSettingsState.allowed;
  $('prompt-mode').value = promptSettingsState.mode;
  $('prompt-mode').disabled = busy;
  $('prompt-text').value = text;
  $('prompt-text').disabled = busy || !allowed;
  $('prompt-text').maxLength = promptSettingsState.maxChars;
  $('prompt-save').disabled = busy || !allowed;
  $('prompt-reset').disabled = busy || !allowed;
  $('prompt-count').textContent = `${text.length} / ${promptSettingsState.maxChars}`;
  const active = Boolean(item.custom_active);
  const stateText = allowed
    ? (active ? '当前使用自定义提示词（保存在本机）。' : '当前使用内置提示词。')
    : '当前凭据只能查看提示词。';
  $('prompt-status').textContent = (promptSettingsState.message || stateText)
    + (promptSettingsState.fixedNote ? '\n' + promptSettingsState.fixedNote : '');
}
async function refreshPromptSettings() {
  const status = $('prompt-status');
  status.textContent = '正在读取提示词…';
  try {
    const result = await get('/api/settings/prompt');
    promptSettingsState.modes = result.modes || {};
    promptSettingsState.maxChars = result.max_chars || 20000;
    promptSettingsState.fixedNote = result.fixed_note || '';
    promptSettingsState.allowed = result.can_write !== false;
    promptSettingsState.loaded = true;
    promptSettingsState.message = '';
    promptSettingsState.draft = null;
    if (!promptSettingsState.modes[promptSettingsState.mode]) {
      promptSettingsState.mode = Object.keys(promptSettingsState.modes)[0] || 'research';
    }
    renderPromptSettings();
  } catch (error) {
    status.textContent = error.message || '提示词设置暂不可用。';
  }
}
async function savePromptSettings(reset = false) {
  if (promptSettingsState.busy) return;
  const text = reset ? '' : $('prompt-text').value;
  if (!reset && !text.trim()) {
    promptSettingsState.message = '提示词不能为空；要恢复内置内容请点“恢复内置”。';
    renderPromptSettings();
    return;
  }
  if (!reset) promptSettingsState.draft = text;
  promptSettingsState.busy = true;
  promptSettingsState.message = reset ? '正在恢复内置提示词…' : '正在保存提示词…';
  renderPromptSettings();
  try {
    const result = await api('/api/settings/prompt', {
      method: 'PUT',
      body: JSON.stringify({mode: promptSettingsState.mode, prompt: text}),
    }).then(response => response.json());
    promptSettingsState.modes = result.modes || promptSettingsState.modes;
    promptSettingsState.allowed = result.can_write !== false;
    promptSettingsState.fixedNote = result.fixed_note || promptSettingsState.fixedNote;
    promptSettingsState.message = reset ? '已恢复内置提示词。' : '提示词已保存，下一轮对话生效。';
    promptSettingsState.draft = null;
  } catch (error) {
    promptSettingsState.message = error.message || '提示词保存失败。';
  } finally {
    promptSettingsState.busy = false;
    renderPromptSettings();
  }
}
async function refreshCharacterMemory() {  characterMemoryControls(false);
  try { showCharacterMemory(await get('/api/character-memory')); }
  catch (error) { characterMemoryWritable = false; $('character-memory-status').textContent = error.status === 403 ? '当前访问凭据没有记忆权限。' : error.message; }
}
async function updateCharacterMemory(clear = false) {
  if (!characterMemoryWritable) return;
  if (clear && !confirm('清空当前身份下 Amadeus 的全部专属记忆？聊天历史和用户偏好仍保留。')) return;
  characterMemoryControls(false);
  try {
    const response = await api('/api/character-memory', clear ? {method: 'DELETE'} : {method: 'PUT', body: JSON.stringify({enabled: $('character-memory-enabled').checked})});
    showCharacterMemory(await response.json());
  } catch (error) { $('character-memory-status').textContent = error.message; characterMemoryControls(characterMemoryWritable); }
}
async function refreshHealth() { $('health').textContent = json(await get('/ready')); }
function applyConnectionConfig(config) {
  const configured = config.api_key_configured ?? config.provider_configured;
  if (typeof configured === 'boolean') $('connection').textContent = configured ? '模型凭据已配置' : '需要配置模型凭据';
  applySearchCapabilities(config);
  if (config.mobile) {
    state.mobile = config.mobile.paired === true;
    window.AmadeusMobile?.configure(config.mobile);
    $('auth-form').closest('.panel').hidden = state.mobile;
  }
}
function applySearchCapabilities(config) {
  state.webSearchAvailable = config.web_search_supported !== false && config.web_search_enabled !== false;
  $('web-search').checked = state.webSearchAvailable && state.webSearchPreference;
  syncResearchControls();
  $('web-search-help').textContent = state.webSearchAvailable ? config.web_search_mode === 'external' ? '先检索网页再回答，搜索可能单独计费' : '按需查询公开信息；可能产生搜索费用' : config.provider === 'openai' || config.web_search_supported === false ? '可在“记忆与设置”中配置独立联网搜索' : '服务端已关闭联网搜索';
  syncChatControls();
}
function llmSettingsControls() {
  $('llm-settings-fields').disabled = llmSettingsState.busy || !llmSettingsState.allowed;
  const ark = $('llm-provider').value === 'ark';
  $('llm-web-search').disabled = llmSettingsState.busy || !llmSettingsState.allowed || !ark;
  if (!ark) $('llm-web-search').checked = false;
  $('llm-base-url').placeholder = ark ? 'https://ark.cn-beijing.volces.com/api/v3' : 'https://relay.example/v1';
  $('llm-provider-hint').textContent = ark ? '方舟原生联网搜索需在账号开通后使用；也可配置下方独立联网搜索。' : 'OpenAI 兼容接口使用标准聊天协议，可通过下方独立 Search / Fetch 联网，无需更换聊天模型。';
}
function fillLLMSettings(config) {
  $('llm-provider').value = config.provider || 'ark';
  $('llm-base-url').value = config.base_url || '';
  $('llm-model').value = config.model || '';
  $('llm-api-key').value = '';
  $('llm-api-key').placeholder = config.api_key_configured ? '已配置 · 留空保留当前 Key' : '填写 API Key';
  $('llm-web-search').checked = Boolean(config.native_web_search_enabled);
  $('llm-key-hint').textContent = config.api_key_configured ? '当前 Key 已配置。留空保留，保存新 Key 后不回显；更换 Host 时请填写新 Key。' : '填写中转站或模型服务提供的 Key，保存到本机后不会回显。';
  llmSettingsState.allowed = true; llmSettingsState.loaded = true; llmSettingsControls();
}
async function refreshLLMSettings() {
  if (llmSettingsState.loaded || llmSettingsState.busy) return;
  llmSettingsState.busy = true; llmSettingsControls();
  $('llm-settings-status').textContent = '正在读取模型连接…';
  try {
    const config = await get('/api/settings/llm'); fillLLMSettings(config);
    $('llm-settings-status').textContent = '可修改连接并保存，或先测试当前输入的配置。';
  } catch (error) {
    llmSettingsState.allowed = false;
    llmSettingsState.loaded = error.status === 403;
    $('llm-settings-status').textContent = error.status === 403 ? '当前访问凭据没有模型设置权限，文字对话仍可正常使用。' : error.message;
  } finally { llmSettingsState.busy = false; llmSettingsControls(); }
}
function llmSettingsPayload() {
  const payload = {provider: $('llm-provider').value, base_url: $('llm-base-url').value.trim(), model: $('llm-model').value.trim(), web_search_enabled: $('llm-provider').value === 'ark' && $('llm-web-search').checked};
  const key = $('llm-api-key').value.trim(); if (key) payload.api_key = key;
  return payload;
}
async function submitLLMSettings(testOnly = false) {
  if (llmSettingsState.busy || !llmSettingsState.allowed || !$('llm-settings-form').reportValidity()) return;
  const payload = llmSettingsPayload();
  llmSettingsState.busy = true; llmSettingsControls(); notice();
  $('llm-settings-status').textContent = testOnly ? '正在测试模型连接…' : '正在保存并应用模型连接…';
  try {
    const result = testOnly ? await post('/api/settings/llm/test', payload) : await (await api('/api/settings/llm', {method: 'PUT', body: JSON.stringify(payload)})).json();
    if (testOnly) {
      if (result.ok === false) throw new Error(result.message || '连接测试未成功。');
      $('llm-settings-status').textContent = `${result.message || '连接测试成功'}${Number.isFinite(result.latency_ms) ? ` · ${(result.latency_ms / 1000).toFixed(2)} 秒` : ''}。测试未保存配置，可直接点击“保存并应用”。`;
    } else {
      fillLLMSettings(result); applyConnectionConfig(result);
      $('llm-settings-status').textContent = result.message || '已保存并应用。聊天、科研和语音翻译将使用新连接。';
      void refreshHealth().catch(() => {});
    }
  } catch (error) { $('llm-settings-status').textContent = error.message; }
  finally { llmSettingsState.busy = false; llmSettingsControls(); }
}
function searchSettingsControls() {
  $('search-settings-fields').disabled = searchSettingsState.busy || !searchSettingsState.allowed;
}
function fillSearchSettings(config) {
  $('search-enabled').checked = Boolean(config.enabled);
  $('search-base-url').value = config.base_url || 'https://api.deepseek.com/v1';
  $('search-api-key').value = '';
  $('search-api-key').placeholder = config.api_key_configured ? '已配置 · 留空保留当前搜索 Key' : '填写搜索服务 API Key';
  $('search-key-hint').textContent = config.api_key_configured ? '当前搜索 Key 已配置，留空保留。此连接独立于 LLM；更换搜索 Host 时请填写新 Key。' : '填写独立搜索服务的 Key。搜索 Key 与 LLM Key 分别保存在本机，不回显已保存值。';
  $('search-max-results').value = config.max_results ?? 5;
  $('search-fetch-pages').value = config.fetch_pages ?? 2;
  searchSettingsState.timeout = Number.isFinite(config.timeout_seconds) ? config.timeout_seconds : 20;
  searchSettingsState.loaded = true; searchSettingsState.allowed = true; searchSettingsControls();
}
async function refreshSearchSettings() {
  if (searchSettingsState.loaded || searchSettingsState.busy) return;
  searchSettingsState.busy = true; searchSettingsControls();
  $('search-settings-status').textContent = '正在读取独立搜索配置…';
  try {
    const config = await get('/api/settings/search'); fillSearchSettings(config);
    $('search-settings-status').textContent = config.available ? '独立搜索已就绪，可通过对话中的“自动联网搜索”按需使用。' : config.enabled ? '独立搜索尚未就绪，请检查搜索 Key 并测试连接。' : '独立搜索当前关闭，填写配置后勾选启用并保存。';
  } catch (error) {
    searchSettingsState.allowed = false; searchSettingsState.loaded = error.status === 403;
    $('search-settings-status').textContent = error.status === 403 ? '当前访问凭据没有独立搜索设置权限，文字对话仍可正常使用。' : error.message;
  } finally { searchSettingsState.busy = false; searchSettingsControls(); }
}
function searchSettingsPayload() {
  const payload = {enabled: $('search-enabled').checked, base_url: $('search-base-url').value.trim(), max_results: Number($('search-max-results').value), fetch_pages: Number($('search-fetch-pages').value), timeout_seconds: searchSettingsState.timeout};
  const key = $('search-api-key').value.trim(); if (key) payload.api_key = key;
  return payload;
}
async function submitSearchSettings(testOnly = false) {
  if (searchSettingsState.busy || !searchSettingsState.allowed || !$('search-settings-form').reportValidity()) return;
  searchSettingsState.busy = true; searchSettingsControls(); notice();
  $('search-settings-status').textContent = testOnly ? '正在测试固定公开问题的搜索…' : '正在保存独立搜索配置…';
  try {
    const payload = searchSettingsPayload();
    const result = testOnly ? await post('/api/settings/search/test', payload) : await (await api('/api/settings/search', {method: 'PUT', body: JSON.stringify(payload)})).json();
    if (testOnly) {
      if (result.ok === false) throw new Error(result.message || '搜索连接测试未成功。');
      $('search-settings-status').textContent = `${result.message || '搜索连接成功'}${Number.isFinite(result.results_count) ? ` · ${result.results_count} 条结果` : ''}${Number.isFinite(result.latency_ms) ? ` · ${(result.latency_ms / 1000).toFixed(2)} 秒` : ''}。测试未保存配置，可直接点击“保存搜索设置”。`;
    } else {
      fillSearchSettings(result); applySearchCapabilities(result);
      $('search-settings-status').textContent = result.message || '已保存搜索设置，当前聊天模型和现有会话保持不变。';
      void refreshHealth().catch(() => {});
    }
  } catch (error) { $('search-settings-status').textContent = error.message; }
  finally { searchSettingsState.busy = false; searchSettingsControls(); }
}
function speechSettingsControls() {
  $('speech-settings-fields').disabled = speechSettingsState.busy || !speechSettingsState.allowed;
}
function speechModels() { return Array.isArray(speechSettingsState.status?.tts?.models) ? speechSettingsState.status.tts.models : []; }
function fillSpeechLanguages(modelId, preferred) {
  const select = $('speech-voice-language');
  const model = speechModels().find(item => item.id === modelId);
  const languages = Array.isArray(model?.languages) ? model.languages : [];
  select.replaceChildren(...languages.map(language => { const option = document.createElement('option'); option.value = language.code; option.textContent = language.label; return option; }));
  if (languages.some(language => language.code === preferred)) select.value = preferred;
  else if (languages.length) select.value = languages[0].code;
  select.disabled = !languages.length;
}
function fillSpeechSettings(status) {
  speechSettingsState.status = status;
  const tts = status?.tts || {};
  const selected = tts.selected || {};
  const models = speechModels();
  const modelSelect = $('speech-voice-model');
  modelSelect.replaceChildren(...models.map(model => {
    const option = document.createElement('option');
    option.value = model.id;
    option.textContent = `${model.label}${model.installed === false ? '（未安装）' : ''}`;
    option.disabled = model.installed === false;
    return option;
  }));
  if (selected.model && models.some(model => model.id === selected.model)) modelSelect.value = selected.model;
  else if (models.length) modelSelect.value = models[0].id;
  fillSpeechLanguages(modelSelect.value, selected.language);
  speechSettingsState.loaded = true; speechSettingsState.allowed = true; speechSettingsControls();
}
async function refreshSpeechSettings() {
  if (speechSettingsState.loaded || speechSettingsState.busy) return;
  speechSettingsState.busy = true; speechSettingsControls();
  $('speech-settings-status').textContent = '正在读取本机声线目录…';
  try {
    const status = await get('/api/speech/status');
    const wasReady = Boolean(status.tts?.ready);
    fillSpeechSettings(status);
    $('speech-settings-status').textContent = wasReady
      ? `当前：${status.tts.voice_label}${status.tts.warming ? ' · GPU 预热中' : ''}。`
      : '所选声音模型尚未安装或依赖未就绪；可先运行 scripts/setup_speech.py 下载模型。';
  } catch (error) {
    speechSettingsState.allowed = false; speechSettingsState.loaded = error.status === 403;
    $('speech-settings-status').textContent = error.status === 403 ? '当前访问凭据没有语音设置权限，仍可使用已就绪的声线朗读。' : error.message;
  } finally { speechSettingsState.busy = false; speechSettingsControls(); }
}
async function submitSpeechSettings() {
  if (speechSettingsState.busy || !speechSettingsState.allowed) return;
  const model = $('speech-voice-model').value, language = $('speech-voice-language').value;
  if (!model || !language) return;
  speechSettingsState.busy = true; speechSettingsControls(); notice();
  $('speech-settings-status').textContent = '正在保存声线并应用…';
  try {
    const response = await api('/api/speech/voice', {method: 'PUT', body: JSON.stringify({model, language})});
    const result = await response.json();
    fillSpeechSettings(result);
    $('speech-settings-status').textContent = `${result.message || '已切换声线。'}${result.tts?.warming ? ' GPU 正在后台预热。' : ''}`;
    await window.AmadeusMedia?.refreshStatus();
  } catch (error) {
    $('speech-settings-status').textContent = error.status === 403 ? '当前访问凭据没有语音设置权限，未能保存。' : error.message;
  } finally { speechSettingsState.busy = false; speechSettingsControls(); }
}
async function refreshContexts() {
  const task = $('context-task').value; const result = await get(`/api/contexts?task_id=${encodeURIComponent(task)}`); $('contexts').replaceChildren();
  for (const item of list(result, 'contexts', 'items')) { const card = document.createElement('div'); card.className = 'card'; const pre = document.createElement('pre'); pre.textContent = json(item); const button = document.createElement('button'); button.textContent = '撤销'; button.onclick = safe(async () => { await api(`/api/contexts/${encodeURIComponent(item.context_handle || item.handle)}?task_id=${encodeURIComponent(task)}`, {method: 'DELETE'}); await refreshContexts(); }); card.append(pre, button); $('contexts').append(card); }
}
async function connect() {
  let config;
  try { config = await get('/api/config'); }
  catch (error) {
    if (mobileEntry && error.status === 401) { location.replace('/mobile'); return; }
    throw error;
  }
  applyConnectionConfig(config);
  await window.AmadeusWorkTools?.setIdentity(config.identity);
  $('mcp-url').textContent = location.origin + '/mcp/';
  const now = new Date(); $('handoff-json').value = json({handoff_id: crypto.randomUUID(), source_agent: config.identity.agent, source_system: config.identity.system, task_id: '填写已创建的 task_id', objective: '需要协作的研究目标', summary: '简要上下文', claims: [], artifacts: [], citations: [], constraints: [], open_questions: [], confidence: 0.5, created_at: now.toISOString(), expires_at: new Date(now.getTime() + 3600000).toISOString(), sensitivity: 'public'});
  await refreshSessions();
}
document.querySelectorAll('nav button').forEach(button => button.onclick = () => tab(button.dataset.tab));
$('rail-toggle').onclick = () => setRail(!$('rail').classList.contains('open'));
$('rail-backdrop').onclick = closeRail;
$('sessions').addEventListener('scroll', () => closeSessionMenus(), {passive: true});
for (const [panel, button] of popovers) $(button).onclick = () => togglePopover(panel, button);
document.addEventListener('click', event => {
  for (const [panel, button] of popovers) {
    if (!$(panel).hidden && !$(panel).contains(event.target) && !$(button).contains(event.target)) closePopovers();
  }
  if (!event.target.closest?.('.session-row')) closeSessionMenus();
});
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape') return;
  if (hasOpenPopover()) closePopovers();
  else if (document.querySelector('#sessions .session-actions:not([hidden])')) closeSessionMenus();
  else closeRail();
});
let sessionResizeTimer = null;
const mobileSheetQuery = window.matchMedia('(max-width: 940px)');
const sheetStorageKey = 'amadeus.mobile.sheetHeight';
let layoutHeight = 0, keyboardInset = 0, keyboardOverlap = 0, typingSheetHeight = null;
let preferredSheetHeight = storedSheetHeight();
function mobileSheet() { return document.querySelector('#tab-chat .dialogue-column'); }
function syncKeyboardViewport() {
  const style = document.documentElement.style;
  if (!mobileSheetQuery.matches) {
    layoutHeight = keyboardOverlap = 0;
    typingSheetHeight = null;
    style.removeProperty('--mobile-layout-height');
    style.removeProperty('--mobile-keyboard-overlap');
    document.body.classList.remove('keyboard-open');
    syncMobileSheet();
    return;
  }
  const viewport = window.visualViewport;
  const visibleBottom = Math.round(viewport && viewport.scale < 1.05
    ? viewport.height + viewport.offsetTop : window.innerHeight);
  const editing = document.activeElement?.matches('textarea, input:not([type]), input:is([type=text],[type=search],[type=password],[type=url],[type=number],[type=email])');
  const resizedForKeyboard = (editing || keyboardOverlap > 0) && layoutHeight - visibleBottom > 80;
  if (!keyboardInset && !resizedForKeyboard) layoutHeight = window.innerHeight;
  if (window.innerHeight > layoutHeight) layoutHeight = window.innerHeight;
  keyboardOverlap = Math.min(layoutHeight, Math.max(keyboardInset, resizedForKeyboard ? layoutHeight - visibleBottom : 0));
  if (!keyboardOverlap) typingSheetHeight = null;
  style.setProperty('--mobile-layout-height', `${layoutHeight}px`);
  style.setProperty('--mobile-keyboard-overlap', `${keyboardOverlap}px`);
  document.body.classList.toggle('keyboard-open', keyboardOverlap > 0);
  syncMobileSheet();
}
window.AmadeusViewport = {
  setKeyboardInset(pixels) {
    keyboardInset = Math.round(pixels / window.devicePixelRatio);
    syncKeyboardViewport();
  },
};
function restingSheetBounds() {
  const viewport = layoutHeight || window.innerHeight;
  const minimum = Math.min(Math.max(240, Math.round(viewport * .32)), Math.round(viewport * .60));
  return {minimum, maximum: Math.max(minimum, Math.round(viewport * .82))};
}
function keyboardSheetBounds(sheet, resting) {
  const visible = layoutHeight - keyboardOverlap;
  const frame = sheet.offsetHeight - sheet.clientHeight + parseFloat(getComputedStyle(sheet).paddingBottom);
  const controls = [...sheet.children].reduce((height, child) => {
    if (!child.getClientRects().length) return height;
    const style = getComputedStyle(child);
    const size = child.id === 'messages'
      ? parseFloat(style.paddingTop) + parseFloat(style.paddingBottom) : child.offsetHeight;
    return height + size + parseFloat(style.marginTop) + parseFloat(style.marginBottom);
  }, frame);
  const minimum = Math.min(visible, Math.ceil(controls));
  return {minimum, maximum: Math.max(minimum, resting.maximum - keyboardOverlap)};
}
function clampSheetHeight(height, {minimum, maximum}) {
  return Math.round(Math.min(maximum, Math.max(minimum, height)));
}
function defaultSheetHeight() { return Math.round((layoutHeight || window.innerHeight) * .5); }
function storedSheetHeight() {
  try {
    const value = Number(localStorage.getItem(sheetStorageKey));
    return Number.isFinite(value) && value > 0 ? value : null;
  } catch (_) { return null; }
}
function applySheetHeight(height, bounds, handle = $('chat-sheet-handle')) {
  const sheet = mobileSheet();
  const next = clampSheetHeight(height, bounds);
  sheet.style.height = `${next}px`;
  if (handle) {
    handle.setAttribute('aria-valuemin', String(bounds.minimum));
    handle.setAttribute('aria-valuemax', String(bounds.maximum));
    handle.setAttribute('aria-valuenow', String(next));
  }
  return next;
}
function syncMobileSheet() {
  const sheet = mobileSheet();
  if (!mobileSheetQuery.matches) {
    sheet.style.removeProperty('height');
    return;
  }
  const resting = restingSheetBounds();
  const height = clampSheetHeight(preferredSheetHeight ?? defaultSheetHeight(), resting);
  // Moving the bottom edge by the IME overlap keeps the user's top edge fixed.
  const bounds = keyboardOverlap ? keyboardSheetBounds(sheet, resting) : resting;
  applySheetHeight((typingSheetHeight ?? height) - keyboardOverlap, bounds);
}
function initMobileSheet() {
  const handle = $('chat-sheet-handle');
  if (!handle) return;
  const sheet = mobileSheet();
  function resize(height, persist = false) {
    const resting = restingSheetBounds();
    const bounds = keyboardOverlap ? keyboardSheetBounds(sheet, resting) : resting;
    const next = applySheetHeight(height, bounds, handle);
    if (keyboardOverlap) typingSheetHeight = next + keyboardOverlap;
    else if (persist) {
      preferredSheetHeight = next;
      try { localStorage.setItem(sheetStorageKey, String(next)); } catch (_) {}
    }
  }
  let drag = null;
  handle.addEventListener('pointerdown', event => {
    if (!mobileSheetQuery.matches || (event.pointerType === 'mouse' && event.button !== 0)) return;
    event.preventDefault();
    if (!keyboardOverlap) handle.focus({preventScroll: true});
    drag = {id: event.pointerId, startY: event.clientY,
      startHeight: sheet.getBoundingClientRect().height};
    try { handle.setPointerCapture(event.pointerId); } catch (_) {}
    document.body.classList.add('sheet-resizing');
  });
  handle.addEventListener('pointermove', event => {
    if (!drag || event.pointerId !== drag.id) return;
    event.preventDefault();
    resize(drag.startHeight + drag.startY - event.clientY);
  });
  const finish = event => {
    if (!drag) return;
    if (event.pointerId !== undefined && event.pointerId !== drag.id) return;
    resize(sheet.getBoundingClientRect().height, true);
    try {
      if (handle.hasPointerCapture(drag.id)) handle.releasePointerCapture(drag.id);
    } catch (_) {}
    drag = null;
    document.body.classList.remove('sheet-resizing');
  };
  handle.addEventListener('pointerup', finish);
  handle.addEventListener('pointercancel', finish);
  handle.addEventListener('lostpointercapture', finish);
  handle.addEventListener('keydown', event => {
    if (!mobileSheetQuery.matches) return;
    const current = sheet.getBoundingClientRect().height;
    if (event.key === 'ArrowUp') { event.preventDefault(); resize(current + 24, true); }
    else if (event.key === 'ArrowDown') { event.preventDefault(); resize(current - 24, true); }
    else if (event.key === 'Home') { event.preventDefault(); resize(defaultSheetHeight() - keyboardOverlap, true); }
  });
  window.visualViewport?.addEventListener('resize', syncKeyboardViewport);
  window.addEventListener('orientationchange', () => { layoutHeight = keyboardOverlap = 0; });
  if (mobileSheetQuery.addEventListener) mobileSheetQuery.addEventListener('change', syncKeyboardViewport);
  else mobileSheetQuery.addListener?.(syncKeyboardViewport);
  syncKeyboardViewport();
}
initMobileSheet();
window.addEventListener('resize', () => {
  if (window.innerWidth > 940) closeRail();
  closeSessionMenus();
  syncKeyboardViewport();
  clearTimeout(sessionResizeTimer);
  sessionResizeTimer = setTimeout(fitSessionTitles, 120);
});
$('new-session').onclick = safe(newSession); $('chat-form').onsubmit = safe(sendChat);
$('mode').onchange = safe(changeMode); $('chat-details').onchange = renderChatPresentation;
$('web-search').checked = state.webSearchPreference;
$('web-search').onchange = () => { state.webSearchPreference = $('web-search').checked; try { localStorage.setItem(webSearchPreferenceKey, String(state.webSearchPreference)); } catch (_) {} };
try { $('avatar-touch-enabled').checked = localStorage.getItem(touchPreferenceKey) !== 'false'; } catch (_) {}
$('avatar-touch-enabled').onchange = () => { try { localStorage.setItem(touchPreferenceKey, String($('avatar-touch-enabled').checked)); } catch (_) {} syncTouchControls(); };
$('avatar-card').addEventListener('amadeus:touch', safe(event => touchAvatar(event.detail?.region)));
new MutationObserver(records => {
  if (records.some(record => record.type === 'attributes' && record.target instanceof HTMLCanvasElement ||
    record.type === 'childList' && [...record.addedNodes, ...record.removedNodes].some(node => node instanceof HTMLCanvasElement))) syncTouchControls();
}).observe($('avatar-card'), {subtree: true, childList: true, attributes: true, attributeFilter: ['data-avatar-ready', 'data-avatar-expression', 'data-avatar-animation-status']});
document.querySelectorAll('[data-touch-region]').forEach(button => { button.onclick = safe(() => touchAvatar(button.dataset.touchRegion)); });
document.querySelectorAll('[data-avatar-expression-preview]').forEach(button => { button.onclick = () => { if (!button.disabled) window.AmadeusAvatar?.setExpression?.(button.dataset.avatarExpressionPreview, {duration: 8000}); }; });
$('avatar-expand').onclick = () => {
  const viewer = $('avatar-viewer');
  if (viewer.open) { viewer.close(); return; }
  $('avatar-viewer-host').append($('avatar-card'));
  $('avatar-expand').setAttribute('aria-label', '收起角色');
  $('avatar-expand').setAttribute('aria-expanded', 'true');
  viewer.showModal();
};
$('avatar-viewer').addEventListener('close', () => {
  const column = document.querySelector('.avatar-column');
  column.insertBefore($('avatar-card'), column.querySelector('.voice-controls'));
  window.AmadeusLive2DSettings?.updatePreview();
  $('avatar-expand').setAttribute('aria-label', '放大角色');
  $('avatar-expand').setAttribute('aria-expanded', 'false');
  $('avatar-expand').focus();
});
$('message').onkeydown = event => { if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); $('chat-form').requestSubmit(); } };
$('stop').onclick = () => { state.controller?.abort(); window.AmadeusWorkTools?.finishTurn({cancelled: true}); };
$('delete-session').onclick = safe(async () => {
  if (state.controller || state.modePending || window.AmadeusMedia?.busy) return;
  const id = state.session;
  if (!id || !confirm('删除当前会话及历史？')) return;
  window.AmadeusMedia?.reset();
  window.AmadeusWorkTools?.resetEvents();
  window.AmadeusAvatar?.setExpression?.('neutral');
  await api(`/api/sessions/${encodeURIComponent(id)}`, {method: 'DELETE'});
  state.session = null;
  mobileHistory = mobileHistory.filter(view => view.tab !== 'chat' || view.item !== id);
  if (mobileView.tab === 'chat' && mobileView.item === id) mobileView = {tab: 'chat', item: null};
  $('message-list').replaceChildren();
  $('sources').replaceChildren();
  resetChatPresentation(state.mode);
  await refreshSessions();
});
$('research-form').onsubmit = safe(async () => { const task = await post('/api/research', {objective: $('objective').value, workflow: $('workflow').value}); await refreshTasks(); await loadTask(task.task_id || task.id); });
document.querySelectorAll('[data-action]').forEach(button => button.onclick = safe(async () => {
  if (!state.task || button.disabled || researchState.actionPending) return;
  const taskId = state.task;
  const changes = button.dataset.action === 'confirm' ? {plan: JSON.parse($('task-plan').value)} : null;
  if (changes && !$('analysis-data-label').hidden && $('analysis-data').value.trim()) { changes.data = JSON.parse($('analysis-data').value); changes.seed = 42; }
  researchState.actionPending = true; syncResearchControls();
  try { await post(`/api/research/${encodeURIComponent(taskId)}/action`, {action: button.dataset.action, changes}); if (state.task === taskId) await loadTask(taskId); await refreshTasks(); notice(); }
  finally { researchState.actionPending = false; syncResearchControls(); }
}));
$('task-chat').onclick = safe(async () => { $('session-task').value = state.task; await newSession(); });
$('synthesize').onclick = safe(runResearch);
$('research-acceptance').oninput = () => { researchState.acceptanceDirty = true; renderAcceptanceLevel(); };
$('export-task').onclick = safe(async () => { const format = $('export-task-format').value; const response = await api(`/api/research/${encodeURIComponent(state.task)}/export?format=${encodeURIComponent(format)}`); const url = URL.createObjectURL(await response.blob()); const a = document.createElement('a'); a.href = url; a.download = `amadeus-research.${format === 'markdown' ? 'md' : format}`; a.click(); setTimeout(() => URL.revokeObjectURL(url), 1000); });
$('export-task-format').onchange = syncResearchControls;
$('search-form').onsubmit = safe(async () => { const result = await post('/api/knowledge/search', {query: $('query').value, purpose: $('purpose').value}); $('search-results').replaceChildren(); for (const item of result.evidence || []) $('search-results').append(evidenceCard(item)); if (!result.evidence?.length) notice('没有足够相关的资料。可导入文献后重试。'); else notice(result.warnings?.join('\n') || ''); });
$('source-file').onchange = safe(async () => { const file = $('source-file').files[0]; if (file) { if (file.size > 240000) throw new Error('文件过大，请拆分资料或使用命令行摄取。'); $('source-text').value = await file.text(); if (!$('source-title').value) $('source-title').value = file.name; } });
$('ingest-form').onsubmit = safe(async () => { const url = $('source-url').value.trim(); const metadata = {title: $('source-title').value, authors: $('source-authors').value.split(',').map(s => s.trim()).filter(Boolean), year: $('source-year').value ? Number($('source-year').value) : null, source_kind: url ? 'paper' : 'note'}; if (url.startsWith('10.')) metadata.doi = url; else if (url) metadata.url = url; $('ingest-result').textContent = json(await post('/api/knowledge/ingest', {text: $('source-text').value, metadata})); });
$('context-list-form').onsubmit = safe(refreshContexts); $('handoff-form').onsubmit = safe(async () => { $('handoff-result').textContent = json(await post('/api/contexts', JSON.parse($('handoff-json').value))); });
$('memory-form').onsubmit = safe(async () => { await post('/api/memories', {key: $('memory-key').value, value: $('memory-value').value, opt_in: $('memory-opt-in').checked}); await refreshMemories(); });
$('generate-titles').onclick = safe(async () => {
  const button = $('generate-titles'); const status = $('generate-titles-status');
  button.disabled = true; status.textContent = '正在逐条生成，请稍候…';
  try {
    const result = await post('/api/sessions/generate-titles', {});
    const failed = Array.isArray(result.failed) ? result.failed.length : 0;
    status.textContent = `已处理 ${result.processed ?? 0} 个会话，生成 ${result.generated ?? 0} 个标题，失败 ${failed} 个。`;
    await refreshSessions();
  } finally { button.disabled = false; }
});
$('session-notes-refresh').onclick = safe(refreshSessionNotes);
$('prompt-mode').onchange = () => {
  promptSettingsState.mode = $('prompt-mode').value;
  promptSettingsState.message = '';
  promptSettingsState.draft = null;
  renderPromptSettings();
};
$('prompt-text').oninput = () => {
  promptSettingsState.draft = $('prompt-text').value;
  $('prompt-count').textContent = `${$('prompt-text').value.length} / ${promptSettingsState.maxChars}`;
};
$('prompt-save').onclick = safe(() => savePromptSettings(false));
$('prompt-reset').onclick = safe(async () => {
  if (confirm('恢复当前模式的内置提示词？已保存的自定义内容会被清除。')) {
    await savePromptSettings(true);
  }
});
$('character-memory-save').onclick = () => void updateCharacterMemory();
$('character-memory-clear').onclick = () => void updateCharacterMemory(true);
$('llm-settings-form').onsubmit = event => { event.preventDefault(); void submitLLMSettings(); };
$('llm-test').onclick = () => void submitLLMSettings(true);
$('llm-provider').onchange = llmSettingsControls;
$('search-settings-form').onsubmit = event => { event.preventDefault(); void submitSearchSettings(); };
$('search-settings-test').onclick = () => void submitSearchSettings(true);
$('speech-settings-form').onsubmit = event => { event.preventDefault(); void submitSpeechSettings(); };
$('speech-voice-model').onchange = () => fillSpeechLanguages($('speech-voice-model').value);
$('auth-form').onsubmit = safe(async () => { state.controller?.abort(); window.AmadeusMessageFeed?.resetIdentity(); window.AmadeusMedia?.reset(); stopResearchObserver(); state.task = null; researchState.status = null; $('task-detail').hidden = true; syncResearchControls(); state.token = $('client-token').value.trim(); $('client-token').value = ''; await window.AmadeusWorkTools?.resetIdentity(); llmSettingsState.loaded = false; llmSettingsState.allowed = false; $('llm-api-key').value = ''; llmSettingsControls(); searchSettingsState.loaded = false; searchSettingsState.allowed = false; $('search-api-key').value = ''; searchSettingsControls(); speechSettingsState.loaded = false; speechSettingsState.allowed = false; speechSettingsControls(); state.session = null; $('message-list').replaceChildren(); $('sources').replaceChildren(); renderChatPresentation(); await connect(); await window.AmadeusMedia?.refreshStatus(); await window.AmadeusLive2DSettings?.init({api}); if ($('tab-memory').classList.contains('active')) { await refreshLLMSettings(); await refreshSearchSettings(); await refreshSpeechSettings(); await refreshCharacterMemory(); await refreshPromptSettings(); await window.AmadeusWorkTools?.refresh(); await window.AmadeusMessageFeed?.refresh(); await refreshSessionNotes(); } notice(); });
$('refresh-health').onclick = safe(refreshHealth); $('trace-form').onsubmit = safe(async () => { $('trace-result').textContent = json(await get(`/api/traces/${encodeURIComponent($('trace-id').value)}`)); });
$('shutdown-service').onclick = safe(async () => { if (confirm('停止本地 Amadeus 服务？在途任务将停止，可稍后重新启动。')) { await post('/api/shutdown', {}); $('connection').textContent = '服务已停止'; notice('服务正在安全停止。再次双击 amadeus_app.pyw 可重新启动。'); } });
window.AmadeusMedia?.init({api, getSession: () => state.session, ensureSession: async () => state.session || await newSession(), onBusyChange: syncChatControls});
window.AmadeusMobile?.init({api, busy: chatBusy, onChange: syncChatControls, notice, closePopovers,
  ensureSession: async () => state.session || await newSession(), send: sendChat});
window.AmadeusWorkTools?.init({api, getSession: () => state.session, onModeChange: syncChatControls});
window.AmadeusMessageFeed?.init({get, post, notice});
if (window.AmadeusLive2DSettings) window.AmadeusLive2DSettings.init({api}).then(() => syncTouchControls()).catch(() => { $('avatar-status').textContent = '角色展示暂不可用，文字与语音仍可使用。'; });
renderChatPresentation(); safe(connect)();
