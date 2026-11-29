/* Live2D settings and previews use the active renderer, avoiding duplicate GPU copies. */
'use strict';
(() => {
  const EVENTS = {idle: '待机', thinking: '思考', speaking: '说话', happy: '开心', shy: '害羞', angry: '生气', confused: '困惑', dazed: '发呆', head: '摸头', cheek: '脸颊', shoulder: '肩膀', chest: '胸前', hand: '手'};
  const TOUCH = ['head', 'cheek', 'shoulder', 'chest', 'hand'];
  const $ = id => document.getElementById(id);
  const copy = value => JSON.parse(JSON.stringify(value));
  let api, models = [], settings = {enabled: true, selected_model: null, models: {}}, activeId = null, eventName = 'idle';
  let busy = false, writable = true, loaded = false, lastRegions = '', beforePreview, mappingDirty = false;
  const avatar = () => window.AmadeusAvatar;
  const status = text => { $('live2d-settings-status').textContent = text; };
  function model() { return models.find(item => item.id === activeId); }
  function config() {
    if (!activeId) return {};
    if (!settings.models[activeId]) settings.models[activeId] = {};
    const c = settings.models[activeId], caps = model()?.capabilities || {};
    c.transform ||= {x: 0, y: 0, scale: 1}; c.mappings ||= {}; c.touch_regions ||= []; c.hit_areas ||= {};
    c.idle = {enabled: true, breath: true, sway: true, strength: 1, prefer_native: true, ...c.idle};
    c.rendering = {antialias: 'standard', ...c.rendering};
    c.eye_blink ||= {enabled: true, parameters: caps.eye_blink || []}; c.lip_sync ||= {enabled: true, parameters: caps.lip_sync || []};
    return c;
  }
  function options(select, entries, empty = '未配置') {
    select.replaceChildren(); if (empty !== null) select.add(new Option(empty, ''));
    for (const [value, name] of entries) select.add(new Option(name, value));
  }
  function controls() {
    $('live2d-fields').disabled = !loaded || busy;
    for (const id of ['live2d-save', 'live2d-register', 'live2d-delete']) $(id).disabled = !loaded || busy || !writable;
    $('live2d-delete').hidden = model()?.source !== 'imported';
    $('live2d-cancel').hidden = !busy;
  }
  function selection() {
    return {motion: $('live2d-motion').value || null, expression: $('live2d-expression').value || null,
      loop: $('live2d-loop').checked, priority: Number($('live2d-priority').value),
      fade_in: Number($('live2d-fade-in').value), fade_out: Number($('live2d-fade-out').value), sound: $('live2d-sound').checked};
  }
  function storeMapping() {
    if (!activeId || !mappingDirty) return; config().mappings[eventName] = selection(); mappingDirty = false;
  }
  function applyConfig() {
    if (avatar()?.getInfo().model?.id === activeId) avatar().configure(copy(config()));
  }
  function showMapping() {
    const c = config(), automatic = !Object.hasOwn(c.mappings, 'idle') && c.idle.prefer_native && model()?.idle_motion;
    const m = c.mappings[eventName] || (eventName === 'idle' && automatic ? {motion: automatic, loop: true, priority: 1} : {});
    $('live2d-motion').value = m.motion || ''; $('live2d-expression').value = m.expression || '';
    $('live2d-loop').checked = m.loop === true; $('live2d-priority').value = String(m.priority || 2);
    $('live2d-fade-in').value = m.fade_in ?? .3; $('live2d-fade-out').value = m.fade_out ?? .3;
    $('live2d-sound').checked = m.sound === true; mappingDirty = false; showMotionInfo();
  }
  function showMotionInfo() {
    const m = model()?.motions?.find(item => item.id === $('live2d-motion').value);
    const v = m?.validation;
    const description = m ? `${m.file}${m.declared === false ? '（目录中发现，未登记于清单）' : ''}` : '选择已有动作或表情后试播。';
    $('live2d-motion-info').textContent = description + (v ? `\n曲线：Parameter ${v.parameters?.length ?? v.parameters ?? 0} · PartOpacity ${v.parts?.length ?? v.parts ?? 0} · Model ${v.model?.length ?? v.model ?? 0}${v.errors?.length ? '\n' + v.errors.join('\n') : ''}` : '');
  }
  function showPhysics(info = avatar()?.getInfo()) {
    const m = model(); if (!m || !$('live2d-physics-info')) return;
    const binding = m.physics;
    const runtime = info?.model?.id === m.id ? info.diagnostics?.physics : null;
    const sources = {declared: '清单声明', same_stem: '同名自动匹配', unique: '唯一文件自动匹配'};
    if (binding?.status === 'bound') {
      const state = runtime?.status === 'loaded' ? runtime.enabled ? '已加载并启用' : '已加载，已关闭' : '已绑定';
      $('live2d-physics-info').textContent = `物理${state}：${binding.file}（${sources[binding.source] || '模型资源'}）。自动待机与原生动作的参数变化会驱动物理。`;
    } else {
      const states = {ambiguous: '存在多个候选文件，无法确定对应物理。请在模型清单中指定 Physics。',
        missing: '清单指定的物理文件不存在。', invalid: '物理文件格式无效。',
        unavailable: m.format === 'cubism2' ? '此 Cubism 2 模型没有提供兼容物理文件。' : '模型目录中没有找到对应的 .physics3.json。'};
      $('live2d-physics-info').textContent = '物理：' + (states[binding?.status] || (m.capabilities?.physics ? '模型已声明物理资源。' : '模型没有提供物理资源。'));
    }
  }
  function showIdle(info = avatar()?.getInfo()) {
    const c = config(), m = model(); if (!m || !$('live2d-idle-info')) return;
    const selected = Object.hasOwn(c.mappings, 'idle') ? c.mappings.idle.motion : c.idle.prefer_native ? m.idle_motion : null;
    const clip = m.motions?.find(item => item.id === selected);
    const currentMode = info?.model?.id === activeId ? info.idle?.mode : null;
    $('live2d-idle-info').textContent = !c.idle.enabled ? '自动待机已关闭。眨眼与语音口型由下方各自的开关控制。' :
      `${clip ? `原生待机：${clip.name}${Object.hasOwn(c.mappings, 'idle') ? '（使用你的事件映射）' : '（自动循环）'}。` : '未选择原生待机，使用模型已有参数的呼吸与轻摆。'}${currentMode === 'preview' ? ' 当前正在试播；结束后恢复自动待机。' : ''}`;
  }
  function showRendering(info = avatar()?.getInfo()) {
    if (!$('live2d-rendering-info')) return;
    const quality = {off: '关闭', standard: '标准', high: '高质量'}, mode = config().rendering.antialias;
    const active = info?.model?.id === activeId ? info.rendering : null;
    if (!active) { $('live2d-rendering-info').textContent = `选择：${quality[mode]}。启用模型后显示实际画质。`; return; }
    const context = active.context || {}, samples = context.samples ?? 0;
    const antialias = context.contextAntialias ? `MSAA${samples ? ' ' + samples + '×' : ''}` : active.mode === 'off' ? 'MSAA 已关闭' : '设备未启用 MSAA';
    const filtering = {trilinear: '纹理三线性过滤', mixed: '部分贴图三线性过滤', linear: '纹理线性过滤'}[context.textureFiltering] || '纹理过滤已配置';
    $('live2d-rendering-info').textContent = `实际画布 ${active.width}×${active.height}；${antialias}；${filtering}；渲染比例 ${Number(active.effectiveRatio || 1).toFixed(2)}×。${active.clamped ? '已按设备上限或像素预算降低超采样。' : ''}`;
  }
  function renderRegions() {
    const regions = config().touch_regions;
    const signature = JSON.stringify(regions); if (signature === lastRegions) return; lastRegions = signature;
    const root = $('live2d-regions'); root.replaceChildren();
    if (!regions.length) { const p = document.createElement('p'); p.className = 'muted'; p.textContent = '尚无自定义区域。在预览上拖出矩形，或添加归一化坐标。'; root.append(p); return; }
    regions.forEach((region, index) => {
      const row = document.createElement('div'); row.className = 'live2d-region-row';
      const enabled = document.createElement('input'); enabled.type = 'checkbox'; enabled.checked = region.enabled !== false; enabled.setAttribute('aria-label', `启用区域 ${index + 1}`);
      enabled.onchange = () => { region.enabled = enabled.checked; applyConfig(); }; row.append(enabled);
      const event = document.createElement('select'); event.setAttribute('aria-label', `区域 ${index + 1} 事件`); options(event, TOUCH.map(id => [id, EVENTS[id]]), null); event.value = region.event;
      event.onchange = () => { region.event = event.value; applyConfig(); }; row.append(event);
      for (const key of ['x', 'y', 'width', 'height']) {
        const input = document.createElement('input'); input.type = 'number'; input.min = '0'; input.max = '1'; input.step = '.01'; input.value = Number(region[key]).toFixed(3); input.setAttribute('aria-label', `区域 ${index + 1} ${key}`); input.title = key;
        input.onchange = () => {
          region[key] = Math.max(0, Math.min(1, Number(input.value) || 0));
          if (region.x + region.width > 1) region.width = 1 - region.x;
          if (region.y + region.height > 1) region.height = 1 - region.y;
          applyConfig(); lastRegions = ''; renderRegions();
        }; row.append(input);
      }
      const remove = document.createElement('button'); remove.type = 'button'; remove.textContent = '删除'; remove.onclick = () => { regions.splice(index, 1); applyConfig(); renderRegions(); }; row.append(remove); root.append(row);
    });
  }
  function showModel() {
    const m = model(); if (!m) return;
    const c = config(), caps = m.capabilities || {};
    $('live2d-model').value = activeId;
    options($('live2d-motion'), (m.motions || []).map(item => [item.id, `${item.group} / ${item.name}${item.declared === false ? ' · 目录发现' : ''}`]));
    options($('live2d-expression'), (m.expressions || []).map(item => [item.id, item.name + (item.declared === false ? ' · 目录发现' : '')]));
    $('live2d-scale').value = c.transform.scale ?? 1; $('live2d-position-x').value = c.transform.x ?? 0; $('live2d-position-y').value = c.transform.y ?? 0;
    $('live2d-eye-enabled').checked = c.eye_blink.enabled !== false; $('live2d-eye-parameters').value = (c.eye_blink.parameters || []).join(', ');
    $('live2d-lip-enabled').checked = c.lip_sync.enabled !== false; $('live2d-lip-parameters').value = (c.lip_sync.parameters || []).join(', ');
    $('live2d-idle-enabled').checked = c.idle.enabled;
    $('live2d-idle-native').checked = c.idle.prefer_native;
    $('live2d-idle-breath').checked = c.idle.breath;
    $('live2d-idle-sway').checked = c.idle.sway;
    $('live2d-idle-strength').value = c.idle.strength;
    $('live2d-antialias').value = c.rendering.antialias;
    const textureInfo = (caps.textures || []).map(t => `${t.width || '?'}×${t.height || '?'}`).join('、');
    $('live2d-model-info').textContent = `${m.name} · ${m.format === 'cubism2' ? 'Cubism 2 (.moc)' : 'Cubism 3+ (.moc3)'}\n${m.path || m.model_url}\n贴图：${textureInfo || '无'}；RGBA 基线约 ${Math.round((caps.texture_bytes_rgba || 0) / 1024 ** 2)} MiB；动作 ${(m.motions || []).length}，表情 ${(m.expressions || []).length}\n物理：${caps.physics ? '有' : '无'}；Pose：${caps.pose ? '有' : '无'}；眨眼参数 ${caps.eye_blink?.length || 0}；口型参数 ${caps.lip_sync?.length || 0}${m.warnings?.length ? '\n' + m.warnings.join('\n') : ''}`;
    const hitRoot = $('live2d-hit-areas'); hitRoot.replaceChildren();
    for (const area of caps.hit_areas || []) {
      const label = document.createElement('label'); label.textContent = `原生区域 ${area.name}`;
      const select = document.createElement('select'); options(select, TOUCH.map(id => [id, EVENTS[id]]), '关闭'); select.value = c.hit_areas[area.id] || '';
      select.onchange = () => { if (select.value) config().hit_areas[area.id] = select.value; else delete config().hit_areas[area.id]; applyConfig(); }; label.append(select); hitRoot.append(label);
    }
    $('live2d-parameter-hint').textContent = (!caps.eye_blink?.length ? '模型未声明眨眼参数；可关闭，或从实际参数中选择。' : '') + (!caps.lip_sync?.length ? ' 模型未声明口型参数；不会自动猜测。' : ' TTS 口型会避开当前动作使用的参数。');
    showPhysics(); showIdle(); showRendering(); showMapping(); lastRegions = ''; renderRegions(); controls();
  }
  async function run(fn) {
    try { return await fn(); } catch (error) { status(error.status === 401 || error.status === 403 ? '没有 Live2D 设置权限。请在访问凭据中使用具有 settings:read / settings:write 权限的令牌。' : error.message); return false; }
  }
  async function switchModel(id) {
    if (busy || !models.some(item => item.id === id)) return false;
    if (activeId) storeMapping(); const previous = activeId; busy = true; controls(); status('正在验证候选模型并加载预览…');
    try {
      const target = settings.models[id] || {};
      const ok = await avatar().selectModel(id, {config: target});
      if (!ok) { $('live2d-model').value = previous || ''; status($('avatar-status').textContent); return false; }
      activeId = id; settings.selected_model = id; settings.models[id] = avatar().getSettings(); showModel();
      status('预览已切换。保存并应用后，刷新页面会恢复此模型。'); return true;
    } finally { busy = false; controls(); }
  }
  function updatePreview() {
    const card = $('avatar-card'); if (!card || $('avatar-viewer').open) return;
    const preview = $('tab-memory').classList.contains('active') && !$('settings-character').hidden;
    const host = preview ? $('live2d-preview-host') : document.querySelector('.avatar-column');
    if (card.parentElement !== host) host.insertBefore(card, host.querySelector('.voice-controls'));
  }
  async function save() {
    if (!activeId || busy) return;
    storeMapping(); applyConfig(); settings.enabled = $('live2d-enabled').checked; settings.selected_model = activeId;
    const before = beforePreview && copy(beforePreview); busy = true; controls();
    try {
      const saved = await (await api('/api/live2d/settings', {method: 'PUT', body: JSON.stringify(settings)})).json();
      settings = {...settings, ...saved}; beforePreview = copy(settings);
      if (!settings.enabled) { avatar().destroy(); $('avatar-status').textContent = 'Live2D 展示已关闭。'; }
      else if (!avatar().getInfo().ready) await avatar().init({canvas: $('avatar-canvas'), status: $('avatar-status'), fetchAsset: api, catalog: models, settings});
      status('Live2D 设置已保存；原模型及动画文件保持原样。');
    } catch (error) {
      if (before) beforePreview = before;
      throw error;
    } finally { busy = false; controls(); }
  }
  async function refresh({initialize = false} = {}) {
    const data = await (await api('/api/live2d/catalog')).json(); models = data.models || []; writable = data.can_write !== false;
    settings = {enabled: true, selected_model: null, models: {}, ...data.settings}; beforePreview = copy(settings);
    options($('live2d-model'), models.map(m => [m.id, `${m.name} · ${m.format === 'cubism2' ? 'Cubism 2' : 'Cubism 3+'}`]), null);
    avatar().setCatalog(models); $('live2d-enabled').checked = settings.enabled; loaded = true;
    activeId = data.effective_model || settings.selected_model || models.find(m => m.source === 'builtin' && m.format === 'cubism3')?.id || models[0]?.id;
    if (initialize) await avatar().init({canvas: $('avatar-canvas'), status: $('avatar-status'), fetchAsset: api, catalog: models, settings: {...settings, selected_model: activeId}});
    else if (avatar().getInfo().model) activeId = avatar().getInfo().model.id;
    if (activeId) showModel(); controls(); status(`${models.length} 个模型。${writable ? '选择并预览后保存。' : '当前令牌可预览，不能写入设置。'}${data.warnings?.length ? '\n' + data.warnings.join('\n') : ''}`);
  }
  function mount() {
    if ($('live2d-fields')) return;
    $('live2d-settings').innerHTML = `<h3>Live2D 模型与动作</h3>
      <p class="muted">使用模型作者已有动作和表情。每个模型单独保存映射、触摸区域及位置；下方预览与对话共用同一角色。</p>
      <fieldset id="live2d-fields" disabled><div class="live2d-settings-grid"><div class="live2d-editor">
      <label class="llm-search-toggle"><input id="live2d-enabled" type="checkbox" checked> 启用 Live2D 展示</label>
      <label>模型<select id="live2d-model"></select></label><div class="row wrap"><button id="live2d-refresh" type="button">刷新目录</button><button id="live2d-delete" class="danger" type="button" hidden>移除导入记录</button></div>
      <p id="live2d-physics-info" class="muted" role="status"></p>
      <div class="live2d-rendering-controls"><label>抗锯齿<select id="live2d-antialias"><option value="off">关闭</option><option value="standard" selected>标准</option><option value="high">高质量（性能更重）</option></select></label>
      <p class="muted">标准使用硬件多重采样与贴图平滑，减轻运动边缘闪烁；高质量额外使用 2 倍超采样，显存和运算开销更大。设备不支持时会降低实际画质。切换后预览，保存后恢复。</p><p id="live2d-rendering-info" class="muted" role="status"></p></div>
      <div class="live2d-idle-controls"><h4>自动待机</h4>
      <label class="llm-search-toggle"><input id="live2d-idle-enabled" type="checkbox" checked> 自动循环待机</label>
      <label class="llm-search-toggle"><input id="live2d-idle-native" type="checkbox" checked> 优先使用作者的原生待机动作</label>
      <div class="row wrap"><label class="llm-search-toggle"><input id="live2d-idle-breath" type="checkbox" checked> 呼吸</label><label class="llm-search-toggle"><input id="live2d-idle-sway" type="checkbox" checked> 轻摆</label><label>效果强度<input id="live2d-idle-strength" type="number" min="0" max="2" step=".1" value="1"></label></div>
      <p id="live2d-idle-info" class="muted" role="status"></p>
      <p class="muted">原生待机以最低优先级播放，交互结束后恢复。没有原生待机时，呼吸与轻摆驱动模型已有参数和物理；原生动作播放期间暂停这些自动效果。强度只控制呼吸与轻摆。关闭自动待机后，仍可分别关闭下方眨眼和口型。</p></div>
      <details><summary>模型资源与能力</summary><pre id="live2d-model-info"></pre></details>
      <details><summary>添加本机模型目录</summary><p class="muted">填写运行 Amadeus 的电脑上的目录或清单绝对路径。保留原目录、相对路径和作者文件。</p>
      <label>目录 / model3.json / model.json 路径<input id="live2d-import-path" spellcheck="false" placeholder="C:\\Models\\角色"></label>
      <details><summary>只有 MOC3 时补充资源</summary><label>MOC3 相对路径<input id="live2d-import-moc" placeholder="character.moc3"></label><label>贴图相对路径（每行一张）<textarea id="live2d-import-textures" rows="3" placeholder="textures/texture_00.png"></textarea></label><p class="muted">MOC3 本身无法渲染。应用单独保存索引，不写入作者文件。</p></details><button id="live2d-register" type="button">登记模型</button></details>
      <div class="live2d-transform"><label>缩放<input id="live2d-scale" type="number" min=".2" max="4" step=".05" value="1"></label><label>水平位置<input id="live2d-position-x" type="number" min="-2" max="2" step=".05" value="0"></label><label>垂直位置<input id="live2d-position-y" type="number" min="-2" max="2" step=".05" value="0"></label></div>
      <div class="row wrap"><label class="llm-search-toggle"><input id="live2d-move" type="checkbox"> 在预览中拖动 / 滚轮缩放</label><button id="live2d-reset-transform" type="button">适应画面</button></div>
      <h4>事件映射与试播</h4><label>角色事件<select id="live2d-event"></select></label>
      <label>动作<select id="live2d-motion"></select></label><label>表情<select id="live2d-expression"></select></label>
      <div class="live2d-transform"><label>优先级<select id="live2d-priority"><option value="1">1 · 待机</option><option value="2" selected>2 · 普通</option><option value="3">3 · 强制</option></select></label><label>淡入（秒）<input id="live2d-fade-in" type="number" min="0" max="10" step=".1" value=".3"></label><label>淡出（秒）<input id="live2d-fade-out" type="number" min="0" max="10" step=".1" value=".3"></label></div>
      <div class="row wrap"><label class="llm-search-toggle"><input id="live2d-loop" type="checkbox"> 循环动作</label><label class="llm-search-toggle"><input id="live2d-sound" type="checkbox"> 播放动作自带声音</label></div>
      <p class="muted">动作声音默认关闭；启用后与 TTS 共用输出。TTS 说话时静音动作声音。动作先写入参数，表情随后混合；高优先级事件可中断低优先级动作，同优先级保留当前动作；主动试播会强制切换。</p>
      <div class="row wrap"><button id="live2d-play" type="button">试播组合</button><button id="live2d-stop" type="button">停止试播</button><button id="live2d-clear" type="button">清除映射</button><button id="live2d-default" type="button">恢复默认</button></div><p id="live2d-motion-info" class="muted"></p>
      <details><summary>眨眼与语音口型</summary><label class="llm-search-toggle"><input id="live2d-eye-enabled" type="checkbox"> 启用眨眼</label><label>眨眼参数 ID（逗号分隔）<input id="live2d-eye-parameters" spellcheck="false"></label><label class="llm-search-toggle"><input id="live2d-lip-enabled" type="checkbox"> 启用 TTS 口型</label><label>口型参数 ID（逗号分隔）<input id="live2d-lip-parameters" spellcheck="false"></label><p id="live2d-parameter-hint" class="muted"></p></details>
      <details><summary>触摸区域</summary><div id="live2d-hit-areas"></div><p class="muted">未配置区域的模型不会套用其他角色的网格或坐标。归一化 x、y 从模型左上角起，宽高范围 0–1。</p><label>区域事件<select id="live2d-region-event"></select></label><div class="row wrap"><button id="live2d-region-mark" type="button">在预览拖框标注</button><button id="live2d-region-add" type="button">添加坐标区域</button><button id="live2d-region-cancel" type="button">取消标注</button></div><div id="live2d-regions"></div></details>
      <details><summary>播放诊断与实际模型参数</summary><pre id="live2d-diagnostics"></pre></details>
      </div><div><div id="live2d-preview-host"></div><p class="muted">切换成功后再保存。较大模型会先释放旧显存，失败时尝试恢复旧模型；实际流畅度取决于设备。</p></div></div></fieldset>
      <div class="row wrap"><button id="live2d-save" type="button" class="primary" disabled>保存并应用 Live2D 设置</button><button id="live2d-cancel" type="button" hidden>取消加载</button></div><p id="live2d-settings-status" class="muted" role="status">正在加载模型目录…</p>`;
    options($('live2d-event'), Object.entries(EVENTS), null); options($('live2d-region-event'), TOUCH.map(id => [id, EVENTS[id]]), null);
    $('live2d-model').onchange = () => void run(() => switchModel($('live2d-model').value));
    $('live2d-antialias').onchange = () => void run(async () => {
      if (busy) return;
      const requested = $('live2d-antialias').value, previous = config().rendering.antialias;
      if (avatar().getInfo().model?.id !== activeId) { config().rendering.antialias = requested; showRendering(); status('画质选择已更新，保存并启用模型后应用。'); return; }
      busy = true; controls(); status('正在加载并验证所选抗锯齿画质…');
      try {
        const ok = await avatar().setRendering(requested);
        if (ok) { settings.models[activeId] = avatar().getSettings(); status('抗锯齿画质已应用到预览。保存后刷新页面会恢复。'); }
        else { config().rendering.antialias = previous; status($('avatar-status').textContent); }
        $('live2d-antialias').value = config().rendering.antialias; showRendering();
      } finally { busy = false; controls(); }
    });
    $('live2d-event').onchange = () => { storeMapping(); eventName = $('live2d-event').value; showMapping(); };
    for (const id of ['live2d-motion', 'live2d-expression', 'live2d-loop', 'live2d-priority', 'live2d-fade-in', 'live2d-fade-out', 'live2d-sound']) $(id).onchange = () => { mappingDirty = true; storeMapping(); applyConfig(); showMotionInfo(); showIdle(); };
    $('live2d-play').onclick = () => void run(async () => { storeMapping(); applyConfig(); const played = await avatar().preview(selection()); status(played ? '正在播放所选作者资源；可随时停止。' : '此组合未配置动作或表情。'); });
    $('live2d-stop').onclick = () => { avatar().stopPreview(); status('试播已停止，恢复当前状态映射。'); };
    $('live2d-clear').onclick = () => { config().mappings[eventName] = {motion: null, expression: null, loop: false, priority: 2, fade_in: .3, fade_out: .3, sound: false}; showMapping(); applyConfig(); avatar().stopPreview(); showIdle(); status('已清空此事件的动作与表情。待机的呼吸与轻摆由自动待机开关单独控制。'); };
    $('live2d-default').onclick = () => { delete config().mappings[eventName]; showMapping(); applyConfig(); avatar().stopPreview(); showIdle(); status(eventName === 'idle' ? '已恢复自动选择作者原生待机；没有原生待机时使用呼吸与轻摆。' : '此事件已恢复默认：没有指定动作或表情。'); };
    for (const id of ['live2d-idle-enabled', 'live2d-idle-native', 'live2d-idle-breath', 'live2d-idle-sway', 'live2d-idle-strength']) $(id).onchange = () => {
      config().idle = {enabled: $('live2d-idle-enabled').checked, prefer_native: $('live2d-idle-native').checked,
        breath: $('live2d-idle-breath').checked, sway: $('live2d-idle-sway').checked, strength: Math.min(2, Math.max(0, Number($('live2d-idle-strength').value) || 0))};
      applyConfig(); showIdle(); if (eventName === 'idle') showMapping();
    };
    for (const id of ['live2d-scale', 'live2d-position-x', 'live2d-position-y']) $(id).oninput = () => { config().transform = {scale: Number($('live2d-scale').value), x: Number($('live2d-position-x').value), y: Number($('live2d-position-y').value)}; applyConfig(); };
    $('live2d-reset-transform').onclick = () => { config().transform = {scale: 1, x: 0, y: 0}; applyConfig(); showModel(); };
    $('live2d-move').onchange = () => avatar().setMoveMode($('live2d-move').checked);
    for (const id of ['live2d-eye-enabled', 'live2d-eye-parameters', 'live2d-lip-enabled', 'live2d-lip-parameters']) $(id).onchange = () => {
      config().eye_blink = {enabled: $('live2d-eye-enabled').checked, parameters: $('live2d-eye-parameters').value.split(/[,，]/).map(s => s.trim()).filter(Boolean)};
      config().lip_sync = {enabled: $('live2d-lip-enabled').checked, parameters: $('live2d-lip-parameters').value.split(/[,，]/).map(s => s.trim()).filter(Boolean)}; applyConfig();
    };
    $('live2d-region-mark').onclick = () => { $('live2d-move').checked = false; avatar().setMoveMode(false); avatar().markTouchRegion($('live2d-region-event').value); $('avatar-canvas').scrollIntoView({block: 'center'}); status('请在角色预览上按住并拖出矩形区域。'); };
    $('live2d-region-cancel').onclick = () => avatar().markTouchRegion(null);
    $('live2d-region-add').onclick = () => { config().touch_regions.push({event: $('live2d-region-event').value, x: .25, y: .25, width: .2, height: .2, enabled: true}); applyConfig(); renderRegions(); };
    $('live2d-save').onclick = () => void run(save); $('live2d-cancel').onclick = () => avatar().cancelLoad();
    $('live2d-refresh').onclick = () => void run(() => refresh());
    $('live2d-register').onclick = () => void run(async () => {
      const body = {path: $('live2d-import-path').value.trim()};
      if ($('live2d-import-moc').value.trim()) body.moc = $('live2d-import-moc').value.trim();
      const textures = $('live2d-import-textures').value.split(/\r?\n/).map(s => s.trim()).filter(Boolean); if (textures.length) body.textures = textures;
      await api('/api/live2d/models/register', {method: 'POST', body: JSON.stringify(body)}); await refresh(); status('模型已登记。可从模型列表选择后预览。');
    });
    $('live2d-delete').onclick = () => void run(async () => {
      if (model()?.source !== 'imported') return;
      await api(`/api/live2d/models/${encodeURIComponent(activeId)}`, {method: 'DELETE'}); await refresh({initialize: true}); status('已移除应用索引；模型原文件保留。');
    });
    window.addEventListener('amadeus:avatar-change', event => {
      const info = event.detail;
      if (!info?.model) return;
      if (info.model.id !== activeId) {
        if (busy || !models.some(item => item.id === info.model.id)) return;
        activeId = info.model.id; settings.selected_model = activeId;
        settings.models[activeId] = copy(info.settings); showModel();
      }
      showPhysics(info); showIdle(info); showRendering(info);
      const runtime = avatar().getRuntime(), ids = Array.from(runtime?.parameters?.ids || []);
      const parameterMatch = group => ({configured: info.settings?.[group]?.parameters || [],
        matched: (info.settings?.[group]?.parameters || []).filter(id => ids.includes(id)),
        missing: (info.settings?.[group]?.parameters || []).filter(id => !ids.includes(id))});
      $('live2d-diagnostics').textContent = JSON.stringify({runtime: info.diagnostics, parameters: ids,
        eye_blink: parameterMatch('eye_blink'), lip_sync: parameterMatch('lip_sync')}, null, 2);
      if (info.settings) {
        const c = config(); c.transform = copy(info.settings.transform);
        if (info.settings.rendering) { c.rendering = copy(info.settings.rendering); $('live2d-antialias').value = c.rendering.antialias; }
        if (JSON.stringify(c.touch_regions) !== JSON.stringify(info.settings.touch_regions)) c.touch_regions = copy(info.settings.touch_regions);
        const t = info.settings.transform;
        if (t) { $('live2d-scale').value = t.scale; $('live2d-position-x').value = t.x; $('live2d-position-y').value = t.y; }
        renderRegions();
      }
    });
  }
  async function init({api: request} = {}) {
    api = request; mount(); loaded = false; controls();
    const success = await run(async () => { await refresh({initialize: true}); return true; });
    if (!success) { loaded = false; controls(); }
    updatePreview(); return success;
  }
  window.AmadeusLive2DSettings = Object.freeze({init, refresh: () => run(() => refresh()), updatePreview});
})();
