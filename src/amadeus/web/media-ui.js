'use strict';
// All uploaded media stays attached to an authenticated, explicit session.
window.AmadeusMedia = (() => {
  const el = id => document.getElementById(id);
  const preference = 'amadeus.autoSpeech';
  const recognitionPreference = 'amadeus.recognitionLanguage';
  const simplifiedPreference = 'amadeus.transcriptionSimplified';
  let hooks, pending = [], inputBusy = false, chatBusy = false, callBusy = false, recorder = null, microphone = null;
  let recordingTimer = null, recordingStarted = 0, recordingChunks = [], recordingBytes = 0;
  let voiceController = null, voiceEpoch = 0, source = null, audioContext = null, analyser = null, animation = 0;
  let asrController = null, status = {}, lastReply = null, recordingCancelled = false, autoPreference = true;
  let pcmPlayback = null, voiceMetrics = null, voiceBaseStatus = '', deferredReply = null;
  let statusTimer = null, statusController = null, statusEpoch = 0, disposed = false;
  let activeSpeechReport = null;
  const audioLimit = 10 * 1024 * 1024;

  function inputStatus(text = '') { el('input-media-status').textContent = text; el('input-media-status').hidden = !text; }
  function deviceLabel() { return status.tts?.device_name || status.tts?.device || ''; }
  function languageLabel() { return status.tts?.language_label || '日语'; }
  function voiceReadyLabel() {
    if (status.tts?.warmup_error) return 'GPU 预热失败，请点击“刷新语音状态”重试；文字对话可继续。';
    if (!status.tts?.ready) return '角色语音尚未就绪，可先使用文字对话';
    if (status.tts?.warming) return `${deviceLabel() || '语音引擎'} 预热中，文字对话可继续…`;
    if (status.tts?.streaming && status.tts?.warmed === false) return `${languageLabel()}模型可用，但尚未预热；首次播放可能较慢。`;
    return `${languageLabel()}角色声线已就绪${deviceLabel() ? ` · ${deviceLabel()}` : ''}`;
  }
  function hasAudio() { return Boolean(source || pcmPlayback?.nodes.size); }
  function speechStatus(text) {
    voiceBaseStatus = text;
    const timing = voiceMetrics?.first_audio_ms == null ? '' : ` · 首音 TTS ${(voiceMetrics.tts_ms / 1000).toFixed(2)} 秒 / 总计 ${(voiceMetrics.total_ms / 1000).toFixed(2)} 秒`;
    el('speech-status').textContent = text + timing;
  }
  function updateSpeechDiagnostics() {
    el('speech-diagnostics').textContent = JSON.stringify({...status, ...(voiceMetrics?.first_audio_ms != null ? {client_playback: voiceMetrics} : {})}, null, 2);
  }
  function observeAudio(energy, epoch) {
    if (epoch !== voiceEpoch || !voiceMetrics || voiceMetrics.first_audio_ms != null || energy < 0.003) return;
    const now = performance.now();
    voiceMetrics.first_audio_ms = now;
    voiceMetrics.tts_ms = Math.max(0, now - voiceMetrics.request_started_ms);
    voiceMetrics.total_ms = Math.max(0, now - voiceMetrics.started_ms);
    voiceMetrics.after_translation_ms = Math.max(0, now - voiceMetrics.translation_ready_ms);
    voiceMetrics.measurement = 'WebAudio analyser first non-silent playback frame; not network arrival';
    el('speech-status').dataset.firstAudioMs = String(voiceMetrics.tts_ms);
    el('speech-status').dataset.totalAudioMs = String(voiceMetrics.total_ms);
    updateSpeechDiagnostics(); speechStatus(voiceBaseStatus);
  }
  function avatarState() {
    window.AmadeusAvatar?.setState(recorder ? 'listening' : hasAudio() ? 'speaking' : chatBusy ? 'thinking' : 'idle');
  }
  function controls() {
    const locked = inputBusy || chatBusy || callBusy;
    for (const id of ['attach-file', 'attach-audio', 'media-file', 'audio-file', 'recognition-language', 'transcription-simplified']) el(id).disabled = locked;
    el('record-voice').disabled = chatBusy || callBusy || (inputBusy && !recorder) || !status.asr?.ready;
    el('attach-audio').disabled = locked || !status.asr?.ready;
    const record = el('record-voice');
    const recordLabel = recorder ? '结束录音' : '语音输入';
    record.title = recordLabel;
    record.setAttribute('aria-label', recordLabel);
    record.setAttribute('aria-pressed', String(Boolean(recorder)));
    el('auto-speech').disabled = callBusy || !status.tts?.ready;
    el('replay-speech').disabled = callBusy || !lastReply || !status.tts?.ready || Boolean(status.tts?.warming || status.tts?.warmup_error);
    el('stop-speech').disabled = callBusy || (!voiceController && !hasAudio() && !deferredReply);
    el('attachments').querySelectorAll('button').forEach(button => { button.disabled = locked; });
    avatarState();
  }
  function setInputBusy(value) { inputBusy = value; controls(); hooks?.onBusyChange(); }
  function report(error, target = 'input') {
    const text = error?.name === 'AbortError' ? '已停止。' : (error?.message || '本次操作未完成。');
    if (target === 'speech') speechStatus(text); else inputStatus(text);
  }
  async function refreshStatus() {
    clearTimeout(statusTimer); statusController?.abort();
    const controller = new AbortController(), epoch = ++statusEpoch;
    statusController = controller;
    try {
      const result = await (await hooks.api('/api/speech/status', {signal: controller.signal})).json();
      if (disposed || epoch !== statusEpoch) return;
      status = result;
      el('voice-label').textContent = [status.tts?.voice_label || '角色语音模型尚未配置', deviceLabel(), status.tts?.engine].filter(Boolean).join(' · ');
      el('auto-speech-label').textContent = `${languageLabel()}语音`;
      updateSpeechDiagnostics();
      el('auto-speech').checked = autoPreference;
      if (!voiceController && !hasAudio()) speechStatus(voiceReadyLabel());
      if (status.tts?.warming) statusTimer = setTimeout(() => void refreshStatus(), document.hidden ? 5000 : 1000);
      else if (deferredReply && status.tts?.ready && autoPreference) {
        const reply = deferredReply; deferredReply = null;
        if (hooks.getSession() === reply.session_id) void speak(reply);
      }
    } catch (error) {
      if (error?.name !== 'AbortError' && epoch === statusEpoch) { status = {}; report(error, 'speech'); }
    } finally { if (epoch === statusEpoch) { statusController = null; controls(); } }
  }
  async function refreshSpeechFromClick() {
    const button = el('refresh-speech');
    if (button.disabled) return;
    button.disabled = true;
    try {
      if (status.tts?.warmup_error || (status.tts?.ready && status.tts?.streaming && status.tts?.warmed === false && !status.tts?.warming)) {
        clearTimeout(statusTimer); statusController?.abort(); statusEpoch++;
        speechStatus('正在请求重新预热 GPU…');
        await hooks.api('/api/speech/warmup', {method: 'POST'});
      }
      await refreshStatus();
    } catch (error) { report(error, 'speech'); }
    finally { button.disabled = false; }
  }
  function releasePending() { for (const item of pending) if (item.preview) URL.revokeObjectURL(item.preview); pending = []; renderPending(); }
  function renderPending() {
    el('attachments').replaceChildren();
    for (const item of pending) {
      const chip = document.createElement('div'); chip.className = 'attachment-chip';
      if (item.preview) { const img = document.createElement('img'); img.src = item.preview; img.alt = item.filename; chip.append(img); }
      const name = document.createElement('span'); name.className = 'attachment-name'; name.textContent = item.filename;
      const remove = document.createElement('button'); remove.type = 'button'; remove.textContent = '×'; remove.setAttribute('aria-label', `移除附件 ${item.filename}`);
      remove.onclick = async () => {
        if (inputBusy || chatBusy) return;
        setInputBusy(true);
        try {
          await hooks.api(`/api/media/${encodeURIComponent(item.attachment_id)}?session_id=${encodeURIComponent(item.session_id)}`, {method: 'DELETE'});
          if (item.preview) URL.revokeObjectURL(item.preview);
          pending = pending.filter(entry => entry !== item); renderPending();
        } catch (error) { report(error); } finally { setInputBusy(false); }
      };
      chip.append(name, remove); el('attachments').append(chip);
    }
    controls();
  }
  function uploadMime(file) {
    const extension = file.name.split('.').pop().toLowerCase();
    return ({png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp', pdf: 'application/pdf', txt: 'text/plain', md: 'text/markdown'})[extension];
  }
  async function addFiles(files) {
    if (inputBusy || chatBusy || callBusy || !files.length) return;
    if (pending.length + files.length > 8) { inputStatus('每次最多附加 8 个文件，其中图片和文档分别最多 4 个。'); return; }
    let uploaded = 0;
    try {
      const sid = await hooks.ensureSession();
      setInputBusy(true);
      for (const file of files) {
        const mime = uploadMime(file);
        if (!mime) throw new Error('支持 PNG、JPEG、WebP 图片及 PDF、TXT、Markdown 文档。');
        if (file.size > (mime.startsWith('image/') ? 10 : 20) * 1024 * 1024) throw new Error('图片上限 10 MB，文档上限 20 MB。');
        inputStatus(`正在校验附件：${file.name}`);
        const response = await hooks.api(`/api/media?session_id=${encodeURIComponent(sid)}&filename=${encodeURIComponent(file.name)}`, {method: 'POST', headers: {'Content-Type': mime}, body: file});
        const item = await response.json();
        if (hooks.getSession() !== sid) throw new Error('会话已改变，请在当前会话重新添加附件。');
        pending.push({...item, session_id: sid, preview: mime.startsWith('image/') ? URL.createObjectURL(file) : null});
        uploaded += 1;
        renderPending();
      }
      inputStatus('附件已就绪。可补充问题后发送，也可只发送附件。');
    } catch (error) { report(error); } finally { setInputBusy(false); el('media-file').value = ''; }
    return uploaded;
  }
  function transcriptionPath(sessionId) {
    const params = new URLSearchParams({session_id: sessionId, language: el('recognition-language').value});
    if (el('transcription-simplified').checked) params.set('chinese_script', 'simplified');
    return '/api/speech/transcribe?' + params;
  }
  async function transcribe(file, sid = null) {
    if (!status.asr?.ready) { inputStatus('本地语音识别模型尚未就绪。'); return; }
    if (!file.size || file.size > audioLimit) { inputStatus('录音必须在 10 MB 以内，时长不超过 120 秒。'); return; }
    try {
      sid = sid || await hooks.ensureSession();
      setInputBusy(true); inputStatus('正在本地转写录音，首次加载模型可能稍慢…');
      const controller = new AbortController(); asrController = controller;
      const audioMime = ({wav: 'audio/wav', webm: 'audio/webm', ogg: 'audio/ogg', mp4: 'audio/mp4', m4a: 'audio/mp4', mp3: 'audio/mpeg', flac: 'audio/flac'})[(file.name || '').split('.').pop().toLowerCase()] || file.type || 'application/octet-stream';
      const response = await hooks.api(transcriptionPath(sid), {method: 'POST', headers: {'Content-Type': audioMime}, body: file, signal: controller.signal});
      const result = await response.json();
      if (hooks.getSession() !== sid) throw new Error('会话已改变，未将录音内容填入其他会话。');
      if (!result.text?.trim()) throw new Error('没有识别到清晰语音，请重新录制。');
      el('message').value = (el('message').value + (el('message').value ? '\n' : '') + result.text).slice(0, 16000);
      el('message').focus(); inputStatus('已转成文字。请检查识别结果，再点击发送。');
    } catch (error) { report(error); } finally { asrController = null; setInputBusy(false); el('audio-file').value = ''; }
  }
  function releaseMicrophone() { microphone?.getTracks().forEach(track => track.stop()); microphone = null; clearInterval(recordingTimer); recordingTimer = null; }
  function stopRecording(cancel = false) {
    recordingCancelled = cancel;
    if (recorder?.state !== 'inactive') recorder?.stop();
    releaseMicrophone();
  }
  async function record() {
    if (recorder) { stopRecording(); return; }
    if (inputBusy || chatBusy || callBusy) return;
    try {
      if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) throw new Error('此浏览器不支持录音，请使用本机 Edge/Chrome 或导入录音文件。');
      const sid = await hooks.ensureSession(); stopSpeech(); setInputBusy(true);
      microphone = await navigator.mediaDevices.getUserMedia({audio: true, video: false});
      const mime = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus'].find(type => MediaRecorder.isTypeSupported(type));
      recorder = new MediaRecorder(microphone, mime ? {mimeType: mime} : {});
      recordingChunks = []; recordingBytes = 0; recordingCancelled = false; recordingStarted = Date.now();
      const current = recorder;
      current.ondataavailable = event => {
        if (event.data.size) { recordingChunks.push(event.data); recordingBytes += event.data.size; }
        if (recordingBytes > audioLimit) { stopRecording(true); inputStatus('录音超过 10 MB，请缩短录音。'); }
      };
      current.onerror = () => { stopRecording(true); inputStatus('录音设备出现错误，请检查麦克风权限。'); };
      current.onstop = async () => {
        const blob = new Blob(recordingChunks, {type: current.mimeType || 'audio/webm'});
        recorder = null; recordingChunks = []; releaseMicrophone();
        try { if (!recordingCancelled) await transcribe(blob, sid); } finally { setInputBusy(false); }
      };
      current.start(500); controls();
      inputStatus('正在录音，点击“结束录音”开始转写。');
      recordingTimer = setInterval(() => {
        const seconds = Math.floor((Date.now() - recordingStarted) / 1000);
        inputStatus(`正在录音 ${seconds} / 120 秒，点击“结束录音”转写。`);
        if (seconds >= 120) stopRecording();
      }, 500);
    } catch (error) {
      recorder = null; releaseMicrophone(); setInputBusy(false);
      if (error.name === 'NotAllowedError') inputStatus('请允许 Amadeus 使用麦克风，然后重试。');
      else if (error.name === 'NotReadableError' || error.name === 'NotFoundError') {
        inputStatus('无法打开麦克风。请检查系统麦克风开关，并结束其他正在录音的操作后重试。');
      } else report(error);
    }
  }
  async function primeAudio() {
    const Audio = window.AudioContext || window.webkitAudioContext;
    if (!Audio) return;
    if (!audioContext) audioContext = new Audio();
    if (audioContext.state === 'suspended') await audioContext.resume();
  }
  function finishSpeechReport(batch, outcome, errorCode = null) {
    if (!batch || batch.terminal || !batch.speech_id) return;
    batch.terminal = true;
    if (activeSpeechReport === batch) activeSpeechReport = null;
    const payload = {session_id: batch.session_id, speech_id: batch.speech_id,
      segment_index: batch.segment_index, segment_count: batch.segment_count, status: outcome};
    if (errorCode) payload.error_code = errorCode;
    // Playback observation has its own request lifetime. Aborting generation
    // must not also abort the one terminal observation for that generation.
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 5000);
    try {
      void Promise.resolve(hooks.api('/api/speech/playback-events', {method: 'POST',
        body: JSON.stringify(payload), signal: controller.signal, keepalive: true}))
        .catch(() => {}).finally(() => clearTimeout(timeout));
    } catch (_) { clearTimeout(timeout); }
  }
  function stopSpeech() {
    const wasActive = Boolean(voiceController || hasAudio() || deferredReply);
    finishSpeechReport(activeSpeechReport, 'cancelled', 'client_cancelled');
    voiceEpoch++; voiceController?.abort(); voiceController = null;
    deferredReply = null;
    if (source) { try { source.stop(); } catch (_) {} source.disconnect(); source = null; }
    releasePCM(pcmPlayback);
    analyser?.disconnect(); analyser = null; cancelAnimationFrame(animation); animation = 0;
    window.AmadeusAvatar?.setSpeaking(0); if (wasActive) speechStatus('已停止语音'); controls();
  }
  function releasePCM(player) {
    if (!player) return;
    player.stopped = true;
    for (const entry of [...player.nodes]) {
      entry.node.onended = null;
      try { entry.node.stop(); } catch (_) {}
      entry.node.disconnect(); entry.resolve();
    }
    player.nodes.clear(); player.meter.disconnect(); cancelAnimationFrame(player.frame);
    if (pcmPlayback === player) pcmPlayback = null;
  }
  function createPCM(epoch) {
    if (!audioContext || audioContext.state !== 'running') throw new Error('浏览器尚未允许播放，请点击“重播回答”启用声音。');
    const meter = audioContext.createAnalyser(); meter.fftSize = 256; meter.connect(audioContext.destination);
    const player = {epoch, meter, nodes: new Set(), nextTime: audioContext.currentTime, frame: 0, stopped: false};
    pcmPlayback = player;
    const samples = new Uint8Array(meter.fftSize);
    function animate() {
      if (player.stopped || epoch !== voiceEpoch) return;
      meter.getByteTimeDomainData(samples);
      const energy = Math.sqrt(samples.reduce((sum, n) => sum + ((n - 128) / 128) ** 2, 0) / samples.length);
      observeAudio(energy, epoch); window.AmadeusAvatar?.setSpeaking(Math.min(1, energy * 5));
      player.frame = requestAnimationFrame(animate);
    }
    animate();
    return player;
  }
  function queuePCM(player, packet) {
    if (player.stopped || player.epoch !== voiceEpoch) throw new DOMException('Stopped', 'AbortError');
    if (packet.sample_rate !== 24000 || typeof packet.audio !== 'string' || !packet.audio.length || packet.audio.length > 1400000) throw new Error('语音流格式不正确。');
    let binary;
    try { binary = atob(packet.audio); } catch (_) { throw new Error('语音流编码不正确。'); }
    if (!binary.length || binary.length % 2 || binary.length > 1024 * 1024) throw new Error('语音流分块超出限制。');
    const pcm = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) pcm[i] = binary.charCodeAt(i);
    const view = new DataView(pcm.buffer), buffer = audioContext.createBuffer(1, pcm.length / 2, 24000);
    const channel = buffer.getChannelData(0);
    for (let i = 0; i < channel.length; i++) channel[i] = view.getInt16(i * 2, true) / 32768;
    const node = audioContext.createBufferSource(); node.buffer = buffer; node.connect(player.meter);
    const entry = {node, resolve: null, finished: null};
    entry.finished = new Promise(resolve => { entry.resolve = resolve; });
    player.nodes.add(entry);
    node.onended = () => {
      node.disconnect(); player.nodes.delete(entry); entry.resolve();
      if (player.epoch === voiceEpoch && pcmPlayback === player) controls();
    };
    const start = Math.max(audioContext.currentTime + 0.02, player.nextTime);
    node.start(start); player.nextTime = start + buffer.duration; controls();
  }
  async function waitPCM(player, maxAhead = 0) {
    while (player.nodes.size && (maxAhead === 0 || player.nextTime - audioContext.currentTime > maxAhead)) {
      if (player.stopped || player.epoch !== voiceEpoch) throw new DOMException('Stopped', 'AbortError');
      await Promise.race([...player.nodes].map(entry => entry.finished));
    }
    if (player.stopped || player.epoch !== voiceEpoch) throw new DOMException('Stopped', 'AbortError');
  }
  async function receivePCM(reply, text, player, controller, progress, correlation = {}) {
    if (voiceMetrics.request_started_ms == null) voiceMetrics.request_started_ms = performance.now();
    const response = await hooks.api('/api/speech/stream', {method: 'POST', body: JSON.stringify({session_id: reply.session_id, text, ...correlation}), signal: controller.signal});
    if (!response.headers.get('content-type')?.toLowerCase().includes('application/x-ndjson') || !response.body) throw new Error('语音服务未返回 PCM 音频流。');
    const reader = response.body.getReader(), decoder = new TextDecoder('utf-8', {fatal: true});
    let pending = '', received = 0, sequence = 0, done = false;
    async function consume(line) {
      if (!line.trim()) return;
      if (done) throw new Error('语音流结束后仍有多余数据。');
      let event;
      try { event = JSON.parse(line); } catch (_) { throw new Error('语音流内容无法解析。'); }
      if (!event || typeof event !== 'object' || Array.isArray(event)) throw new Error('语音流内容格式不正确。');
      if (event.type === 'error') {
        if (event.code === 'speech_cancelled') throw new DOMException('语音生成已取消。', 'AbortError');
        throw new Error(typeof event.message === 'string' ? event.message.slice(0, 300) : '流式语音生成未完成。');
      }
      if (event.type === 'done') {
        if (event.cancelled === true) throw new DOMException('语音生成已取消。', 'AbortError');
        if (!sequence) throw new Error('语音服务没有生成可播放音频。');
        if (Number.isInteger(event.recovery_count) && event.recovery_count > 0 && event.recovery_count <= 48) {
          voiceMetrics.recovered_segments = (voiceMetrics.recovered_segments || 0) + 1;
          voiceMetrics.recovery_count = (voiceMetrics.recovery_count || 0) + event.recovery_count;
          updateSpeechDiagnostics();
        }
        done = true; return;
      }
      if (event.type !== 'audio' || event.sequence !== sequence) throw new Error('语音流分块顺序不正确。');
      await waitPCM(player, 12);
      queuePCM(player, event); sequence++;
      speechStatus(`正在朗读 ${progress}${deviceLabel() ? ` · ${deviceLabel()}` : ''}`);
    }
    try {
      while (true) {
        const {value, done: ended} = await reader.read();
        if (controller.signal.aborted || player.epoch !== voiceEpoch) throw new DOMException('Stopped', 'AbortError');
        if (ended) break;
        received += value.byteLength;
        if (received > 16 * 1024 * 1024) throw new Error('语音流超出大小限制。');
        pending += decoder.decode(value, {stream: true});
        if (pending.length > 1500000) throw new Error('语音流单行过大。');
        let boundary;
        while ((boundary = pending.indexOf('\n')) !== -1) {
          const line = pending.slice(0, boundary); pending = pending.slice(boundary + 1);
          await consume(line);
        }
      }
      pending += decoder.decode();
      if (pending.trim()) await consume(pending);
      if (!done) throw new Error('语音流意外中断，请重播回答。');
    } finally {
      await reader.cancel().catch(() => {}); reader.releaseLock();
    }
  }
  async function play(bytes, epoch) {
    await primeAudio();
    if (!audioContext || audioContext.state !== 'running') throw new Error('浏览器尚未允许播放，请点击“重播回答”启用声音。');
    const buffer = await audioContext.decodeAudioData(bytes);
    if (epoch !== voiceEpoch) return;
    const node = audioContext.createBufferSource(); node.buffer = buffer;
    const meter = audioContext.createAnalyser(); meter.fftSize = 256;
    node.connect(meter); meter.connect(audioContext.destination); source = node; analyser = meter;
    const samples = new Uint8Array(meter.fftSize);
    function animate() {
      if (epoch !== voiceEpoch || source !== node) return;
      meter.getByteTimeDomainData(samples);
      const energy = Math.sqrt(samples.reduce((sum, n) => sum + ((n - 128) / 128) ** 2, 0) / samples.length);
      observeAudio(energy, epoch);
      window.AmadeusAvatar?.setSpeaking(Math.min(1, energy * 5)); animation = requestAnimationFrame(animate);
    }
    controls(); animate();
    await new Promise(resolve => {
      node.onended = () => { node.disconnect(); meter.disconnect(); if (source === node) { source = null; analyser = null; cancelAnimationFrame(animation); window.AmadeusAvatar?.setSpeaking(0); } resolve(); };
      node.start();
    });
  }
  function speechEventQueue(response) {
    const events = [];
    let closed = false, failure = null, wake = null;
    const reader = response.body.getReader();
    const decoder = new TextDecoder('utf-8', {fatal: true});
    let pending = '';
    const notify = () => { if (wake) { const resume = wake; wake = null; resume(); } };
    const parse = line => {
      if (!line.trim()) return;
      if (events.length >= 1200) throw new Error('语音准备分段过多。');
      let event;
      try { event = JSON.parse(line); } catch (_) { throw new Error('语音准备流内容无法解析。'); }
      if (!event || typeof event !== 'object' || Array.isArray(event)) throw new Error('语音准备流内容格式不正确。');
      events.push(event); notify();
    };
    const task = (async () => {
      try {
        while (true) {
          const {value, done} = await reader.read();
          if (done) break;
          pending += decoder.decode(value, {stream: true});
          if (pending.length > 1500000) throw new Error('语音准备流单行过大。');
          let boundary;
          while ((boundary = pending.indexOf('\n')) !== -1) {
            const line = pending.slice(0, boundary); pending = pending.slice(boundary + 1);
            parse(line);
          }
        }
        pending += decoder.decode();
        if (pending.trim()) parse(pending);
      } catch (error) { failure = error; }
      finally { closed = true; notify(); }
    })();
    return {
      async next() {
        while (!events.length && !closed) await new Promise(resolve => { wake = resolve; });
        if (events.length) return events.shift();
        if (failure) throw failure;
        return null;
      },
      cancel() { reader.cancel().catch(() => {}); void task.catch(() => {}); },
    };
  }
  async function speak(reply) {
    if (!reply || !status.tts?.ready) return;
    if (status.tts?.warmup_error) { speechStatus(voiceReadyLabel()); return; }
    if (status.tts?.warming) { deferredReply = reply; speechStatus(voiceReadyLabel()); controls(); return; }
    stopSpeech(); const epoch = voiceEpoch; const controller = new AbortController(); voiceController = controller; controls();
    voiceMetrics = {started_ms: performance.now(), translation_ready_ms: null, request_started_ms: null, first_audio_ms: null, device: deviceLabel(), engine: status.tts?.engine || null};
    delete el('speech-status').dataset.firstAudioMs; delete el('speech-status').dataset.totalAudioMs;
    let player = null, batch = null, phase = 'prepare', currentSegment = 0, segmentCount = null, speechId = null, queue = null;
    let speechLanguage = languageLabel();
    try {
      await primeAudio(); speechStatus(`正在准备${speechLanguage}台词…`);
      const response = await hooks.api('/api/speech/prepare/stream', {method: 'POST',
        body: JSON.stringify({session_id: reply.session_id, text: reply.text}), signal: controller.signal});
      if (!response.headers.get('content-type')?.toLowerCase().includes('application/x-ndjson') || !response.body) throw new Error('语音准备服务未返回分段流。');
      queue = speechEventQueue(response);
      while (true) {
        const event = await queue.next();
        if (!event) break;
        if (event.type === 'meta') {
          if (typeof event.language_label === 'string' && event.language_label) speechLanguage = event.language_label.slice(0, 16);
          if (epoch !== voiceEpoch) return;
          if (status.tts?.streaming && !player) player = createPCM(epoch);
          speechStatus(`正在准备${speechLanguage}台词…`);
          continue;
        }
        if (event.type === 'segment') {
          if (epoch !== voiceEpoch || hooks.getSession() !== reply.session_id) {
            finishSpeechReport(batch, 'cancelled', 'client_cancelled'); return;
          }
          if (typeof event.text !== 'string' || !event.text.trim() || event.text.length > 600) throw new Error(`${speechLanguage}台词分段格式不正确。`);
          currentSegment += 1;
          if (voiceMetrics.translation_ready_ms == null) voiceMetrics.translation_ready_ms = performance.now();
          phase = 'stream';
          speechStatus(`${hasAudio() ? '正在朗读并合成下一段' : `正在合成${speechLanguage}语音`} ${currentSegment}…`);
          if (player) {
            // Translation keeps running in speechEventQueue while this segment
            // is synthesized, so playback starts after the first sentence.
            await receivePCM(reply, event.text, player, controller, `${currentSegment}`, {});
            continue;
          }
          if (voiceMetrics.request_started_ms == null) voiceMetrics.request_started_ms = performance.now();
          const audio = await hooks.api('/api/speech/synthesize', {method: 'POST',
            body: JSON.stringify({session_id: reply.session_id, text: event.text}), signal: controller.signal});
          const bytes = await audio.arrayBuffer();
          if (epoch !== voiceEpoch) return;
          speechStatus(`正在朗读 ${currentSegment}`);
          phase = 'playback';
          await play(bytes, epoch);
          continue;
        }
        if (event.type === 'done') {
          if (typeof event.speech_id === 'string' && event.speech_id.length > 0 && event.speech_id.length <= 128) speechId = event.speech_id;
          const count = Number.isInteger(event.segment_count) ? event.segment_count : currentSegment;
          if (count !== currentSegment || count < 1 || count > 600) throw new Error('语音准备分段计数不一致。');
          segmentCount = count;
          if (speechId) {
            batch = {epoch, session_id: reply.session_id, speech_id: speechId,
              segment_index: null, segment_count: count, terminal: false};
            activeSpeechReport = batch;
          }
          phase = 'playback';
          continue;
        }
        if (event.type === 'error') {
          throw new Error(typeof event.message === 'string' ? event.message.slice(0, 300) : `${speechLanguage}语音准备未完成。`);
        }
      }
      if (!currentSegment || !speechId) throw new Error(`${speechLanguage}语音准备未完成。`);
      if (player) await waitPCM(player);
      if (epoch === voiceEpoch) {
        finishSpeechReport(batch, 'completed');
        speechStatus(`${speechLanguage}朗读完成` + (voiceMetrics.recovered_segments ? ' · 已自动拆短恢复 ' + voiceMetrics.recovered_segments + ' 段' : ''));
      }
    } catch (error) {
      const cancelled = error?.name === 'AbortError' || controller.signal.aborted || epoch !== voiceEpoch;
      finishSpeechReport(batch, cancelled ? 'cancelled' : 'failed', cancelled ? 'client_cancelled' :
        phase === 'stream' ? 'client_stream_error' : 'client_playback_error');
      if (epoch === voiceEpoch) {
        controller.abort(); releasePCM(player);
        const location = currentSegment ? `第 ${currentSegment}${segmentCount ? ' / 共 ' + segmentCount : ''} 段：` : '';
        speechStatus(location + (cancelled ? '已停止语音。' : error?.message || '本次语音未完成。'));
      }
    } finally {
      queue?.cancel();
      finishSpeechReport(batch, 'cancelled', 'client_cancelled');
      releasePCM(player);
      if (epoch === voiceEpoch) { voiceController = null; window.AmadeusAvatar?.setSpeaking(0); controls(); }
    }
  }
  function reset() {
    stopSpeech(); asrController?.abort(); stopRecording(true); releasePending(); lastReply = null; inputStatus(); controls();
    voiceMetrics = null;
    delete el('speech-status').dataset.firstAudioMs; delete el('speech-status').dataset.totalAudioMs;
    updateSpeechDiagnostics(); speechStatus(voiceReadyLabel());
  }
  function setLatest(text, sid) { lastReply = text ? {text, session_id: sid} : null; controls(); }
  function onReply(text, sid) { setLatest(text, sid); if (el('auto-speech').checked && status.tts?.ready) void speak(lastReply); }
  async function speakCallReply(text, sid) {
    setLatest(text, sid);
    if (!status.tts?.ready || status.tts?.warming || status.tts?.warmup_error) throw new Error(voiceReadyLabel());
    await speak({text: text.slice(0, 6000), session_id: sid});
  }
  function init(options) {
    hooks = options; disposed = false;
    try { autoPreference = localStorage.getItem(preference) !== 'false'; } catch (_) {}
    el('auto-speech').checked = autoPreference;
    el('auto-speech').onchange = () => { autoPreference = el('auto-speech').checked; try { localStorage.setItem(preference, String(autoPreference)); } catch (_) {} if (!autoPreference) { stopSpeech(); speechStatus('已关闭自动语音'); } };
    const recognition = el('recognition-language');
    const simplified = el('transcription-simplified');
    try {
      const saved = localStorage.getItem(recognitionPreference);
      if ([...recognition.options].some(option => option.value === saved)) recognition.value = saved;
      simplified.checked = localStorage.getItem(simplifiedPreference) !== 'false';
    } catch (_) {}
    recognition.onchange = () => { try { localStorage.setItem(recognitionPreference, recognition.value); } catch (_) {} };
    simplified.onchange = () => { try { localStorage.setItem(simplifiedPreference, String(simplified.checked)); } catch (_) {} };
    el('attach-file').onclick = () => el('media-file').click();
    el('media-file').onchange = () => void addFiles([...el('media-file').files]);
    el('attach-audio').onclick = () => el('audio-file').click();
    el('audio-file').onchange = () => { const file = el('audio-file').files[0]; if (file) void transcribe(file); };
    el('record-voice').onclick = () => void record();
    el('stop-speech').onclick = () => { stopSpeech(); speechStatus('已停止语音'); };
    el('replay-speech').onclick = () => void speak(lastReply);
    el('refresh-speech').onclick = () => void refreshSpeechFromClick();
    el('message').addEventListener('paste', event => {
      const files = [...(event.clipboardData?.files || [])].filter(file => file.type.startsWith('image/'));
      if (files.length) { event.preventDefault(); void addFiles(files); }
    });
    const composer = el('chat-form');
    composer.addEventListener('dragover', event => { if ([...(event.dataTransfer?.types || [])].includes('Files')) { event.preventDefault(); composer.classList.add('drag-over'); } });
    composer.addEventListener('dragleave', () => composer.classList.remove('drag-over'));
    composer.addEventListener('drop', event => { composer.classList.remove('drag-over'); if (event.dataTransfer?.files.length) { event.preventDefault(); void addFiles([...event.dataTransfer.files]); } });
    window.addEventListener('pagehide', () => { disposed = true; clearTimeout(statusTimer); statusController?.abort(); reset(); audioContext?.close(); window.AmadeusAvatar?.destroy(); });
    void refreshStatus();
  }
  return {init, refreshStatus, primeAudio, stopSpeech, reset, setLatest, onReply, addFiles, speakCallReply, transcriptionPath,
    get callReady() { return status.asr?.ready && status.tts?.ready && !status.tts?.warming && !status.tts?.warmup_error; },
    get busy() { return inputBusy; }, get attachments() { return pending.map(({preview, session_id, ...item}) => item); },
    clearSent: releasePending, setChatBusy(value, callActive = false) { chatBusy = value; callBusy = callActive; controls(); }};
})();
