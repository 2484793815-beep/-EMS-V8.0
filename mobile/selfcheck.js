(() => {
  'use strict';
  const panel = document.querySelector('#selfcheck');
  if (!panel) return;
  const list = panel.querySelector('ul');
  const button = panel.querySelector('button');
  const report = document.querySelector('#selfcheck-report');
  const profile = document.querySelector('#device-status');
  const labels = {server: '服务端', storage: '存储', camera: '摄像头', mic: '麦克风', network: '网络'};
  const states = {checking: '… 检测中', pass: '✓ 通过', fail: '! 未通过', unavailable: '— 不可用'};
  const results = new Map();
  let running = false;

  function set(id, state, detail) {
    results.set(id, {state, detail});
    const row = list.querySelector(`[data-check="${id}"]`);
    row.dataset.state = state;
    row.querySelector('strong').textContent = `${labels[id]} · ${states[state]}`;
    row.querySelector('span').textContent = detail;
  }
  for (const id of Object.keys(labels)) {
    const row = document.createElement('li');
    row.dataset.check = id;
    row.append(document.createElement('strong'), document.createElement('span'));
    list.append(row);
    set(id, 'unavailable', '尚未检测');
  }

  async function serverCheck() {
    if (!['http:', 'https:'].includes(location.protocol)) {
      profile.textContent = '未知 · 需要 HTTP 方式打开';
      return {state: 'unavailable', detail: '需要 HTTP 方式打开，才能检测本机服务。'};
    }
    const start = performance.now();
    try {
      const response = await fetch('/api/selfcheck', {cache: 'no-store', mode: 'same-origin', signal: AbortSignal.timeout(8000)});
      if (!response.ok) throw new Error(`自检接口返回 HTTP ${response.status}`);
      const data = await response.json();
      const server = data.checks.find(item => item.id === 'server');
      const disk = data.checks.find(item => item.id === 'disk');
      if (data.status !== 'ok' || !server || !disk) throw new Error('服务端未返回有效自检结果');
      const latency = `${(performance.now() - start).toFixed(1)} ms`;
      document.querySelectorAll('[data-device]').forEach(el => { el.textContent = data.device[el.dataset.device]; });
      profile.textContent = '在线 · 本机预览服务可达';
      const time = new Date(data.server.serverTime).toLocaleTimeString('zh-CN', {hour12: false});
      return {state: server.state, detail: `${server.detail}，往返 ${latency}。服务端时间 ${time}，已运行 ${data.server.uptimeSec} 秒。`, disk, latency};
    } catch (error) {
      profile.textContent = '离线 · 本次自检未取得服务端结果';
      let reason = error.message;
      if (error.name === 'TimeoutError') reason = '等待服务端响应超过 8 秒';
      if (error.name === 'TypeError') reason = '连接失败，请确认预览服务已启动';
      return {state: 'fail', detail: reason};
    }
  }

  // Browsers may defer enumeration in a background tab. Bound this check too.
  async function limited(read) {
    let timer;
    try {
      return await Promise.race([read(), new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('浏览器在 8 秒内未返回结果')), 8000);
      })]);
    } finally { clearTimeout(timer); }
  }
  async function storageCheck() {
    try {
      const {usage, quota} = await limited(() => navigator.storage.estimate());
      if (!Number.isFinite(usage) || !Number.isFinite(quota)) throw new Error();
      return {state: 'pass', detail: `浏览器已用 ${usage.toLocaleString()} 字节，配额 ${(quota / 1e9).toFixed(2)} GB。`};
    } catch { return {state: 'unavailable', detail: '浏览器未提供存储估算。'}; }
  }
  async function mediaCheck() {
    try {
      const devices = await limited(() => navigator.mediaDevices.enumerateDevices());
      for (const [id, kind] of [['camera', 'videoinput'], ['mic', 'audioinput']]) {
        const visible = devices.filter(device => device.kind === kind);
        const privateNames = !visible.length || visible.some(device => !device.label);
        set(id, visible.length ? 'pass' : 'unavailable', `浏览器可见 ${visible.length} 个输入。${privateNames ? '需授权后可见名称。' : '浏览器可见设备名称。'}`);
      }
    } catch {
      for (const id of ['camera', 'mic']) set(id, 'unavailable', '浏览器未提供输入设备列表，或当前权限受限。');
    }
  }
  async function run() {
    if (running) return;
    running = true;
    button.disabled = true;
    profile.textContent = '检测中';
    report.textContent = '正在检测本机服务和浏览器。';
    document.querySelector('#selfcheck-badge').textContent = '检测中';
    for (const id of Object.keys(labels)) set(id, 'checking', '');
    try {
      const media = mediaCheck();
      const [server, browser] = await Promise.all([serverCheck(), storageCheck()]);
      set('server', server.state, server.detail);
      const disk = server.disk;
      const storageState = disk?.state === 'fail' ? 'fail' : disk?.state === 'pass' ? 'pass' : browser.state;
      set('storage', storageState, `${disk?.detail ?? '未取得服务端磁盘数据。'} ${browser.detail}`);
      set('network', navigator.onLine ? server.state : 'fail', !navigator.onLine ? '浏览器已离线。' : server.latency ? `浏览器在线，至自检接口往返 ${server.latency}。` : `浏览器报告在线。${server.detail}`);
      await media;
      const passed = [...results.values()].filter(item => item.state === 'pass').length;
      const failed = [...results.values()].filter(item => item.state === 'fail').length;
      const time = new Date().toLocaleTimeString('zh-CN', {hour12: false});
      document.querySelector('#selfcheck-time').textContent = `上次自检 ${time}`;
      document.querySelector('#selfcheck-badge').textContent = `${passed}/5 通过`;
      report.textContent = `自检完成。${passed} 项通过，${failed} 项未通过，${5 - passed - failed} 项不可用。`;
    } finally { running = false; button.disabled = false; }
  }
  button.disabled = false;
  report.textContent = '点「立即自检」查看五项结果。设备数量取自当前浏览器。';
  button.addEventListener('click', run);
  profile.closest('details').addEventListener('toggle', event => {
    if (event.target.open && profile.textContent.includes('尚未检测')) run();
  });
})();
