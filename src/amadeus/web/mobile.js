'use strict';
window.AmadeusMobile = (() => {
  const el = id => document.getElementById(id);
  const stopTracks = stream => stream?.getTracks().forEach(track => track.stop());
  const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
  let hooks, paired = false, manage = false, call = null, photo = null, importing = false;
  let pairing = null, watch = null;
  let connectionMonitor = null, localNetwork = null, savedNetwork = null;
  let localFallback = null, reportedAddress = '', publishingNetwork = false;
  let toolPort = null, phonePermissions = null;
  const toolReplies = new Map();

  function updatePhoneTools() {
    el('phone-capabilities').hidden = !(paired && toolPort);
    el('phone-screen-option').hidden = !phonePermissions?.screen;
    const section = el('phone-permissions');
    section.hidden = !(paired && phonePermissions);
    if (section.hidden) return;
    const {alarm, calendarRead, calendarWrite, accessibility, sms, callLog} = phonePermissions;
    el('phone-alarm-permission').textContent = alarm ? '已授权（安装时授予）' : '未授权';
    const calendar = calendarRead && calendarWrite;
    el('phone-calendar-permission').textContent = calendar ? '已授权（读写）'
      : calendarRead ? '已授权（读取）' : calendarWrite ? '已授权（写入）' : '未授权';
    el('phone-request-calendar').hidden = calendar;
    for (const [name, granted] of [['sms', sms], ['call-log', callLog]]) {
      const supported = typeof granted === 'boolean';
      el('phone-' + name + '-permission').textContent = supported ? (granted ? '已授权' : '未授权') : '需要更新 App';
      el('phone-request-' + name).hidden = !supported || granted;
    }
    el('phone-accessibility-permission').textContent = accessibility ? '已启用' : '未启用';
  }
  window.addEventListener('message', event => {
    if (event.data !== 'amadeus:phone-tools' || event.ports.length !== 1) return;
    toolPort?.close();
    toolPort = event.ports[0];
    phonePermissions = null;
    toolPort.onmessage = reply => {
      try {
        const result = JSON.parse(reply.data);
        if (result.method === 'notifications/permissions') {
          phonePermissions = result.params;
          updatePhoneTools();
          return;
        }
        toolReplies.get(result.id)?.(result);
      } catch (_) {}
    };
    updatePhoneTools();
  });

  function phoneToolEnabled() { return Boolean(paired && toolPort && el('phone-tools').checked); }
  function screenToolEnabled() { return Boolean(paired && toolPort && phonePermissions?.screen && el('phone-screen').checked); }
  function stopScreenTools() {
    try {
      toolPort?.postMessage(JSON.stringify({jsonrpc: '2.0', method: 'notifications/screen_stop', params: {}}));
    } catch (_) {}
  }
  async function handlePhoneTool(call, signal) {
    const port = toolPort;
    const id = call.id;
    const failure = text => ({jsonrpc: '2.0', id, result: {isError: true, content: [{type: 'text', text}]}});
    if (signal.aborted) return;
    let result = failure('手机工具桥接不可用。');
    if (call.params?.name === 'phone_read_call_log' && typeof phonePermissions?.callLog !== 'boolean') {
      result = failure('读取通话记录需要更新 Amadeus Android App。');
    } else if (paired && port) {
      result = await new Promise(resolve => {
        const finish = (response = null) => {
          clearTimeout(timer);
          signal.removeEventListener('abort', cancel);
          toolReplies.delete(id);
          if (!response) port.postMessage(JSON.stringify({jsonrpc: '2.0', method: 'notifications/cancelled', params: {requestId: id}}));
          resolve(response || failure('已取消或手机未在等待时间内返回。'));
        };
        const timer = setTimeout(finish, 61000);
        const cancel = () => finish();
        toolReplies.set(id, finish);
        signal.addEventListener('abort', cancel, {once: true});
        port.postMessage(JSON.stringify(call));
      });
    }
    if (!signal.aborted) {
      await request('/tools/result', {method: 'POST', body: JSON.stringify(result), signal});
    }
  }

  function request(path, options = {}) {
    const signal = AbortSignal.timeout(12000);
    return hooks.api('/api/mobile' + path, {
      ...options, signal: options.signal ? AbortSignal.any([options.signal, signal]) : signal,
    });
  }
  async function json(path, method = 'GET', data, signal) {
    return (await request(path, {method, body: data === undefined ? undefined : JSON.stringify(data), signal})).json();
  }
  function callStatus(text) {
    el('mobile-call-status').textContent = text;
    el('mobile-call').hidden = !paired || (!call && !text);
  }
  function adminStatus(text) { el('mobile-admin-status').textContent = text; }
  function controls() {
    const live = Boolean(call?.id);
    const guarded = hooks?.busy() || importing || Boolean(photo);
    el('composer-call').hidden = !paired || Boolean(call);
    el('call-menu-toggle').disabled = Boolean(guarded);
    el('mobile-call-actions').hidden = !call;
    el('mobile-call').hidden = !paired || (!call && !el('mobile-call-status').textContent);
    for (const id of ['mobile-voice-call', 'mobile-video-call']) {
      el(id).disabled = Boolean(guarded);
    }
    for (const id of ['mobile-photo', 'mobile-video-attachment']) {
      el(id).hidden = !paired;
      el(id).disabled = Boolean(call || guarded);
    }
    el('mobile-call-end').hidden = !call;
    el('mobile-call-mute').hidden = !live;
    el('mobile-call-mute').textContent = call?.muted ? '取消静音' : '静音';
    el('mobile-call-mute').setAttribute('aria-pressed', String(Boolean(call?.muted)));
    el('mobile-call-camera').hidden = !live;
    el('mobile-call-camera').disabled = Boolean(call?.switching);
    el('mobile-call-camera').textContent = call?.camera ? '关闭摄像头' : '开启摄像头';
    el('mobile-call-camera').setAttribute('aria-pressed', String(Boolean(call?.camera)));
    el('mobile-call-flip').hidden = !call?.camera;
    el('mobile-call-flip').disabled = Boolean(call?.switching);
    el('mobile-call-vision').hidden = !call?.camera;
    el('mobile-call-vision').disabled = Boolean(call?.working || call?.switching);
  }

  function capture(video, canvas, maxSize = 640) {
    const longest = Math.max(video.videoWidth, video.videoHeight);
    if (!longest) return Promise.resolve(null);
    const ratio = Math.min(1, maxSize / longest);
    canvas.width = Math.max(1, Math.round(video.videoWidth * ratio));
    canvas.height = Math.max(1, Math.round(video.videoHeight * ratio));
    canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
    return new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', maxSize > 640 ? .84 : .66));
  }
  function mediaError(error) {
    if (error.name === 'NotAllowedError') return '请在 Android 设置中允许 Amadeus 使用麦克风或摄像头。';
    if (error.name === 'NotReadableError' || error.name === 'NotFoundError') return '麦克风或摄像头当前不可用。';
    return error.message;
  }

  async function start(video) {
    if (call || !paired || hooks.busy() || photo || importing) return;
    hooks.closePopovers();
    if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder || !window.AudioContext) {
      callStatus('此 WebView 无法进行通话，请更新 Android System WebView。');
      return;
    }
    if (!window.AmadeusMedia.callReady) {
      callStatus('需要让 PC 上的语音识别与角色语音均准备就绪。');
      return;
    }
    const current = {abort: new AbortController(), audio: new AudioContext(), facing: 'user',
      canvas: document.createElement('canvas'), muted: false, working: false};
    call = current;
    hooks.onChange();
    callStatus('正在连接…');
    try {
      window.AmadeusMedia.stopSpeech();
      await Promise.all([current.audio.resume(), window.AmadeusMedia.primeAudio()]);
      const mic = await navigator.mediaDevices.getUserMedia({
        audio: {echoCancellation: true, noiseSuppression: true, autoGainControl: true},
      });
      if (call !== current) { stopTracks(mic); return; }
      current.mic = mic;
      mic.getAudioTracks()[0].onended = () => { if (call === current) hangup('麦克风已断开。'); };
      current.analyser = current.audio.createAnalyser();
      current.analyser.fftSize = 1024;
      current.samples = new Float32Array(current.analyser.fftSize);
      current.audio.createMediaStreamSource(mic).connect(current.analyser);
      const silence = current.audio.createGain();
      silence.gain.value = 0;
      current.analyser.connect(silence).connect(current.audio.destination);
      current.sid = await hooks.ensureSession();
      if (call !== current) return;
      if (!current.sid) throw new Error('无法打开通话会话。');
      const {id} = await json('/calls', 'POST', {session_id: current.sid}, current.abort.signal);
      if (call !== current) { void request('/calls/' + id, {method: 'DELETE'}).catch(() => {}); return; }
      current.id = id;
      current.heartbeat = setInterval(async () => {
        try {
          await request('/calls/' + id, {method: 'PATCH', body: '{}', signal: current.abort.signal});
          current.heartbeatFailures = 0;
        } catch (error) {
          current.heartbeatFailures = (current.heartbeatFailures || 0) + 1;
          if (call === current && (error.status === 404 || current.heartbeatFailures >= 2)) hangup('连接已断开。');
        }
      }, 10000);
      if (navigator.wakeLock?.request) {
        void navigator.wakeLock.request('screen').then(lock => {
          if (call === current) current.wakeLock = lock;
          else void lock.release();
        }).catch(() => {});
      }
      callStatus('通话中，正在聆听');
      beginListening(current);
      controls();
      if (video) await setCamera(current, true);
    } catch (error) {
      if (call === current) hangup(mediaError(error));
    }
  }

  function beginListening(current) {
    if (call !== current || current.muted || current.working || current.recorder) return;
    clearTimeout(current.listenTimer);
    const mimeType = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4']
      .find(value => MediaRecorder.isTypeSupported(value));
    const recorder = new MediaRecorder(current.mic, mimeType ? {mimeType} : {});
    const chunks = [];
    const started = performance.now();
    let lastVoice = started, voice = 0, send = false;
    current.recorder = recorder;
    recorder.ondataavailable = event => { if (event.data.size) chunks.push(event.data); };
    recorder.onerror = () => { if (call === current) hangup('录音发生错误。'); };
    recorder.onstop = () => {
      clearInterval(current.vad);
      current.recorder = null;
      if (call !== current || current.muted || current.working) return;
      if (send) void sendTurn(current, new Blob(chunks, {type: recorder.mimeType || 'audio/webm'}));
      else beginListening(current);
    };
    recorder.start();
    window.AmadeusAvatar?.setState?.('listening');
    current.vad = setInterval(() => {
      if (recorder.state !== 'recording') return;
      current.analyser.getFloatTimeDomainData(current.samples);
      const rms = Math.sqrt(current.samples.reduce((sum, value) => sum + value * value, 0) / current.samples.length);
      const now = performance.now();
      if (rms > Math.max(.010, (current.noise || .003) * 3)) {
        voice += 1;
        lastVoice = now;
      } else if (voice < 3) {
        current.noise = .95 * (current.noise || .003) + .05 * rms;
      }
      if (voice >= 3 && (now - lastVoice > 700 || now - started > 9500)) {
        send = true;
        recorder.stop();
      } else if (voice < 3 && now - lastVoice > 1500) {
        recorder.stop();
      }
    }, 40);
  }

  async function sendTurn(current, blob, visionOnly = false) {
    if (call !== current || current.working) return;
    current.working = true;
    if (current.recorder?.state === 'recording') current.recorder.stop();
    controls();
    const {signal} = current.abort;
    let attachments = [];
    let visionError;
    let launched = false;
    const sample = current.camera ? json('/calls/' + current.id + '/vision', 'POST', undefined, signal)
      .then(frames => { attachments = frames; }, error => { visionError = error; }) : Promise.resolve();
    try {
      let text = '请根据最近按时间顺序采样的画面，说说你看到了什么或发生了什么。';
      if (blob) {
        if (!blob.size) return;
        callStatus('正在识别…');
        const sid = encodeURIComponent(current.sid);
        const response = await hooks.api(window.AmadeusMedia.transcriptionPath(sid), {
          method: 'POST', body: blob, headers: {'Content-Type': blob.type}, signal,
        });
        text = (await response.json()).text?.trim();
        if (!text) return;
      }
      await sample;
      if (visionOnly && visionError) throw visionError;
      if (visionOnly && !attachments.length) throw new Error('还没有可用画面，请稍后再试。');
      if (call !== current) return;
      callStatus('Amadeus 正在回答…');
      launched = true;
      await hooks.send({call: true, text, attachments, signal});
    } catch (error) {
      if (call === current) callStatus(mediaError(error));
    } finally {
      await sample;
      if (!launched) {
        const suffix = '?session_id=' + encodeURIComponent(current.sid);
        for (const item of attachments) {
          void hooks.api('/api/media/' + item.attachment_id + suffix, {method: 'DELETE'}).catch(() => {});
        }
      }
      current.working = false;
      if (call === current) {
        if (el('mobile-call-status').textContent.startsWith('正在识别') ||
            el('mobile-call-status').textContent.startsWith('Amadeus')) {
          callStatus(current.muted ? '麦克风已静音' : '通话中，正在聆听');
        }
        controls();
        // Let WebAudio's final playback frame drain before listening again.
        current.listenTimer = setTimeout(() => {
          try { beginListening(current); } catch (error) { if (call === current) hangup(mediaError(error)); }
        }, 220);
      }
    }
  }

  function hangup(message = '通话已结束') {
    const current = call;
    if (!current) return;
    call = null;
    current.abort.abort();
    clearInterval(current.heartbeat);
    clearInterval(current.vad);
    clearTimeout(current.listenTimer);
    if (current.recorder?.state === 'recording') current.recorder.stop();
    stopTracks(current.mic);
    stopTracks(current.camera);
    void current.wakeLock?.release().catch(() => {});
    void current.audio.close().catch(() => {});
    window.AmadeusMedia.stopSpeech();
    window.AmadeusAvatar?.setState?.('idle');
    if (current.id) void request('/calls/' + current.id, {method: 'DELETE', keepalive: true}).catch(() => {});
    callStatus(message);
    hooks.onChange();
  }

  function mute() {
    const current = call;
    if (!current?.id) return;
    current.muted = !current.muted;
    current.mic.getAudioTracks()[0].enabled = !current.muted;
    if (current.muted && current.recorder?.state === 'recording') current.recorder.stop();
    if (!current.working) {
      callStatus(current.muted ? '麦克风已静音' : '通话中，正在聆听');
      window.AmadeusAvatar?.setState?.(current.muted ? 'idle' : 'listening');
      try { beginListening(current); } catch (error) { hangup(mediaError(error)); }
    }
    controls();
  }

  async function publish(current, stream, video) {
    while (call === current && current.camera === stream) {
      try {
        const jpeg = await capture(video, current.canvas);
        if (jpeg && call === current && current.camera === stream) {
          await request('/calls/' + current.id + '/frame', {
            method: 'PUT', body: jpeg, headers: {'Content-Type': 'image/jpeg'}, signal: current.abort.signal,
          });
          if (el('mobile-call-status').textContent === '暂时无法传送摄像头画面。') {
            callStatus(current.muted ? '麦克风已静音' : '通话中，正在聆听');
          }
        }
      } catch (error) {
        if (call === current && current.camera === stream) {
          if (error.status === 404) hangup('连接已断开。');
          else callStatus('暂时无法传送摄像头画面。');
        }
      }
      await pause(210);
    }
  }
  async function setCamera(current, enabled, facing = current.facing) {
    if (call !== current || current.switching) return;
    current.switching = true;
    controls();
    const url = '/calls/' + current.id;
    const patch = video => request(url, {
      method: 'PATCH', body: JSON.stringify({video}), signal: current.abort.signal,
    });
    let stream;
    try {
      if (current.camera) {
        stopTracks(current.camera);
        current.camera = null;
        current.cameraElement.srcObject = null;
        await patch(false);
      }
      if (!enabled || call !== current) return;
      stream = await navigator.mediaDevices.getUserMedia({
        video: {facingMode: {ideal: facing}, width: {ideal: 640}, height: {ideal: 480}},
      });
      if (call !== current) return;
      const video = document.createElement('video');
      video.muted = true; video.playsInline = true; video.srcObject = stream;
      await video.play();
      await patch(true);
      if (call !== current) return;
      current.camera = stream;
      current.cameraElement = video;
      current.facing = stream.getVideoTracks()[0].getSettings().facingMode || facing;
      stream.getVideoTracks()[0].onended = () => { void setCamera(current, false); };
      void publish(current, stream, video);
    } catch (error) {
      if (call === current) {
        if (error.status === 404) hangup('连接已断开。');
        else callStatus(mediaError(error));
      }
    } finally {
      if (stream !== current.camera) stopTracks(stream);
      current.switching = false;
      controls();
    }
  }

  async function openPhoto() {
    if (call || photo || importing || hooks.busy()) return;
    const preview = el('mobile-photo-preview');
    const video = el('mobile-photo-video');
    const captureButton = el('mobile-photo-capture');
    const pending = {};
    photo = pending; controls();
    captureButton.disabled = true;
    try {
      pending.stream = await navigator.mediaDevices.getUserMedia({video: {facingMode: {ideal: 'environment'}}});
      if (photo !== pending) { stopTracks(pending.stream); return; }
      video.srcObject = pending.stream;
      preview.showModal();
      await video.play();
      if (photo === pending) captureButton.disabled = false;
    } catch (error) { closePhoto(); hooks.notice(mediaError(error)); }
  }
  function closePhoto() {
    stopTracks(photo?.stream);
    photo = null;
    el('mobile-photo-video').srcObject = null;
    if (el('mobile-photo-preview').open) el('mobile-photo-preview').close();
    controls();
  }
  async function takePhoto() {
    const pending = photo;
    const button = el('mobile-photo-capture');
    button.disabled = true;
    try {
      const blob = await capture(el('mobile-photo-video'), document.createElement('canvas'), 1024);
      if (!blob || photo !== pending) return;
      closePhoto();
      await window.AmadeusMedia.addFiles([new File([blob], '手机拍照.jpg', {type: 'image/jpeg'})]);
    } catch (error) { hooks.notice(mediaError(error)); }
    finally { if (photo === pending) button.disabled = false; }
  }
  function waitVideo(video, event, action) {
    return new Promise((resolve, reject) => {
      const done = error => {
        clearTimeout(timeout); video.removeEventListener(event, ready); video.removeEventListener('error', failed);
        if (error) reject(error); else resolve();
      };
      const ready = () => done();
      const failed = () => done(new Error('无法读取视频，请选择设备可播放的本地视频。'));
      const timeout = setTimeout(failed, 8000);
      video.addEventListener(event, ready); video.addEventListener('error', failed);
      action();
    });
  }
  async function importVideo(file) {
    if (!file || call || photo || importing || hooks.busy()) return;
    if (file.size > 100 * 1024 * 1024) { hooks.notice('视频文件上限为 100 MB。'); return; }
    if (window.AmadeusMedia.attachments.some(item => item.kind === 'image')) {
      hooks.notice('请先发送或移除待发送的图片，再导入视频。');
      return;
    }
    importing = true; hooks.onChange();
    const url = URL.createObjectURL(file);
    const video = document.createElement('video');
    video.preload = 'auto'; video.muted = true; video.playsInline = true;
    try {
      await waitVideo(video, 'loadedmetadata', () => { video.src = url; });
      const duration = video.duration;
      if (!Number.isFinite(duration) || duration <= 0 || duration > 120) {
        throw new Error('视频时长必须在 120 秒内。');
      }
      const count = Math.min(3, Math.ceil(duration / 2));
      const canvas = document.createElement('canvas'), files = [];
      for (let index = 0; index < count; index++) {
        const seconds = duration * (index + .5) / count;
        await waitVideo(video, 'seeked', () => { video.currentTime = seconds; });
        const frame = await capture(video, canvas, 1024);
        if (!frame) throw new Error('无法提取视频画面。');
        files.push(new File([frame], `视频帧-${index + 1}-${seconds.toFixed(2)}秒.jpg`, {type: 'image/jpeg'}));
      }
      if (await window.AmadeusMedia.addFiles(files) === files.length) {
        hooks.notice(`已从视频按时间顺序附加 ${files.length} 帧，可输入希望 Amadeus 分析的问题。`);
      }
    } catch (error) { hooks.notice(mediaError(error)); }
    finally {
      video.removeAttribute('src'); video.load(); URL.revokeObjectURL(url);
      importing = false; hooks.onChange();
    }
  }

  async function refreshDevices() {
    const [devices, host] = await Promise.all([json('/devices'), json('/network')]);
    showNetwork('mobile-host', host);
    const rows = devices.map(device => {
      const row = document.createElement('li');
      row.textContent = device.name + ' ';
      if (device.network) {
        const details = document.createElement('div');
        details.className = 'hint';
        details.textContent = [device.network.hostname, ...device.network.interfaces.map(
          adapter => [adapter.name, ...adapter.addresses].filter(Boolean).join(' · '))].filter(Boolean).join(' / ');
        row.append(details);
      }
      const button = document.createElement('button');
      button.type = 'button'; button.textContent = '解除配对';
      button.onclick = admin(async () => {
        if (!confirm(`解除与 ${device.name} 的配对？`)) return;
        await request('/devices/' + device.id, {method: 'DELETE'});
        await refreshDevices();
      });
      row.append(button);
      return row;
    });
    el('mobile-devices').replaceChildren(...rows);
  }
  async function startPair() {
    const button = el('mobile-pair-start');
    const origin = el('mobile-pair-origin');
    button.disabled = true;
    origin.disabled = true;
    const item = await json('/pair', 'POST', {origin: origin.value});
    pairing = item;
    el('mobile-pair-qr').src = item.qr_png;
    el('mobile-pair-qr').hidden = false;
    el('mobile-pair-display-code').value = item.code;
    el('mobile-pair-code-field').hidden = el('mobile-pair-actions').hidden = false;
    adminStatus('请用 Amadeus App 扫码。二维码和备用数字码 3 分钟内有效。');
    while (pairing === item) {
      await pause(2000);
      if (pairing !== item) return;
      const result = await json('/pair/' + item.pair_id);
      if (pairing !== item) return;
      el('mobile-pair-approve').hidden = result.state !== 'pending';
      el('mobile-pair-deny').textContent = result.state === 'pending' ? '拒绝' : '取消配对';
      if (result.state === 'pending') adminStatus(`允许「${result.name}」连接到 Amadeus？`);
      if (result.state === 'approved') adminStatus('正在完成手机连接。');
      if (['completed', 'denied', 'expired'].includes(result.state)) {
        stopPair();
        adminStatus({completed: '已配对。', denied: '配对已取消。', expired: '二维码和配对码已过期。'}[result.state]);
        await refreshDevices();
      }
    }
  }
  function stopPair() {
    pairing = null;
    el('mobile-pair-start').disabled = false;
    el('mobile-pair-origin').disabled = false;
    el('mobile-pair-qr').removeAttribute('src');
    el('mobile-pair-qr').hidden = el('mobile-pair-code-field').hidden = el('mobile-pair-actions').hidden = true;
    el('mobile-pair-approve').hidden = true;
    el('mobile-pair-deny').textContent = '取消配对';
    el('mobile-pair-display-code').value = '';
  }
  function admin(run) { return () => { void run().catch(error => adminStatus(error.message)); }; }
  async function decide(approved) {
    const item = pairing;
    if (!item) return;
    await request('/pair/' + item.pair_id, {method: 'PATCH', body: JSON.stringify({approved})});
    if (!approved) {
      stopPair();
      adminStatus('配对已取消。');
      return;
    }
    el('mobile-pair-actions').hidden = true;
    adminStatus('已允许，等待手机连接。');
  }

  function setWatchImage(value) {
    const image = el('mobile-watch-image');
    const old = image.getAttribute('src');
    if (value) image.src = value; else image.removeAttribute('src');
    image.hidden = !value;
    if (old) URL.revokeObjectURL(old);
  }
  function stopWatch() {
    watch?.abort(); watch = null;
    setWatchImage(null);
  }
  async function watchCalls(controller) {
    const select = el('mobile-watch-call');
    const status = el('mobile-watch-status');
    let selected = '', index = 0, nextList = 0;
    while (watch === controller) {
      try {
        if (Date.now() >= nextList) {
          const devices = await json('/calls', 'GET', undefined, controller.signal);
          if (watch !== controller) return;
          const previous = select.value;
          select.replaceChildren(new Option('选择手机', ''), ...devices.map(item => new Option(item.name, item.id)));
          if (devices.some(item => item.id === previous)) select.value = previous;
          else if (devices.length === 1 && !previous) select.value = devices[0].id;
          if (!select.value) status.textContent = devices.length ? '请选择正在通话的手机。' : '等待手机开启摄像头…';
          nextList = Date.now() + 4000;
        }
        if (select.value !== selected) {
          selected = select.value; index = 0; setWatchImage(null);
        }
        if (selected) {
          const response = await request(`/calls/${selected}/frame?after=${index}`, {signal: controller.signal});
          if (watch !== controller) return;
          if (response.status === 200) {
            const blob = await response.blob();
            if (watch !== controller || select.value !== selected) continue;
            index = Number(response.headers.get('X-Frame'));
            setWatchImage(URL.createObjectURL(blob)); status.textContent = '';
          } else if (response.headers.get('X-Camera') === 'off') {
            setWatchImage(null); status.textContent = '摄像头画面暂不可用。';
          }
        }
      } catch (error) {
        if (watch !== controller) return;
        status.textContent = error.status === 404 ? '通话已结束。' : error.message;
        setWatchImage(null);
        nextList = 0;
        await pause(1000);
      }
      await pause(selected ? 230 : 700);
    }
  }
  function connectionSettingsVisible() {
    return !document.hidden && el('tab-memory').classList.contains('active') && !el('settings-connection').hidden;
  }
  function toggleWatch() {
    stopWatch();
    if (el('mobile-watch').open && manage && connectionSettingsVisible()) {
      watch = new AbortController();
      void watchCalls(watch);
    }
  }

  function showNetwork(prefix, network, fallbackIp = '', ipId = prefix + '-ip') {
    const interfaces = network?.interfaces || [];
    el(prefix + '-name').textContent = network?.hostname || '—';
    el(prefix + '-interface').textContent = interfaces.map(item => item.name).filter(Boolean).join(' · ') || '—';
    el(ipId).textContent = interfaces.flatMap(item => item.addresses).join(' · ') || fallbackIp || '—';
  }
  function showLocalNetwork() {
    const network = localNetwork ? {...localNetwork, hostname: localNetwork.hostname || localFallback?.hostname} : localFallback;
    showNetwork('mobile-local', network, reportedAddress, 'mobile-connection-ip');
  }
  async function publishLocalNetwork() {
    if (publishingNetwork) return;
    publishingNetwork = true;
    try {
      while (paired && localNetwork?.hostname && savedNetwork !== localNetwork) {
        const report = localNetwork;
        await request('/connection', {method: 'PUT', body: JSON.stringify(report)});
        savedNetwork = report;
      }
    } catch (_) {
      // Retry on the next connection check or Android network change.
    } finally { publishingNetwork = false; }
  }
  function setLocalNetwork(report) {
    if (JSON.stringify(report) === JSON.stringify(localNetwork)) return;
    localNetwork = report;
    showLocalNetwork();
    void publishLocalNetwork();
  }
  function setLocalAddresses(addresses) {
    if (Array.isArray(addresses)) {
      localNetwork = {hostname: localFallback?.hostname, interfaces: [{name: '', addresses}]};
      showLocalNetwork();
    }
  }
  async function readConnection(signal) {
    const status = el('mobile-connection-state');
    while (!signal.aborted) {
      try {
        const result = await json('/connection', 'GET', undefined, signal);
        if (signal.aborted) return;
        showNetwork('mobile-peer', result.server || {hostname: result.server_name || location.hostname});
        localFallback = result.local || null;
        reportedAddress = result.client_ip || '';
        showLocalNetwork();
        void publishLocalNetwork();
        status.textContent = result.connected ? '已连接' : '已断开';
      } catch (error) {
        if (signal.aborted) return;
        if (error.status === 401) { location.replace('/mobile'); return; }
        status.textContent = '暂时无法连接';
      }
      await pause(8000);
    }
  }
  function updateConnections() {
    toggleWatch();
    connectionMonitor?.abort();
    connectionMonitor = null;
    if (paired && connectionSettingsVisible()) {
      connectionMonitor = new AbortController();
      el('mobile-connection-state').textContent = '正在检测…';
      void readConnection(connectionMonitor.signal);
    }
  }
  async function disconnect() {
    const button = el('mobile-disconnect');
    button.disabled = true;
    hangup();
    try {
      await request('/connection', {method: 'DELETE'});
      location.replace('/mobile');
    } catch (error) {
      if (error.status === 401) location.replace('/mobile');
      else el('mobile-connection-state').textContent = '断开失败，请重试。';
    } finally { button.disabled = false; }
  }

  function init(options) {
    hooks = options;
    for (const id of ['phone-tools', 'phone-screen']) {
      const input = el(id);
      const key = 'amadeus.mobile.' + id;
      try { input.checked = localStorage.getItem(key) === 'true'; } catch (_) {}
      input.onchange = () => {
        try { localStorage.setItem(key, String(input.checked)); } catch (_) {}
        if (id === 'phone-screen' && !input.checked) stopScreenTools();
      };
    }
    for (const permission of ['calendar', 'sms', 'call-log', 'accessibility']) {
      el('phone-request-' + permission).onclick = event => {
        if (event.isTrusted && paired && phonePermissions) {
          toolPort.postMessage(JSON.stringify({jsonrpc: '2.0', method: 'permissions/request', params: {permission}}));
        }
      };
    }
    el('mobile-voice-call').onclick = () => void start(false);
    el('mobile-video-call').onclick = () => void start(true);
    el('mobile-call-end').onclick = () => hangup();
    el('mobile-call-mute').onclick = mute;
    el('mobile-call-camera').onclick = () => { if (call) void setCamera(call, !call.camera); };
    el('mobile-call-flip').onclick = () => { if (call) void setCamera(call, true, call.facing === 'user' ? 'environment' : 'user'); };
    el('mobile-call-vision').onclick = () => { if (call) void sendTurn(call, null, true); };
    el('mobile-photo').onclick = () => void openPhoto();
    el('mobile-photo-close').onclick = closePhoto;
    el('mobile-photo-preview').addEventListener('close', () => { if (photo) closePhoto(); });
    el('mobile-photo-capture').onclick = () => void takePhoto();
    el('mobile-video-attachment').onclick = () => el('mobile-video-file').click();
    el('mobile-video-file').onchange = event => {
      const file = event.target.files[0]; event.target.value = '';
      void importVideo(file);
    };
    el('mobile-pair-start').onclick = admin(async () => {
      try { await startPair(); } catch (error) { stopPair(); throw error; }
    });
    el('mobile-pair-approve').onclick = admin(() => decide(true));
    el('mobile-pair-deny').onclick = admin(() => decide(false));
    el('mobile-devices-refresh').onclick = admin(refreshDevices);
    el('mobile-disconnect').onclick = () => void disconnect();
    el('mobile-watch').addEventListener('toggle', toggleWatch);
    window.addEventListener('pagehide', () => {
      hangup(); if (photo) closePhoto(); stopPair(); stopWatch(); connectionMonitor?.abort();
    });
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) { hangup(); if (photo) closePhoto(); }
      updateConnections();
    });
  }
  function configure(config) {
    paired = config?.paired === true;
    updatePhoneTools();
    manage = config?.manage === true;
    el('mobile-settings').hidden = !manage;
    el('mobile-connection').hidden = !paired;
    const origin = el('mobile-pair-origin');
    const selected = origin.value;
    origin.replaceChildren(...(config?.origins || []).map(value => {
      const host = new URL(value).hostname;
      const loopback = host === '[::1]' || host === 'localhost' || host.startsWith('127.');
      return new Option(loopback ? `ADB 调试 · ${value}` : value, value);
    }));
    if ([...origin.options].some(option => option.value === selected)) origin.value = selected;
    if (!manage) { stopWatch(); stopPair(); }
    if (manage) void admin(refreshDevices)();
    if (paired) void publishLocalNetwork();
    updateConnections();
    controls();
  }
  return {init, configure, controls, hangup, updateConnections, setLocalNetwork, setLocalAddresses,
    phoneToolEnabled, screenToolEnabled, stopScreenTools, handlePhoneTool, get active() { return Boolean(call); },
    get mediaBusy() { return Boolean(call || photo || importing); }};
})();
