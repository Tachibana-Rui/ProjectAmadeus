/* Model-independent avatar orchestration; author assets stay read-only. */
'use strict';
(() => {
  const STATES = new Set(['idle', 'thinking', 'speaking', 'listening']);
  const EXPRESSIONS = new Set(['neutral', 'shy', 'angry', 'confused', 'dazed', 'thinking', 'happy']);
  const LABELS = {idle: '在线', thinking: '正在思考…', speaking: '正在说话…', listening: '正在聆听…'};
  const TOUCH = {head: '摸头', cheek: '脸颊', shoulder: '肩膀', chest: '胸前', hand: '手'};
  const clone = value => JSON.parse(JSON.stringify(value));
  const clamp = (value, min, max) => Math.min(max, Math.max(min, Number(value) || 0));
  let current = null, pending = null, generation = 0, catalog = [], host = null;
  let interactionEnabled = true, marking = null, moving = false, resourceFetch = window.fetch.bind(window);

  function label(text) { if (host?.status) host.status.textContent = text; }
  function changed() { window.dispatchEvent(new CustomEvent('amadeus:avatar-change', {detail: getInfo()})); }
  function message(error) {
    if (error?.name === 'AbortError') return '模型加载已取消或超时。';
    const known = {avatar_webgl_unavailable: '浏览器未启用 WebGL，无法显示角色。',
      avatar_texture_too_large: '此模型贴图超过显卡纹理尺寸上限，请使用支持更大纹理的设备。',
      avatar_runtime_unavailable: 'Live2D 运行库未加载，请刷新页面重试。'};
    return known[error?.message] || `Live2D：${error?.message || '模型加载或播放失败'}`;
  }
  function defaults(model, value = {}) {
    const capabilities = model?.capabilities || {};
    return {...value, transform: {x: 0, y: 0, scale: 1, ...value.transform},
      mappings: value.mappings || {}, touch_regions: value.touch_regions || [], hit_areas: value.hit_areas || {},
      idle: {enabled: true, breath: true, sway: true, strength: 1, prefer_native: true, ...value.idle},
      rendering: {antialias: 'standard', ...value.rendering},
      eye_blink: {enabled: true, parameters: capabilities.eye_blink || [], ...value.eye_blink},
      lip_sync: {enabled: true, parameters: capabilities.lip_sync || [], ...value.lip_sync}};
  }
  function release(i) {
    if (!i || i.released) return;
    i.released = true; i.abort.abort(); cancelAnimationFrame(i.frame); clearTimeout(i.expressionTimer); clearTimeout(i.previewTimer);
    i.observer?.disconnect(); document.removeEventListener('visibilitychange', i.onVisibility);
    window.removeEventListener('resize', i.onResize);
    for (const [event, listener] of Object.entries(i.listeners || {})) i.canvas.removeEventListener(event, listener);
    i.runtime?.dispose(); i.canvas.dataset.avatarReady = 'false';
    if (!i.canvas.isConnected) i.runtime?.gl.getExtension('WEBGL_lose_context')?.loseContext();
  }
  function destroy() { generation++; pending?.abort(); pending = null; release(current); current = null; changed(); }
  function geometry(i) {
    const b = i.runtime.bounds;
    if (!b || ![b.left, b.right, b.top, b.bottom].every(Number.isFinite) || b.right <= b.left || b.top <= b.bottom) throw new Error('avatar_model_bounds_invalid');
    return b;
  }
  function resize(i, fallback) {
    const rect = i.canvas.getBoundingClientRect();
    const w = rect.width || fallback?.width || 300, h = rect.height || fallback?.height || 480;
    const mode = i.config.rendering.antialias, baseRatio = Math.min(devicePixelRatio || 1, 2);
    const ratio = baseRatio * (mode === 'high' ? 2 : 1), gl = i.runtime.gl;
    if (gl.isContextLost()) return;
    const viewportLimit = gl.getParameter(gl.MAX_VIEWPORT_DIMS), renderbufferLimit = gl.getParameter(gl.MAX_RENDERBUFFER_SIZE);
    const limits = {width: Math.min(4096, viewportLimit[0], renderbufferLimit), height: Math.min(4096, viewportLimit[1], renderbufferLimit),
      pixels: (navigator.deviceMemory && navigator.deviceMemory < 4 ? 4 : 8) * 1024 ** 2};
    const requestedWidth = Math.max(1, Math.round(w * ratio)), requestedHeight = Math.max(1, Math.round(h * ratio));
    const downscale = Math.min(1, limits.width / requestedWidth, limits.height / requestedHeight, Math.sqrt(limits.pixels / (requestedWidth * requestedHeight)));
    const width = Math.max(1, Math.floor(requestedWidth * downscale)), height = Math.max(1, Math.floor(requestedHeight * downscale));
    const resolution = {mode, width, height, cssWidth: w, cssHeight: h, requestedRatio: ratio,
      effectiveRatio: Math.min(width / w, height / h), supersampling: mode === 'high' ? 2 : 1, clamped: downscale < 1, limits};
    const resolutionChanged = JSON.stringify(i.rendering) !== JSON.stringify(resolution);
    i.rendering = resolution;
    if (i.canvas.width !== width) i.canvas.width = width;
    if (i.canvas.height !== height) i.canvas.height = height;
    if (i.runtime.diagnostics?.rendering) i.runtime.diagnostics.rendering.resolution = clone(resolution);
    const b = geometry(i), t = i.config.transform;
    const padding = i.config.idle.enabled ? .86 : .92;
    const scale = Math.min(i.canvas.width * padding / (b.right - b.left), i.canvas.height * padding / (b.top - b.bottom)) * clamp(t.scale, .2, 4);
    const sx = 2 * scale / i.canvas.width, sy = 2 * scale / i.canvas.height;
    i.matrix.set([sx, 0, 0, 0, 0, sy, 0, 0, 0, 0, 1, 0,
      -(b.left + b.right) / 2 * sx + clamp(t.x, -2, 2), -(b.bottom + b.top) / 2 * sy + clamp(t.y, -2, 2), 0, 1]);
    if (resolutionChanged && i === current) changed();
  }
  function modelPoint(i, clientX, clientY) {
    const r = i.canvas.getBoundingClientRect(); if (!r.width || !r.height) return null;
    const m = i.matrix;
    return {x: ((clientX - r.left) / r.width * 2 - 1 - m[12]) / m[0], y: (1 - (clientY - r.top) / r.height * 2 - m[13]) / m[5]};
  }
  function normalizedPoint(i, x, y) {
    const p = modelPoint(i, x, y); if (!p) return null; const b = geometry(i);
    return {x: clamp((p.x - b.left) / (b.right - b.left), 0, 1), y: clamp((b.top - p.y) / (b.top - b.bottom), 0, 1)};
  }
  function hitTest(clientX, clientY) {
    const i = current;
    if (!i || i.released || i.canvas.dataset.avatarReady !== 'true') return null;
    const rect = i.canvas.getBoundingClientRect();
    if (clientX < rect.left || clientX > rect.right || clientY < rect.top || clientY > rect.bottom) return null;
    const p = modelPoint(i, clientX, clientY), b = geometry(i); if (!p) return null;
    const x = (p.x - b.left) / (b.right - b.left), y = (b.top - p.y) / (b.top - b.bottom);
    for (const region of i.config.touch_regions) if (region.enabled !== false && TOUCH[region.event] && x >= region.x && x <= region.x + region.width && y >= region.y && y <= region.y + region.height) return region.event;
    for (const area of i.model.capabilities?.hit_areas || []) {
      const event = i.config.hit_areas[area.name] || i.config.hit_areas[area.id];
      if (TOUCH[event] && i.runtime.hitTest?.(area.name, p.x, p.y)) return event;
    }
    return null;
  }
  function schedule(i) { if (!i.released && !document.hidden && !i.frame) i.frame = requestAnimationFrame(time => render(i, time)); }
  function idleSelection(i) {
    if (Object.hasOwn(i.config.mappings, 'idle')) return i.config.mappings.idle;
    if (!i.config.idle.prefer_native) return null;
    const found = i.model.idle_motion;
    const motion = i.model.motions?.find(item => item.id === (typeof found === 'string' ? found : found?.id)) ||
      (!Object.hasOwn(i.model, 'idle_motion') && i.model.motions?.find(item => /^(idle|待机)(?:\d+)?$/i.test(item.group || '') || /^(idle|待机)(?:\d+)?$/i.test(item.name || '')));
    return motion ? {motion: motion.id, expression: null, loop: true, priority: 1, sound: false, fade_in: .5, fade_out: .5} : null;
  }
  function idleKey(i) { return JSON.stringify([i.config.idle, idleSelection(i)]); }
  function syncIdleEffects(i) {
    i.runtime.setIdleActive?.(!i.previewMotion && i.motionRole !== 'idle');
  }
  async function resumeIdle(i = current) {
    if (!i || i !== current || i.released || i.previewMotion || i.idlePending || i.motionPendingPriority || !i.config.idle.enabled || i.runtime.isMotionPlaying?.() || performance.now() < (i.idleRetryAt || 0)) return false;
    const selection = idleSelection(i), key = idleKey(i);
    syncIdleEffects(i);
    if (!selection || !selection.motion && !selection.expression || i.idleAttemptedKey === key) return false;
    i.idleAttemptedKey = key; i.idlePending = true;
    try {
      const played = await playSelection({...selection, priority: 1}, {force: false, role: 'idle', expectedIdleKey: key});
      if (!played && i === current && !i.previewMotion && !i.runtime.isMotionPlaying?.() && i.config.idle.enabled && selection.motion && i.model.motions?.some(item => item.id === selection.motion)) {
        // The SDK clears a stopped high-priority motion on its next update.
        // Retry after that frame instead of reserving a stale priority forever.
        i.idleAttemptedKey = null; i.idleRetryAt = performance.now() + 100;
      }
      return played;
    } catch (error) { if (i === current && !i.released) label(message(error)); return false; }
    finally { i.idlePending = false; if (i === current && !i.released) { syncIdleEffects(i); changed(); } }
  }
  function render(i, time) {
    i.frame = 0; if (i.released || document.hidden || i.runtime.gl.isContextLost()) return;
    if (time - i.lastFrame < 1000 / 30) { schedule(i); return; }
    const dt = Math.min(.1, Math.max(0, (time - i.lastFrame) / 1000)); i.lastFrame = time;
    try {
      i.mouth += (i.targetMouth - i.mouth) * .55;
      i.runtime.resetParameters();
      i.runtime.update(dt, () => {
        i.runtime.updateEyeBlink?.(dt);
        if (i.state === 'speaking' || i.targetMouth > 0 || i.mouth > .002) i.runtime.setLipSync?.(i.mouth);
      });
      i.runtime.render(i.matrix); i.canvas.dataset.avatarFrames = String(++i.rendered);
      if (i.playedMotion && !i.runtime.isMotionPlaying?.()) {
        i.playedMotion = false;
        const role = i.motionRole; i.motionRole = null;
        if (role === 'preview') { clearTimeout(i.previewTimer); i.previewing = false; i.previewMotion = false; i.runtime.clearExpression?.(); }
        if (role !== 'idle') i.idleAttemptedKey = null;
        syncIdleEffects(i); changed();
      }
      if (!i.runtime.isMotionPlaying?.() && !i.previewMotion) void resumeIdle(i);
    } catch (error) { label(message(error)); release(i); changed(); return; }
    schedule(i);
  }
  function bind(i) {
    const c = i.canvas, cancel = () => { i.pointer = null; };
    i.listeners = {
      pointerdown(event) {
        if (!event.isPrimary || event.button !== 0) return; const rect = c.getBoundingClientRect();
        i.pointer = {id: event.pointerId, x: event.clientX, y: event.clientY, start: performance.now(), region: hitTest(event.clientX, event.clientY),
          point: normalizedPoint(i, event.clientX, event.clientY), transform: {...i.config.transform}, width: rect.width, height: rect.height};
        if (marking || moving || event.shiftKey) { c.setPointerCapture(event.pointerId); event.preventDefault(); }
      },
      pointermove(event) {
        const down = i.pointer;
        if (down && (moving || event.shiftKey) && !marking) setTransform({x: down.transform.x + (event.clientX - down.x) / down.width * 2, y: down.transform.y - (event.clientY - down.y) / down.height * 2});
        const region = interactionEnabled && !marking && !moving ? hitTest(event.clientX, event.clientY) : null;
        c.dataset.avatarTouchRegion = region || ''; c.title = marking ? '拖出触摸区域' : moving ? '拖动模型' : region ? TOUCH[region] : '';
      },
      pointerup(event) {
        const down = i.pointer; cancel(); if (!down || down.id !== event.pointerId) return;
        if (marking) {
          const end = normalizedPoint(i, event.clientX, event.clientY), start = down.point;
          if (end && start && Math.abs(start.x - end.x) > .005 && Math.abs(start.y - end.y) > .005) {
            const region = {event: marking, x: Math.min(start.x, end.x), y: Math.min(start.y, end.y), width: Math.abs(start.x - end.x), height: Math.abs(start.y - end.y), enabled: true};
            i.config.touch_regions.push(region); marking = null; c.classList.remove('avatar-marking');
            c.dispatchEvent(new CustomEvent('amadeus:avatar-region', {bubbles: true, detail: clone(region)})); changed();
          }
          return;
        }
        if (moving || event.shiftKey) { changed(); return; }
        if (interactionEnabled && down.region && performance.now() - down.start < 750 && Math.hypot(event.clientX - down.x, event.clientY - down.y) < 9 && performance.now() - i.lastTouch > 1000) {
          i.lastTouch = performance.now(); c.dispatchEvent(new CustomEvent('amadeus:touch', {bubbles: true, detail: {region: down.region}}));
        }
      },
      pointercancel: cancel,
      pointerleave() { if (!i.pointer || !c.hasPointerCapture(i.pointer.id)) cancel(); delete c.dataset.avatarTouchRegion; },
      wheel(event) { if (!moving && !event.shiftKey) return; event.preventDefault(); setTransform({scale: i.config.transform.scale * Math.exp(-event.deltaY * .001)}); changed(); },
      webglcontextlost(event) { event.preventDefault(); cancelAnimationFrame(i.frame); i.frame = 0; c.dataset.avatarReady = 'false'; label('显卡上下文已丢失，等待恢复…'); changed(); },
      webglcontextrestored() { if (current === i) void selectModel(i.model.id, {config: i.config, force: true}); },
    };
    for (const [event, listener] of Object.entries(i.listeners)) c.addEventListener(event, listener, event === 'wheel' ? {passive: false} : undefined);
    i.onVisibility = () => { if (document.hidden) { cancelAnimationFrame(i.frame); i.frame = 0; } else schedule(i); };
    i.onResize = () => { resize(i); schedule(i); };
    document.addEventListener('visibilitychange', i.onVisibility); window.addEventListener('resize', i.onResize);
    i.observer = new ResizeObserver(i.onResize); i.observer.observe(c);
  }
  async function loadCandidate(model, config, signal, baseCanvas) {
    const canvas = baseCanvas.cloneNode(false); canvas.removeAttribute('id'); canvas.width = baseCanvas.width || 600; canvas.height = baseCanvas.height || 960;
    const adapter = model.format === 'cubism2' ? window.AmadeusCubism2Runtime : window.AmadeusCubismRuntime;
    if (!adapter) throw new Error('avatar_runtime_unavailable');
    const i = {canvas, model, config: defaults(model, config), state: 'idle', expression: 'neutral', frame: 0, rendered: 0, lastFrame: 0,
      targetMouth: 0, mouth: 0, lastTouch: -Infinity, released: false, matrix: new Float32Array(16), abort: new AbortController(), runtime: null};
    const abort = () => i.abort.abort(); signal.addEventListener('abort', abort, {once: true});
    try {
      i.runtime = await adapter.load({canvas, modelUrl: model.model_url, signal: i.abort.signal, fetchAsset: resourceFetch, catalog: model, settings: i.config});
      signal.throwIfAborted(); i.runtime.configure?.(i.config); resize(i, baseCanvas.getBoundingClientRect()); i.runtime.update(0); i.runtime.render(i.matrix); return i;
    } catch (error) { release(i); throw error; }
    finally { signal.removeEventListener('abort', abort); }
  }
  function install(i, baseCanvas) {
    i.canvas.id = 'avatar-canvas'; i.canvas.setAttribute('aria-label', `${i.model.name} Live2D 模型`);
    Object.assign(i.canvas.dataset, {avatarRuntime: i.model.format, avatarReady: 'true', avatarInteractive: String(interactionEnabled), avatarExpression: 'neutral', avatarAnimationStatus: 'native', modelId: i.model.id});
    baseCanvas.replaceWith(i.canvas); current = i; host.canvas = i.canvas;
    const oldContext = baseCanvas.getContext('webgl');
    if (oldContext && oldContext !== i.runtime.gl) oldContext.getExtension('WEBGL_lose_context')?.loseContext();
    host.settings.selected_model = i.model.id; host.settings.models[i.model.id] = clone(i.config);
    host.canvas.parentElement?.querySelector('.avatar-effects')?.setAttribute('hidden', '');
    const credit = document.querySelector('.avatar-credit');
    if (credit) {
      credit.replaceChildren();
      if (i.model.id === 'builtin-kurisu-neutral' || i.model.id === 'builtin-kurisu-original') {
        const source = document.createElement('a'); source.target = '_blank'; source.rel = 'noopener noreferrer';
        source.href = i.model.format === 'cubism2' ? '/assets/kurisu/SOURCE.md' : '/assets/kurisu-full/SOURCE.md';
        source.textContent = i.model.format === 'cubism2' ? '来源：yyxcnasd/amadeus-for-dsh · 角色：MAGES. / Nitroplus' : '模型：DSUV / ELVELT · 移植：JulienQ1';
        credit.append(source);
      } else credit.textContent = i.model.name + ' · 作者署名及原始文件保留于模型目录';
    }
    bind(i); resize(i); label(`${i.model.name} · ${LABELS[i.state]}`); schedule(i); changed(); void resumeIdle(i);
  }
  function resourceEstimate(model, config, canvas) {
    const mode = config.rendering.antialias, rect = canvas.getBoundingClientRect(), ratio = Math.min(devicePixelRatio || 1, 2) * (mode === 'high' ? 2 : 1);
    const pixels = Math.min((rect.width || 300) * (rect.height || 480) * ratio ** 2, 8 * 1024 ** 2);
    return (model.capabilities?.texture_bytes_rgba || 0) * (mode === 'off' ? 1 : 4 / 3) + pixels * (mode === 'off' ? 8 : 24);
  }
  function playbackSnapshot(i) {
    if (!i) return null;
    return {state: i.state, expression: i.expression, expressionUntil: i.expressionUntil || 0,
      targetMouth: i.targetMouth, mouth: i.mouth, preview: i.previewing ? i.previewSelection : null};
  }
  function restorePlayback(snapshot) {
    if (!snapshot || !current) return;
    current.targetMouth = snapshot.targetMouth; current.mouth = snapshot.mouth;
    setState(snapshot.state);
    if (snapshot.expression !== 'neutral') {
      const remaining = snapshot.expressionUntil ? Math.max(0, snapshot.expressionUntil - performance.now()) : 0;
      if (!snapshot.expressionUntil || remaining > 0) setExpression(snapshot.expression, {duration: remaining});
    }
    if (snapshot.preview) void preview(snapshot.preview);
  }
  async function selectModel(id, {config, force = false} = {}) {
    const model = catalog.find(item => item.id === id);
    if (!host || !model) { label('所选模型不存在，请刷新模型目录。'); return false; }
    const nextConfig = defaults(model, config || host.settings.models[id] || {});
    if (current?.model.id === id && !force && !current.released && current.config.rendering.antialias === nextConfig.rendering.antialias) {
      generation++; pending?.abort(); pending = null; if (config) return configure(config); return true;
    }
    const request = ++generation; pending?.abort(); const controller = new AbortController(); pending = controller;
    const old = current, baseCanvas = old?.canvas || host.canvas, oldConfig = old && clone(old.config), oldModel = old?.model;
    const sameModel = oldModel?.id === model.id;
    let snapshot = sameModel ? playbackSnapshot(old) : null;
    const budget = resourceEstimate(model, nextConfig, baseCanvas) + (old ? resourceEstimate(old.model, old.config, baseCanvas) : 0);
    const sequential = old && (budget > 384 * 1024 ** 2 || navigator.deviceMemory && navigator.deviceMemory < 4);
    if (sequential) {
      release(old); old.runtime.gl.getExtension('WEBGL_lose_context')?.loseContext(); current = null;
      label('正在释放旧模型显存并加载候选；失败时恢复旧模型…');
    }
    else label(`正在加载 ${model.name}…`);
    const timeout = setTimeout(() => controller.abort(), 120000);
    try {
      const candidate = await loadCandidate(model, nextConfig, controller.signal, baseCanvas);
      if (generation !== request) { release(candidate); return false; }
      if (sameModel && !old.released) snapshot = playbackSnapshot(old);
      release(old); install(candidate, baseCanvas); restorePlayback(snapshot); return true;
    } catch (error) {
      if (generation !== request) return false; const failure = message(error);
      if (sequential && oldModel) {
        const recovery = new AbortController(), recoveryTimeout = setTimeout(() => recovery.abort(), 120000);
        pending = recovery;
        try {
          const restored = await loadCandidate(oldModel, oldConfig, recovery.signal, baseCanvas);
          if (generation === request) { install(restored, baseCanvas); restorePlayback(snapshot); label(`${failure} 已恢复 ${oldModel.name}。`); } else release(restored);
        } catch (restoreError) { if (generation === request) label(`${failure} 恢复旧模型失败：${message(restoreError)}，可关闭角色后重试。`); }
        finally { clearTimeout(recoveryTimeout); if (pending === recovery) pending = null; }
      } else label(failure + (old && !old.released ? ' 当前模型已保留。' : ''));
      changed(); return false;
    } finally { clearTimeout(timeout); if (pending === controller) pending = null; }
  }
  async function playSelection(selection = {}, {force = true, role = 'event', expectedIdleKey, eventName} = {}) {
    const i = current; if (!i || i.released) return false;
    if (role === 'idle' && (i.previewMotion || !i.config.idle.enabled || expectedIdleKey !== idleKey(i))) return false;
    const motion = i.model.motions?.find(item => item.id === selection.motion), expression = i.model.expressions?.find(item => item.id === selection.expression);
    const options = {loop: selection.loop === true, priority: selection.priority || 2, force, fadeIn: selection.fade_in, fadeOut: selection.fade_out, sound: selection.sound === true};
    let played = false;
    if (motion) {
      if (!force && (i.motionPendingPriority || 0) >= options.priority) return false;
      const request = i.motionSequence = (i.motionSequence || 0) + 1;
      i.motionPendingPriority = options.priority; i.motionPendingEvent = eventName || role;
      try { played = await i.runtime.playMotion(motion.group, motion.index, options); }
      finally { if (i.motionSequence === request) { i.motionPendingPriority = 0; i.motionPendingEvent = null; } }
      if (i !== current || i.released) return false;
      if (played && role === 'idle' && (!i.config.idle.enabled || expectedIdleKey !== idleKey(i) || i.previewMotion)) { i.runtime.stopMotions?.(); return false; }
      if (played) { i.playedMotion = true; i.motionRole = role; i.motionEvent = eventName || role; if (role !== 'idle') i.idleAttemptedKey = null; }
    }
    if (expression) played = (await i.runtime.playExpression(expression.name, options)) || played;
    syncIdleEffects(i);
    return played;
  }
  async function playEvent(event, options = {}) {
    const i = current, mapping = i?.config.mappings[event];
    if (event === 'idle') return resumeIdle(i);
    if (!i || i.released || !mapping || !mapping.motion && !mapping.expression) return false;
    try { const result = await playSelection(mapping, {force: false, ...options, eventName: event}); if (result) i.returnToState = event !== i.state; changed(); return result; }
    catch (error) { label(message(error)); changed(); return false; }
  }
  function setState(state) {
    const i = current; if (!i || i.released || !STATES.has(state)) return;
    const previous = i.state; i.state = state; if (state !== 'speaking') i.targetMouth = 0;
    if (previous !== state && (i.motionRole === 'event' && i.motionEvent === previous || i.motionPendingEvent === previous)) {
      i.runtime.stopMotions?.(); i.motionSequence = (i.motionSequence || 0) + 1; i.motionPendingPriority = 0; i.motionPendingEvent = null;
      i.playedMotion = false; i.motionRole = null; i.motionEvent = null; i.idleAttemptedKey = null;
    }
    i.runtime.setSoundMuted?.(state === 'speaking');
    label(`${i.model.name} · ${LABELS[state]}`); if (previous !== state && !i.previewing) void playEvent(state, {force: false});
    if (state === 'idle') void resumeIdle(i); schedule(i);
  }
  function setSpeaking(level) { if (current && !current.released) { current.targetMouth = clamp(level, 0, 1); schedule(current); } }
  function setExpression(expression, {duration = 7000} = {}) {
    const i = current; if (!i || i.released || !EXPRESSIONS.has(expression)) return false;
    clearTimeout(i.expressionTimer); i.expression = expression; i.canvas.dataset.avatarExpression = expression;
    i.expressionUntil = expression !== 'neutral' && duration > 0 ? performance.now() + Math.min(60000, duration) : 0;
    if (expression === 'neutral') {
      clearTimeout(i.previewTimer); i.previewing = false; i.previewMotion = false;
      i.runtime.clearExpression?.();
      if (i.motionRole !== 'idle' || i.motionPendingPriority) {
        i.runtime.stopMotions?.(); i.motionSequence = (i.motionSequence || 0) + 1; i.motionPendingPriority = 0;
        i.playedMotion = false; i.motionRole = null; i.idleAttemptedKey = null;
      }
      void resumeIdle(i);
    } else void playEvent(expression);
    if (expression !== 'neutral' && duration > 0) i.expressionTimer = setTimeout(() => { if (current === i) setExpression('neutral', {duration: 0}); }, Math.min(60000, duration));
    schedule(i); changed(); return true;
  }
  function setInteractionEnabled(enabled) { interactionEnabled = enabled === true; if (current) current.canvas.dataset.avatarInteractive = String(interactionEnabled); }
  function configure(config) {
    const i = current; if (!i || i.released) return false;
    const next = defaults(i.model, config);
    if (next.rendering.antialias !== i.config.rendering.antialias) return selectModel(i.model.id, {config: next, force: true});
    const previousIdle = idleKey(i); i.config = next;
    if (previousIdle !== idleKey(i)) {
      i.idleAttemptedKey = null;
      if (i.motionRole === 'idle') { i.runtime.stopMotions?.(); i.motionRole = null; i.playedMotion = false; }
    }
    i.runtime.configure?.(i.config); syncIdleEffects(i); resize(i); schedule(i); changed(); void resumeIdle(i);
    return true;
  }
  function setTransform(transform) {
    if (!current || current.released) return; Object.assign(current.config.transform, transform);
    const t = current.config.transform; t.x = clamp(t.x, -2, 2); t.y = clamp(t.y, -2, 2); t.scale = clamp(t.scale, .2, 4); resize(current); schedule(current);
  }
  async function preview(selection) {
    if (!current) return false;
    const i = current; clearTimeout(i.previewTimer); i.previewMotion = Boolean(selection.motion); i.previewSelection = clone(selection);
    if (i.previewMotion) { i.runtime.stopMotions?.(); i.playedMotion = false; i.motionRole = null; }
    i.runtime.clearExpression?.(); i.previewing = true; syncIdleEffects(i);
    try {
      const result = await playSelection(selection, {force: true, role: 'preview'});
      if (!result) stopPreview();
      else if (!selection.motion) i.previewTimer = setTimeout(() => { if (current === i) stopPreview(); }, 7000);
      changed(); return result;
    } catch (error) { stopPreview(); label(message(error)); throw error; }
  }
  function stopPreview() {
    if (!current) return; const i = current; clearTimeout(i.previewTimer);
    if (i.motionRole !== 'idle' || i.motionPendingPriority) {
      i.runtime.stopMotions?.(); i.motionSequence = (i.motionSequence || 0) + 1; i.motionPendingPriority = 0;
      i.playedMotion = false; i.motionRole = null;
    }
    i.runtime.clearExpression?.(); i.previewing = false; i.previewMotion = false; i.previewSelection = null; i.idleAttemptedKey = null;
    syncIdleEffects(i); void resumeIdle(i); changed();
  }
  function getInfo() {
    return {ready: Boolean(current && !current.released && current.canvas.dataset.avatarReady === 'true'), model: current?.model || null,
      settings: current ? clone(current.config) : null, diagnostics: current?.runtime?.diagnostics || null, state: current?.state || 'idle', expression: current?.expression || 'neutral',
      rendering: current ? {...current.rendering, context: current.runtime.diagnostics?.rendering || null} : null,
      idle: current ? {enabled: current.config.idle.enabled, mode: current.previewing ? 'preview' : current.motionRole === 'idle' ? 'native' : current.config.idle.enabled ? 'effects' : 'off',
        selection: idleSelection(current), pending: Boolean(current.idlePending), motion_role: current.motionRole || null} : null};
  }
  async function init({canvas, status, fetchAsset, catalog: models, settings} = {}) {
    destroy(); if (!(canvas instanceof HTMLCanvasElement)) return false; resourceFetch = fetchAsset || window.fetch.bind(window);
    host = {canvas, status, settings: {enabled: true, selected_model: null, models: {}, ...settings}}; if (models) catalog = models;
    if (!models) {
      try { const response = await resourceFetch('/api/live2d/catalog'); if (!response.ok) throw new Error(`catalog_http_${response.status}`);
        const data = await response.json(); catalog = data.models; host.settings = {enabled: true, models: {}, ...data.settings};
      } catch (error) { label(message(error)); return false; }
    }
    if (host.settings.enabled === false) { label('Live2D 展示已关闭，可在记忆与设置中启用。'); return true; }
    return selectModel(host.settings.selected_model || catalog.find(item => item.format === 'cubism3' && item.source === 'builtin')?.id || catalog[0]?.id);
  }
  window.AmadeusAvatar = Object.freeze({init, destroy, selectModel, setState, setSpeaking, setExpression, setInteractionEnabled, hitTest,
    setRendering: mode => {
      if (!current || !['off', 'standard', 'high'].includes(mode)) return Promise.resolve(false);
      const next = clone(current.config); next.rendering.antialias = mode;
      return selectModel(current.model.id, {config: next, force: mode !== current.config.rendering.antialias});
    },
    configure, preview, stopPreview, playEvent, setTransform, getInfo, getRuntime: () => current?.runtime || null,
    getSettings: () => current ? clone(current.config) : null, setCatalog: models => { catalog = models || []; },
    markTouchRegion: event => { marking = TOUCH[event] ? event : null; current?.canvas.classList.toggle('avatar-marking', Boolean(marking)); },
    setMoveMode: enabled => { moving = enabled === true; current?.canvas.classList.toggle('avatar-moving', moving); }, cancelLoad: () => pending?.abort()});
  window.addEventListener('pagehide', destroy);
})();
