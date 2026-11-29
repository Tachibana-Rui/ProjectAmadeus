'use strict';
(() => {
  let helpers, epoch = 0;
  const $ = id => document.getElementById(id);
  const labels = {ok: '正常', stale: '已过期', error: '采集失败'};
  function showStatus(element, value) {
    const waiting = !value.fetched_at && !value.error_kind;
    element.dataset.status = waiting ? 'pending' : value.status || 'error';
    element.dataset.fetchedAt = value.fetched_at || '';
    element.textContent = `${waiting ? '等待采集' : labels[value.status] || value.status} · ${value.fetched_at ? new Date(value.fetched_at).toLocaleString() : '尚无成功采集'}${value.error_kind ? ` · ${value.error_kind}` : ''}`;
  }
  async function refresh() {
    if (!helpers || !$('message-feed-sources')) return;
    const generation = ++epoch;
    try {
      const result = await helpers.get('/api/message-feed/sources');
      if (generation !== epoch) return;
      const sources = Array.isArray(result) ? result : result.sources || [];
      const rows = sources.map(source => {
        const row = document.createElement('div'); row.className = 'panel';
        const title = document.createElement('strong'); title.textContent = source.title || source.source || source.name;
        const status = document.createElement('p'); status.className = 'muted';
        showStatus(status, source);
        const button = document.createElement('button'); button.type = 'button'; button.textContent = '立即刷新';
        const output = document.createElement('pre');
        button.onclick = async () => {
          button.disabled = true;
          try {
            const value = await helpers.post(`/api/message-feed/${encodeURIComponent(source.source || source.name)}/refresh`, {});
            if (generation !== epoch) return;
            showStatus(status, value);
            output.textContent = JSON.stringify(value.payload, null, 2);
          } catch (error) { if (generation === epoch) helpers.notice(error.message); }
          finally { button.disabled = false; }
        };
        row.append(title, status, button, output); return row;
      });
      $('message-feed-sources').replaceChildren(...rows);
      $('message-feed-status').textContent = result.configuration_error ? '数据源配置无效，请检查本机配置文件。' : sources.length ? '已连接只读数据源，可直接在对话中查询。查询无需开启编程工具。' : '尚未配置数据源。';
    } catch (error) {
      if (generation === epoch) $('message-feed-status').textContent = error.message;
    }
  }
  window.AmadeusMessageFeed = {
    init(value) { helpers = value; $('message-feed-refresh')?.addEventListener('click', () => void refresh()); },
    refresh,
    resetIdentity() { epoch++; $('message-feed-sources')?.replaceChildren(); if ($('message-feed-status')) $('message-feed-status').textContent = '重新加载数据源…'; },
  };
})();
