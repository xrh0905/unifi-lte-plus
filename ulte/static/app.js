'use strict';
const $ = (id) => document.getElementById(id);
let token, stream, current, toastTimer;
const clock = (timestamp) =>
  timestamp ? new Date(timestamp * 1000).toLocaleTimeString('zh-CN', { hour12: false }) : '—';
const bytes = (n) => (n / 1024 ** 3).toFixed(2) + ' GiB';
const labels = {
  discovering: '发现中',
  pending: '等待纳管',
  adopting: '纳管中',
  provisioning: '配置中',
  connected: '已连接',
  unreachable: '不可达',
  protocol_error: '协议错误',
  config_error: '配置失败',
  waiting: '等待配置',
  up: '接口已启用',
  error: '启用失败',
};
function node(tag, value) {
  const e = document.createElement(tag);
  if (value !== undefined) e.textContent = value;
  return e;
}
function table(id, values) {
  $(id).replaceChildren(
    ...Object.entries(values).map(([key, val]) => {
      const row = node('div');
      row.append(node('dt', key), node('dd', val ?? '—'));
      return row;
    }),
  );
}
function pill(id, text, color = '') {
  $(id).textContent = text;
  $(id).className = 'badge ' + color;
}
function toast(text) {
  clearTimeout(toastTimer);
  $('toast').textContent = text;
  $('toast').hidden = false;
  toastTimer = setTimeout(() => ($('toast').hidden = true), 2400);
}
function paint(frame, canvas = $('panel'), caption = $('screen')) {
  canvas.closest('.hardware')?.classList.toggle('locating', frame.locating);
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, 64, 128);
  if (!frame.installed) {
    caption.textContent = '屏幕素材尚未导入';
    return;
  }
  const data = atob(frame.data);
  ctx.fillStyle = '#f5ffff';
  for (let p = 0; p < 8192; p++) {
    if (data.charCodeAt(p >> 3) & (1 << p % 8)) ctx.fillRect(p % 64, p >> 6, 1, 1);
  }
  caption.textContent = '';
}
let previewTimer;
async function preview() {
  clearTimeout(previewTimer);
  try {
    const r = await fetch('/api/oled', { credentials: 'omit', signal: AbortSignal.timeout(5000) });
    if (!r.ok) throw new Error();
    paint(await r.json(), $('preview'), $('previewCaption'));
  } catch {
    $('preview').getContext('2d').clearRect(0, 0, 64, 128);
    $('preview').closest('.hardware')?.classList.remove('locating');
    $('previewCaption').textContent = '屏幕暂不可用，正在重连';
  }
  if ($('viewer') || !$('auth').hidden) previewTimer = setTimeout(preview, 1000);
}
function settings(p, m, usageKnown) {
  $('config').hidden = !p;
  if (!p) return;
  const enabled = (x) => (x == null ? '—' : x ? '已启用' : '关闭');
  const limit = (x) => (x == null ? '—' : x > 0 ? bytes(x) : '未启用');
  table('profile', {
    APN: p.apn || '自动',
    认证方式: p.auth || '未指定',
    用户名: p.username_configured ? '已设置' : '未设置',
    密码: p.password_configured ? '已设置' : '未设置',
  });
  table('limits', {
    用量提醒: limit(p.soft),
    用量上限: limit(p.hard),
    阈值: p.soft > 0 && p.thresholds?.length ? p.thresholds.join(' / ') + ' %' : '—',
    漫游许可: enabled(p.roaming),
  });
  table('hardware', {
    'LTE / 配置文件': enabled(p.enabled) + ' / ' + enabled(p.profile_enabled),
    模式: p.mode === 'failover' ? '故障转移' : p.mode || '—',
    外置天线: enabled(p.external_antenna),
    'PoE 透传': enabled(p.poe_passthrough),
  });
  const used = m.rx + m.tx;
  const stopped = p.hard > 0 && used >= p.hard;
  $('limitNotice').hidden = !usageKnown || (!stopped && !(p.soft > 0 && used >= p.soft));
  $('limitNotice').textContent = stopped
    ? m.scene === 'quota' && !m.connected
      ? '已达到用量上限，数据会话已停用。'
      : '已达到用量上限，等待模组确认停用。'
    : '用量已达到提醒值。';
}
function reports(c, m, mock, usageKnown) {
  const r = c.reports,
    p = c.settings,
    used = m.rx + m.tx;
  $('reports').hidden = !p;
  if (!p) return;
  const limit = p.soft > 0 ? p.soft : p.hard;
  const percent = limit > 0 ? (used * 100) / limit : 0;
  const last = r.last;
  pill(
    'reportState',
    r.error ? '等待重试' : r.pending ? '等待上报' : last ? '控制器已应答' : '等待事件',
    r.error ? 'warn' : !r.pending && last ? 'good' : '',
  );
  $('usageText').textContent = usageKnown
    ? bytes(used) + (limit > 0 ? ' / ' + bytes(limit) : '')
    : '用量未知';
  $('usagePercent').textContent = !usageKnown
    ? ''
    : limit > 0
      ? (p.soft > 0 ? '提醒值' : '用量上限') + '的 ' + percent.toFixed(1) + '%'
      : '用量限制已关闭';
  $('usageProgress').hidden = !usageKnown || !(limit > 0);
  $('usageProgress').value = Math.min(100, percent);
  $('nextLimit').textContent = r.next
    ? '下一档 · ' + r.next.label + ' · ' + bytes(r.next.amount)
    : r.current || '';
  table('reportTotals', {
    '待上报 / 已应答': r.pending + ' / ' + r.acknowledged,
    最近应答: last ? last.label + ' · ' + clock(last.time) : '—',
    ...(r.dropped ? { 已丢弃: r.dropped } : {}),
  });
  $('reportActions').hidden = !mock || !(limit > 0);
  $('advance').disabled = !r.next;
  $('resetUsage').disabled = m.sim !== 'ready';
  $('delivery').textContent = r.error ? '上次上报失败 · ' + r.error + '，将自动重试。' : '';
}
function render(s) {
  current = s;
  const { device: d, modem: m, controller: c, tunnel: g } = s;
  pill('live', '实时同步', 'good');
  $('identity').textContent = d.interface + '  /  ' + d.ip + '  /  ' + d.mac.toUpperCase();
  const uptime = Math.floor(d.uptime / 60) + ' 分 ' + (d.uptime % 60) + ' 秒';
  $('locate').textContent = c.locating ? '停止定位' : '定位';
  $('locate').setAttribute('aria-pressed', String(c.locating));
  $('play').textContent = s.playing ? '停止回放' : '连续回放';
  paint(s.oled);
  $('source').textContent = s.mock ? '模拟' : m.source;
  $('mockControl').hidden = !s.mock;
  settings(c.settings, m, s.usage_known);
  reports(c, m, s.mock, s.usage_known);
  table('firmware', {
    机型: d.model + ' · e612',
    项目版本: d.version,
    固件版本: d.firmware,
    运行时长: uptime,
  });
  $('scene').textContent = s.scenes[m.scene] ?? '未知状态';
  $('operator').textContent = m.operator ?? '未注册';
  $('session').textContent = '会话 #' + m.generation;
  [...$('bars').children].forEach((el, i) => el.classList.toggle('on', i < m.bars));
  $('metrics').replaceChildren(
    ...['rsrp', 'rsrq', 'sinr'].map((key, i) => {
      const box = node('div');
      box.append(
        node('small', key.toUpperCase() + (i ? ' · dB' : ' · dBm')),
        node('strong', m[key] ?? '—'),
      );
      return box;
    }),
  );
  table('modem', {
    'SIM 卡':
      { ready: '就绪', pin: '需要 PIN', puk: '需要 PUK', absent: '未插卡', unknown: '未知' }[m.sim] +
      (m.retries == null ? '' : ' · 剩余 ' + m.retries + ' 次'),
    数据会话: m.connected ? '已建立' + (m.ip ? ' · ' + m.ip : '') : '未连接',
    网络状态: m.reachable == null ? '未知' : m.reachable ? '可达' : '不可达',
    累计用量: s.usage_known ? bytes(m.rx + m.tx) : '未知',
  });
  if (!$('scenario').options.length) {
    for (const [k, v] of Object.entries(s.scenes)) $('scenario').add(new Option(v, k));
  }
  $('scenario').value = m.scene;
  if (!$('signal').matches(':active')) $('signal').value = m.bars ?? 0;
  $('signal').disabled = !m.registered;
  $('strength').value = (m.bars ?? '—') + ' / 5';
  for (const b of $('commands').children) {
    if (b.dataset.action === 'add_usage') b.hidden = m.scene === 'pin';
    if (b.dataset.action === 'unlock') b.hidden = m.scene !== 'pin';
    b.disabled =
      { wrong_pin: m.scene !== 'pin', add_usage: !m.connected, repeat: !s.result }[b.dataset.action] ??
      false;
  }
  $('result').textContent =
    (s.result
      ? '上次操作 · ' +
        { ok: '已应用', timeout: '模拟超时', rejected: 'PIN 被拒绝' }[s.result.outcome] +
        '。'
      : '') + (c.adopted ? '变更会同步至 UniFi。' : '');
  pill('adopt', labels[c.status], c.status === 'connected' ? 'good' : c.error ? 'warn' : '');
  table('controller', {
    控制器: c.controller ?? '自动发现中',
    ...(c.source === '已纳管' ? {} : { 地址来源: c.source }),
    发现收发: s.discovery.received + ' 收 / ' + s.discovery.sent + ' 发',
    '最近 inform': clock(c.last_inform) + (c.http ? ' · HTTP ' + c.http : ''),
    '收到 / 已应用': (c.received ?? '—') + ' / ' + (c.applied ?? '—'),
  });
  $('hint').textContent =
    c.status === 'pending' ? '等待在 UniFi Network 中纳管。' : c.config_error || c.error || '';
  pill(
    'gre',
    g.state === 'up' ? '已启用 · 仅 ICMP' : labels[g.state],
    g.state === 'up' ? 'good' : g.error ? 'warn' : '',
  );
  table('tunnel', {
    外层对端: g.outer_peer,
    内层地址: g.local ? g.local + '/' + g.prefix : '—',
    内层对端: g.peer,
    MTU: g.mtu,
    收发包: g.state === 'up' ? g.rx + ' 收 / ' + g.tx + ' 发' : '—',
  });
  $('guard').textContent = g.error ? 'GRE 未就绪 · ' + g.error : '';
  $('events').replaceChildren(
    ...s.events.map((e) => {
      const li = node('li');
      li.append(
        node('time', clock(e.time)),
        node('b', e.component),
        node('span', labels[e.message] ?? e.message),
      );
      return li;
    }),
  );
}
function loginPage() {
  stream?.close();
  token = null;
  $('tools').hidden = $('dashboard').hidden = true;
  $('auth').hidden = false;
  $('password').focus({ preventScroll: true });
  preview();
}
async function post(path, body = {}) {
  const r = await fetch('/api/' + path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-CSRF': token || '' },
    body: JSON.stringify(body),
  });
  if (r.status === 401) loginPage();
  if (!r.ok)
    throw new Error(
      r.status === 429
        ? '登录尝试过多，请稍后再试。'
        : r.status === 401
          ? '密码有误或会话已过期。'
          : '操作失败，请检查当前状态。',
    );
  return r.json();
}
async function connect() {
  try {
    const r = await fetch('/api/status');
    if (!r.ok) return loginPage();
    const s = await r.json();
    token = s.csrf;
    clearTimeout(previewTimer);
    $('auth').hidden = true;
    $('tools').hidden = $('dashboard').hidden = false;
    render(s);
    stream?.close();
    stream = new EventSource('/api/events');
    stream.onmessage = (e) => render(JSON.parse(e.data));
    stream.onerror = async () => {
      pill('live', '连接中断', 'warn');
      $('panel').getContext('2d').clearRect(0, 0, 64, 128);
      $('panel').closest('.hardware').classList.remove('locating');
      $('screen').textContent = '数据已过期，等待重新连接';
      $('scene').textContent = '状态未知';
      $('operator').textContent = '等待同步';
      for (const bar of $('bars').children) bar.classList.remove('on');
      pill('adopt', '状态未知');
      pill('gre', '状态未知');
      pill('reportState', '状态未知');
      $('advance').disabled = $('resetUsage').disabled = true;
      try {
        if ((await fetch('/api/status')).status === 401) loginPage();
      } catch {}
    };
  } catch {
    loginPage();
    $('error').textContent = '连接失败，请重试。';
  }
}
async function command(action, value = '') {
  try {
    if (action === 'locate') await post('locate', { enabled: !current.controller.locating });
    else await post('mock', { id: crypto.getRandomValues(new Uint32Array(4)).join('-'), action, value });
    const r = await fetch('/api/status');
    if (r.ok) render(await r.json());
  } catch (e) {
    toast(e.message);
  }
}
if ($('viewer')) {
  preview();
} else {
  $('login').onsubmit = async (e) => {
    e.preventDefault();
    $('error').textContent = '';
    try {
      await post('login', { password: $('password').value });
      await connect();
    } catch (err) {
      $('error').textContent = err.message;
    }
    $('password').value = '';
  };
  $('logout').onclick = async () => {
    try {
      await post('logout');
    } finally {
      loginPage();
    }
  };
  $('scenario').onchange = (e) => command('scene', e.target.value);
  $('signal').oninput = (e) => ($('strength').value = e.target.value + ' / 5');
  $('signal').onchange = (e) => command('signal', e.target.value);
  $('locate').onclick = () => command('locate');
  $('advance').onclick = () => {
    const step = current.controller.reports.next;
    if (step) command('advance', String(step.amount));
  };
  $('resetUsage').onclick = () => command('reset_usage');
  $('play').onclick = () => command(current.playing ? 'stop' : 'play');
  for (const btn of $('commands').children) btn.onclick = () => command(btn.dataset.action);
  connect();
}
