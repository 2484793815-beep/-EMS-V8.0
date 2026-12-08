(() => {
  'use strict';

  const card = document.querySelector('.net-status-card');
  if (!card) return;
  const field = name => card.querySelector(`[data-net="${name}"]`);
  const retry = field('retry');
  const labels = {
    checking: ['检测中', '…'], online: ['正常', '✓'], degraded: ['部分可用', '△'],
    offline: ['离线', '×'], timeout: ['异常 · 超时', '!'], error: ['异常', '!'],
    unsupported: ['无法实测', '—']
  };
  let pending = null;
  let timer;

  function render({state, reason, target, httpStatus, latencyMs, checkedAt}) {
    const [label, icon] = labels[state];
    card.dataset.state = state;
    field('badge').textContent = label;
    field('icon').textContent = icon;
    field('status').textContent = `${label}。${reason}`;
    field('time').textContent = checkedAt?.toLocaleTimeString('zh-CN', {hour12: false}) ?? '—';
    field('latency').textContent = latencyMs == null ? '—' : `${latencyMs.toFixed(1)} ms`;
    field('http').textContent = httpStatus ?? '—';
    field('target').textContent = target ?? '—';
  }

  if (!['http:', 'https:'].includes(location.protocol)) {
    render({state: 'unsupported', reason: '本地文件方式无法检测。请在仓库根目录运行 python tools/serve_mobile.py，再通过启动提示中的 HTTP 地址打开设备页。'});
    return;
  }

  const health = new URL('/api/health', location.href).href;
  const offline = () => render({state: 'offline', reason: '浏览器已离线。恢复连接后会自动检测。', checkedAt: new Date(), target: health});

  async function check(restart = false) {
    if (pending && !restart) return;
    clearTimeout(timer);
    pending?.abort();
    pending = null;
    if (!navigator.onLine) { offline(); return; }

    const controller = new AbortController();
    pending = controller;
    const result = {state: 'checking', target: health, reason: '正在联系预览服务。'};
    render(result);
    // One deadline covers the health request, reading its body, and any fallback.
    const deadline = setTimeout(() => controller.abort('timeout'), 5000);
    let start = performance.now();
    const request = () => fetch(result.target, {cache: 'no-store', signal: controller.signal, mode: 'same-origin'});
    try {
      const healthResponse = await request();
      result.httpStatus = healthResponse.status;
      let healthData;
      if (healthResponse.ok && healthResponse.headers.get('content-type')?.includes('application/json')) {
        try { healthData = await healthResponse.json(); }
        catch (error) { if (!(error instanceof SyntaxError)) throw error; }
      }
      if (healthData?.status === 'ok') {
        result.state = 'online';
        result.reason = '预览服务已响应。';
      } else if (healthData?.status != null) {
        result.state = 'error';
        result.reason = '健康接口报告服务异常。';
      } else {
        const missing = [404, 405].includes(healthResponse.status) || healthResponse.ok;
        result.target = new URL(`./devices.html?probe=${Date.now()}`, location.href).href;
        result.httpStatus = null;
        start = performance.now();
        const page = await request();
        result.httpStatus = page.status;
        await page.text();
        if (page.ok) {
          result.state = 'degraded';
          result.reason = missing ? '服务可达（未提供健康接口）。' : `静态页面可达，健康接口返回 HTTP ${healthResponse.status}。`;
        } else {
          result.state = 'error';
          result.reason = `静态页面返回 HTTP ${page.status}，请检查预览服务。`;
        }
      }
      result.latencyMs = performance.now() - start;
    } catch (error) {
      if (controller.signal.reason === 'timeout') {
        result.state = 'timeout';
        result.reason = '等待超过 5 秒，本次检测已超时。';
      } else {
        result.state = 'error';
        result.reason = '连接失败，请确认本地预览服务已启动。';
      }
    } finally {
      clearTimeout(deadline);
      if (pending === controller) {
        pending = null;
        result.checkedAt = new Date();
        if (navigator.onLine) render(result); else offline();
        timer = setTimeout(check, 30000);
      }
    }
  }

  retry.hidden = false;
  retry.addEventListener('click', () => check(true));
  window.addEventListener('offline', () => check(true));
  window.addEventListener('online', () => check());
  document.addEventListener('visibilitychange', () => { if (!document.hidden) check(); });
  check();
})();
