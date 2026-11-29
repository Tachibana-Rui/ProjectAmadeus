'use strict';
(() => {
  const form = document.getElementById('mobile-pair-form');
  const status = document.getElementById('mobile-pair-status');
  const retry = document.getElementById('mobile-pair-retry');
  const code = document.getElementById('mobile-pair-code');
  const name = document.getElementById('mobile-device-name');
  const controller = new AbortController();
  const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
  const connect = () => location.replace('/?mobile=1');
  let qr = /^#pair=([A-Za-z0-9_-]{32})$/.exec(location.hash)?.[1];
  if (qr) history.replaceState(null, '', location.pathname);
  async function fetchJSON(path, data) {
    const options = {signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)])};
    if (data) Object.assign(options, {method: 'POST', body: JSON.stringify(data), headers: {
      'Content-Type': 'application/json', 'X-Amadeus-Client': 'mobile',
    }});
    const response = await fetch('/api/mobile/' + path, options);
    let result;
    try { result = await response.json(); }
    catch (_) { throw new Error('此地址未返回 Amadeus 配对服务。'); }
    if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail :
      result.error || '配对请求失败，请核对配对码。');
    return result;
  }
  form.onsubmit = async event => {
    event.preventDefault();
    await pair({code: code.value.trim()});
  };
  async function pair(credential) {
    const button = form.querySelector('button');
    button.disabled = true;
    try {
      const {ticket} = await fetchJSON('claim', {name: name.value, ...credential});
      code.value = '';
      status.textContent = credential.qr ? '正在完成配对…' : '请在 PC 上确认设备。';
      while (!controller.signal.aborted) {
        const {state} = await fetchJSON('complete', {ticket});
        if (state === 'completed') { connect(); return; }
        if (state === 'denied' || state === 'expired') {
          throw new Error(state === 'denied' ? '本次配对被拒绝。' : '配对已过期，请在 PC 生成新配对码。');
        }
        await pause(2000);
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        status.textContent = error.message;
        form.hidden = false;
      }
    } finally { button.disabled = false; }
  }
  retry.onclick = load;
  async function load() {
    retry.hidden = true;
    try {
      if ((await fetchJSON('status')).paired) { connect(); return; }
      if (qr) {
        const credential = {qr};
        qr = null;
        status.textContent = '正在验证二维码…';
        await pair(credential);
        return;
      }
      form.hidden = false;
      status.textContent = '';
    } catch (error) { status.textContent = error.message; retry.hidden = false; }
  }
  window.addEventListener('pagehide', () => controller.abort(), {once: true});
  void load();
})();
