'use strict';
const $ = (id) => document.getElementById(id);
let token, stream, current, toastTimer;
const clock = (timestamp) =>
  timestamp ? new Date(timestamp * 1000).toLocaleTimeString('zh-CN', { hour12: false }) : '—';
const bytes = (n) => n > 0 && n < 1024 ** 3 / 100 ? quantity(n) : (n / 1024 ** 3).toFixed(2) + ' GiB';
const labels = {
  disabled: '已关闭',
  discovering: '发现中',
  pending: '等待纳管',
  adopting: '纳管中',
  provisioning: '配置中',
  connected: '已连接',
  unreachable: '不可达',
  protocol_error: '协议错误',
  config_error: '配置失败',
  waiting: '等待配置',
  up: '已启用',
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
  let delay = 1000;
  try {
    const r = await fetch('/api/oled', { credentials: 'omit', signal: AbortSignal.timeout(5000) });
    if (!r.ok) throw new Error();
    const frame = await r.json();
    paint(frame, $('preview'), $('previewCaption'));
    if ((frame.id >= 11 && frame.id <= 18) || (frame.id >= 23 && frame.id <= 26) ||
        (frame.id >= 37 && frame.id <= 44)) delay = 250;
  } catch {
    $('preview').getContext('2d').clearRect(0, 0, 64, 128);
    $('preview').closest('.hardware')?.classList.remove('locating');
    $('previewCaption').textContent = '屏幕暂不可用，正在重连';
  }
  if ($('viewer') || !$('auth').hidden) previewTimer = setTimeout(preview, delay);
}
function quantity(n) {
  if (n == null) return '—';
  if (n < 1024) return n + ' B';
  const power = Math.min(Math.floor(Math.log(n) / Math.log(1024)), 4);
  return (n / 1024 ** power).toFixed(2) + ' ' + ['B', 'KiB', 'MiB', 'GiB', 'TiB'][power];
}
function duration(n) {
  if (n == null) return '—';
  const d = Math.floor(n / 86400), h = Math.floor(n / 3600) % 24;
  return (d ? d + ' 天 ' : '') + (d || h ? h + ' 时 ' : '') +
    Math.floor(n / 60) % 60 + ' 分 ' + n % 60 + ' 秒';
}
function telemetry(s) {
  const { statistics: stats, device: d, modem: m, lte_report: lte = {} } = s;
  if (!stats) return;
  const summary = stats['system-stats'], sys = stats.sys_stats, nic = stats.interface;
  const prominent = Boolean(s.control && !s.control.enabled);
  $('statistics').hidden = false;
  $('systemCard').hidden = !prominent;
  $('resourceSlot').hidden = prominent;
  const slot = prominent ? $('systemCard') : $('resourceSlot');
  if ($('resources').parentElement !== slot) slot.append($('resources'));
  for (const field of ['cpu', 'mem']) {
    $(field + 'Text').textContent = summary[field] == null ? '—' : summary[field] + ' %';
    $(field + 'Use').value = Number(summary[field] ?? 0);
  }
  table('systemData', {
    '已用 / 总内存': quantity(sys.mem_used) + ' / ' + quantity(sys.mem_total),
    缓冲区: quantity(sys.mem_buffer),
    '负载 · 1 / 5 / 15 分': [sys.loadavg_1, sys.loadavg_5, sys.loadavg_15].join(' / '),
    系统运行: duration(d.uptime),
    服务运行: duration(d.service_uptime),
  });
  table('traffic', {
    账期起点: m.cycle_start,
    '本期接收': s.usage_known ? quantity(m.rx) : '—',
    '本期发送': s.usage_known ? quantity(m.tx) : '—',
    '会话接收': quantity(m.session_rx),
    '会话发送': quantity(m.session_tx),
  });
  $('interfaceTitle').textContent = '管理接口 · ' + d.interface;
  table('interfaceData', {
    '接收 / 发送': quantity(nic.rx_bytes) + ' / ' + quantity(nic.tx_bytes),
    '包数 · 收 / 发': (nic.rx_packets ?? '—') + ' / ' + (nic.tx_packets ?? '—'),
    '错包 · 收 / 发': (nic.rx_errors ?? '—') + ' / ' + (nic.tx_errors ?? '—'),
    '丢包 · 收 / 发': (nic.rx_dropped ?? '—') + ' / ' + (nic.tx_dropped ?? '—'),
    '接收组播': nic.rx_multicast,
  });
  table('lteData', {
    lte_state: lte.lte_state, lte_connected: lte.lte_connected, lte_radio: lte.lte_radio,
    lte_signal: lte.lte_signal, lte_failover: lte.lte_failover == null ? '—' : String(lte.lte_failover),
  });
  if ($('previewDetails').open) {
    $('informPreview').textContent = JSON.stringify({
      uptime: d.uptime, sys_stats: sys, 'system-stats': summary, if_table: [{name:'br0', ...nic}], ...lte
    }, null, 2);
  }
}
function settings(p, m, usageKnown) {
  $('config').hidden = !p;
  if (!p) return;
  const enabled = (x) => (x == null ? '—' : x ? '开启' : '关闭');
  const limit = (x) => (x == null ? '—' : x > 0 ? bytes(x) : '未启用');
  const rate = (x) => x > 0 ? x + ' kbit/s' : '不限速';
  table('profile', {
    APN: p.apn || '自动',
    认证方式: p.auth || '未指定',
    用户名: p.username_configured ? '已设置' : '未设置',
    密码: p.password_configured ? '已设置' : '未设置',
  });
  table('limits', {
    用量提醒: limit(p.soft),
    用量上限: limit(p.hard),
    ...(p.hard > 1024 ** 3 ? {实际停用点: quantity(p.hard - 100 * 1024 ** 2)} : {}),
    账期起始日: '每月 ' + (p.startday || 1) + ' 日',
    阈值: p.soft > 0 && p.thresholds?.length ? p.thresholds.join(' / ') + ' %' : '—',
    ...(p.monthly_limit || p.activity_limit || p.throttle_tx || p.throttle_rx ? {
      月度节流阈值: limit(p.monthly_limit || 0),
      活动节流阈值: limit(p.activity_limit || 0),
      上行目标: rate(p.throttle_tx),
      下行目标: rate(p.throttle_rx),
    } : {}),
    漫游许可: enabled(p.roaming),
  });
  table('hardware', {
    'LTE / 配置文件': enabled(p.enabled) + ' / ' + enabled(p.profile_enabled),
    模式: p.mode === 'failover' ? '故障转移' : p.mode || '—',
    外置天线: enabled(p.external_antenna),
    'PoE 直通': enabled(p.poe_passthrough),
  });
  const used = m.rx + m.tx;
  const stopped = p.hard > 0 && used >= (p.hard > 1024 ** 3 ? p.hard - 100 * 1024 ** 2 : p.hard);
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
  const percentText = percent > 0 && percent < 0.1 ? '< 0.1%' : percent.toFixed(1) + '%';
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
      ? (p.soft > 0 ? '提醒值' : '用量上限') + ' · ' + percentText
      : '用量限制已关闭';
  $('usageProgress').hidden = !usageKnown || !(limit > 0);
  $('usageProgress').value = Math.min(100, percent);
  $('nextLimit').textContent = r.next
    ? '下一档 · ' + r.next.label + ' · ' + bytes(r.next.amount)
    : r.current || '';
  table('reportTotals', {
    '待上报 / 已应答': r.pending + ' / ' + r.acknowledged,
    最近应答: last ? last.label + ' · ' + clock(last.time) : '—',
    ...(c.last_lte_command ? {最近指令: c.last_lte_command.action + ' · ' + c.last_lte_command.outcome} : {}),
    ...(r.dropped ? { 已丢弃: r.dropped } : {}),
  });
  $('reportActions').hidden = !mock || !(limit > 0);
  $('advance').disabled = !r.next;
  $('resetUsage').disabled = m.sim !== 'ready';
  $('delivery').textContent = r.error ? '上次上报失败 · ' + r.error + '，将自动重试。' : '';
}
const reasons = {
  initializing: '正在读取模组。',
  no_device: '未找到选定的 USB 模组，正在等待设备。',
  unsupported_model: '检测到的型号不属于 SIM7600 系列。',
  unsupported_protocol: '未确认 QMI 或 MBIM 控制口及对应数据驱动。',
  ambiguous_device: '匹配到多个模组，请按唯一的设备标签绑定。',
  ambiguous_nm: '多个网络设备指向同一个模组，暂停控制。',
  ambiguous_bearer: '检测到多条承载，无法确定会话。',
  bus_unavailable: '系统 D-Bus 不可用。',
  mm_missing: 'ModemManager 未运行。',
  nm_missing: '未找到 NetworkManager 或对应的移动宽带设备。',
  nm_unmanaged: 'NetworkManager 未管理匹配的模组端口。',
  permission_denied: '当前用户没有所需的系统服务权限。',
  device_changed: '设备或 SIM 已变更，请核对后重新操作。',
  invalid_readback: '读取状态失败，正在重新核对。',
  sim_unknown: '尚未识别 SIM 或锁的类型。',
  sim_inactive: '当前 SIM 未启用。',
  radio_disabled: '无线模组未启用。',
  modem_failed: '模组报告故障。',
  denied: '网络拒绝注册。',
  restricted: '网络服务受限。',
  emergency: '仅限紧急服务。',
  sms_only: '仅注册了短信服务。',
  session_in_use: '数据会话由其他程序管理。',
  session_changed: '数据会话发生变化，正在重新核对。',
  session_unconfirmed: '承载已建立，正在等待主机接口就绪。',
  ipv4_unconfirmed: '尚未确认主机的 IPv4 地址。',
  profile_mismatch: '配置回读不一致，已请求断开。',
  unconfirmed: '操作结果待确认。',
  timeout: '请求超时，请检查当前状态。',
  not_ready: '模组尚未就绪。',
  roaming_blocked: '当前网络需要漫游许可。',
  pin_rejected: 'PIN 被拒绝，请核对剩余次数。',
  request_failed: '请求失败，请核对网络与模组状态。',
  ok: '已回读确认。',
};
let submitting = false;
function resetMobile() {
  $('connection').reset();
  $('pinForm').reset();
  $('credentials').open = false;
}
function cellular(s) {
  const { modem: m, control: ctrl, result } = s;
  const local = s.standalone && !s.mock;
  $('realControl').hidden = !ctrl?.enabled;
  $('hardwareCard').hidden = $('sessionCard').hidden = s.mock;
  $('adoptionCard').hidden = $('tunnelCard').hidden = local;
  $('informForm').hidden = s.standalone;
  $('radioIssue').textContent = reasons[m.issue] || '';
  if (!ctrl) return;
  const yesNo = (value) => (value == null ? '—' : value ? '是' : '否');
  const reg = { home: '本地网络', roaming: '漫游', searching: '搜索中', idle: '未注册',
    denied: '注册被拒绝', sms_only: '仅短信', emergency: '仅紧急服务', restricted: '受限服务' };
  pill('protocol', m.protocol || '未绑定', m.protocol ? 'good' : '');
  table('physical', {
    型号: m.model,
    模组固件: m.revision,
    'MM 插件': m.plugin,
    注册: [m.rat, reg[m.registration]].filter(Boolean).join(' · ') || '未知',
    'RSSI': m.rssi == null ? null : m.rssi + ' dBm',
    '采样间隔': ctrl.rate ? ctrl.rate + ' 秒' : '未开启',
    'PIN1 锁 / 剩余次数': yesNo(m.pin_lock) + ' / ' + (m.pin_retries ?? '—'),
    '短信 / 语音接口': yesNo(m.sms_supported) + ' / ' + yesNo(m.voice_supported),
  });
  pill('bearer', m.connected ? '已连接' : m.bearer ? '连接中' : m.bearer === false ? '未拨号' : '未知', m.connected ? 'good' : '');
  table('sessionData', {
    ...(ctrl.managed_data ? {'会话策略': ctrl.policy_paused ? '手动暂停' : ctrl.policy_active ? 'UniFi 配置' : '等待配置'} : {}),
    分组附着: yesNo(m.packet_attached),
    '初始 EPS 承载': yesNo(m.initial_bearer),
    '数据承载': yesNo(m.bearer),
    'NetworkManager': yesNo(m.managed),
    'APN': m.apn,
    ...(m.auth_type ? {认证方式: m.auth_type} : {}),
    漫游许可: yesNo(m.allow_roaming),
    IPv4: m.ip ? m.ip + (m.prefix == null ? '' : '/' + m.prefix) : null,
    'DNS': m.dns?.join(' · ') || null,
    MTU: m.mtu,
  });
  const busy = submitting || ctrl.busy;
  const can = (action) => !busy && ctrl.actions.includes(action);
  pill('access', busy ? '处理中' : '');
  $('access').hidden = !busy;
  $('connection').hidden = !can('connect');
  $('manualProfile').hidden = Boolean(ctrl.policy_active);
  $('dial').textContent = ctrl.policy_active ? '按 UniFi 配置连接' : '建立数据会话';
  $('disconnect').textContent = ctrl.policy_active ? '断开并暂停自动连接' : '断开本次会话';
  if (ctrl.policy_error) $('radioIssue').textContent = reasons[ctrl.policy_error] || '等待运营商或主机确认会话。';
  $('pinForm').hidden = !can('unlock');
  $('disconnect').hidden = !can('disconnect');
  $('controlHint').textContent = busy || !ctrl.enabled || can('disconnect') ? ''
    : can('unlock') ? '输入错误会消耗 PIN 尝试次数。'
    : can('connect') ? '连接可能产生流量费用。'
    : m.bearer ? '此会话由其他程序管理。' : '等待模组就绪。';
  $('actualResult').textContent = result
    ? ({ connect: '连接', disconnect: '断开', unlock: 'PIN 验证' }[result.action] || '操作') +
      ' · ' + (reasons[result.outcome] || '结果未知')
    : '';
}
async function submitMobile(action, value = {}) {
  if (submitting || !current?.control?.actions.includes(action)) return;
  const id = current.control.id;
  submitting = true;
  resetMobile();
  cellular(current);
  try {
    const result = await post('modem', { id, action, value });
    toast(reasons[result.outcome] || '请核对当前状态。');
  } catch (error) {
    toast(error.message);
  } finally {
    submitting = false;
    if (token) {
      try {
        const r = await fetch('/api/status');
        if (r.ok) render(await r.json());
      } catch {}
    }
  }
}
function shapingStatus(shaping) {
  if (!shaping) return {};
  const {tx, rx, triggers, error} = shaping;
  const reasons = {
    cake_unavailable: 'CAKE 不可用',
    queue_in_use: '已有自定义队列',
    tc_unavailable: 'tc 不可用',
    queues_unavailable: 'CAKE 和 TBF 不可用',
  };
  const rows = {};
  if (!tx && !rx && !error) return rows;
  rows.流量节省 = error ? '限速失败 · 等待重试'
    : tx?.degraded || rx?.degraded ? '已启用 · 已降级' : '已启用';
  if (triggers?.length) {
    rows.触发原因 = triggers.map(x => x === 'monthly' ? '月度用量' : '活动用量').join('、');
  }
  for (const [direction, item] of [['上行', tx], ['下行', rx]]) {
    if (!item) continue;
    if (item.error) rows[direction + '状态'] = '目标速率未确认';
    if (!item.algorithm) continue;
    const method = item.algorithm === 'nftables' ? 'nftables 丢包限速' : item.algorithm.toUpperCase();
    rows[direction + '限速'] = item.rate + ' kbit/s · ' + method;
    if (item.degraded) rows[direction + '降级原因'] = reasons[item.reason] || item.reason;
  }
  return rows;
}
function render(s) {
  if (current?.control?.id !== s.control?.id) resetMobile();
  current = s;
  cellular(s);
  const { device: d, modem: m, controller: c, tunnel: g } = s;
  pill('live', '在线', 'good');
  $('identity').textContent = [d.ip, d.mac?.toUpperCase(), s.standalone ? '独立模式' : d.interface]
    .filter(Boolean).join('  ·  ');
  telemetry(s);
  $('locate').textContent = c.locating ? '停止定位' : '定位';
  $('locate').setAttribute('aria-pressed', String(c.locating));
  $('play').textContent = s.playing ? '停止回放' : '连续回放';
  paint(s.oled);
  $('source').textContent = s.mock ? '模拟' : m.source.toUpperCase();
  $('source').classList.toggle('physical', !s.mock);
  $('mockControl').hidden = !s.mock;
  $('configTitle').textContent = c.pending_settings ? 'UniFi 配置 · 待确认' : 'UniFi 配置';
  settings(c.pending_settings || c.settings, m, s.usage_known && !c.pending_settings);
  reports(c, m, s.mock, s.usage_known);
  table('firmware', {
    机型: d.model + ' · e612',
    项目版本: d.version,
    固件版本: d.firmware,
    ...(s.oled.installed ? {'OLED 页码': s.oled.id} : {}),
  });
  $('scene').textContent = !s.mock && m.connected ? (m.failover ? '故障转移中' : '已连接') : s.scenes[m.scene] ?? '未知状态';
  $('operator').textContent = m.operator ?? (m.registered ? '已注册' : '未注册');
  $('bars').setAttribute('aria-label', m.bars == null ? '信号未知' : '信号 ' + m.bars + ' 格');
  $('session').textContent = s.mock ? '会话 #' + m.generation : s.control?.age == null ? '读取中' : s.control.age < 2 ? '刚刚' : s.control.age + ' 秒前';
  [...$('bars').children].forEach((el, i) => el.classList.toggle('on', i < m.bars));
  $('metrics').replaceChildren(
    ...['rsrp', 'rsrq', s.mock ? 'sinr' : 'snr'].map((key, i) => {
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
      (m.sim === 'ready' || m.retries == null ? '' : ' · 剩余 ' + m.retries + ' 次'),
    ...(m.ip ? {'IPv4': m.ip} : {}),
    ...(m.reachable == null ? {} : {公网: m.reachable ? '可达' : '不可达'}),
    [s.mock ? '累计用量' : '本期用量']: s.usage_known ? quantity(m.rx + m.tx) : '未知',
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
  if (c.inform_url !== informSaved) {
    informSaved = c.inform_url;
    $('informAddress').value = informSaved || '';
  }
  $('autoInform').hidden = !c.inform_url;
  $('informHelp').textContent = c.adopted
    ? $('informAddress').value !== (informSaved || '') ? '更改地址会保留当前站点凭据。' : ''
    : '支持 IP、域名或 set-inform 命令。上报包含 IMEI 和 ICCID。';
  pill('adopt', labels[c.status], c.status === 'connected' ? 'good' : c.error ? 'warn' : '');
  table('controller', {
    控制器: c.controller ?? (c.inform_url || (s.standalone ? '未启用' : '自动发现中')),
    ...(c.source && c.source !== '已纳管' && c.source !== '—' ? { 地址来源: c.source } : {}),
    发现收发: s.discovery.received + ' 收 / ' + s.discovery.sent + ' 发',
    '最近上报': clock(c.last_inform) + (c.http ? ' · HTTP ' + c.http : ''),
    ...(c.received && c.received === c.applied ? {配置版本: c.applied}
      : {'收到 / 已应用': (c.received ?? '—') + ' / ' + (c.applied ?? '—')}),
  });
  $('hint').textContent =
    c.status === 'pending' ? '等待在 UniFi Network 中纳管。' :
    c.error === 'controller_dns' ? '无法解析控制器地址，请检查域名、DNS 和 IPv4 连通性。' :
    c.status === 'unreachable' && c.inform_url ? '已保存地址，暂未收到有效应答。将按退避间隔重试。' :
    c.status === 'unreachable' && !c.adopted ? '当前未发现可响应的控制器，将自动重试。' :
    c.config_error || c.error || '';
  pill(
    'gre',
    labels[g.state] ?? '未知',
    g.state === 'up' ? 'good' : g.error ? 'warn' : '',
  );
  table('tunnel', {
    外层对端: g.outer_peer,
    ...(g.wwan ? {'蜂窝出口': g.wwan, 'TCP MSS': g.mss} : {}),
    ...shapingStatus(g.shaping),
    内层地址: g.local ? g.local + '/' + g.prefix : '—',
    内层对端: g.peer,
    MTU: g.mtu,
    '接收 / 发送': g.state === 'up' ? quantity(g.rx_bytes) + ' / ' + quantity(g.tx_bytes) : '—',
    '包数 · 收 / 发': g.state === 'up' ? (g.rx ?? 0) + ' / ' + (g.tx ?? 0) : '—',
  });
  $('guard').textContent = g.error === 'wrong_wwan' ? '蜂窝接口与指定出口不一致。'
    : g.error ? '隧道异常 · ' + g.error
    : g.reason === 'session' ? '等待蜂窝连接。' : '';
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
let informSaved;
async function setInform(url) {
  const result = $('informResult');
  $('applyInform').disabled = $('autoInform').disabled = true;
  result.textContent = '正在保存地址…';
  try {
    const saved = await post('set-inform', { url });
    $('informAddress').value = saved.url || '';
    result.textContent = saved.url ? '地址已保存。' : '已恢复默认地址。';
    const status = await fetch('/api/status');
    if (status.ok && token) render(await status.json());
  } catch (error) {
    result.textContent = error.message;
  } finally {
    $('applyInform').disabled = $('autoInform').disabled = false;
  }
}
function loginPage() {
  stream?.close();
  resetMobile();
  current = null;
  token = null;
  informSaved = undefined;
  $('informForm').reset();
  $('informResult').textContent = '';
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
          : r.status === 400 && path === 'set-inform'
            ? '地址无效。请检查主机名、端口和 /inform 路径，地址中不能包含账号、密码或参数。'
          : (r.status === 404 || r.status === 405) && path === 'set-inform'
            ? '当前服务尚未加载 set-inform，请检查服务版本。'
          : r.status === 409 && path === 'modem'
            ? '状态已变化或参数无效，请刷新后核对。'
            : r.status === 403 ? '当前登录无权执行此操作。'
            : '请求失败 · HTTP ' + r.status,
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
      resetMobile();
      $('realControl').hidden = $('sessionCard').hidden = $('hardwareCard').hidden = true;
      $('metrics').replaceChildren();
      $('modem').replaceChildren();
      $('radioIssue').textContent = '状态已过期，重新连接后刷新。';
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
  $('informAddress').oninput = () => {
    if (current?.controller.adopted) $('informHelp').textContent = '更改地址会保留当前站点凭据。';
    $('informResult').textContent = '';
  };
  $('informForm').onsubmit = (e) => {
    e.preventDefault();
    setInform($('informAddress').value.trim());
  };
  $('autoInform').onclick = () => setInform(null);
  $('connection').onsubmit = (e) => {
    e.preventDefault();
    submitMobile('connect', current.control.policy_active ? {} : {
      apn: $('apn').value.trim(), roaming: $('roaming').checked,
      username: $('account').value, password: $('passcode').value,
    });
  };
  $('pinForm').onsubmit = (e) => {
    e.preventDefault();
    submitMobile('unlock', { pin: $('simPin').value });
  };
  $('disconnect').onclick = () => submitMobile('disconnect');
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
