'use strict';
const $ = id => document.getElementById(id);
let token, stream, current, toastTimer;
const clock = timestamp => timestamp ? new Date(timestamp * 1000).toLocaleTimeString('zh-CN',{hour12:false}) : '—';
const bytes = n => (n / 1024 ** 3).toFixed(2) + ' GiB';
const labels = {discovering:'发现中',pending:'等待纳管',adopting:'纳管中',provisioning:'配置中',connected:'已连接',unreachable:'不可达',protocol_error:'协议错误',config_error:'配置失败',waiting:'等待配置',up:'接口已启用',error:'启用失败'};
function node(tag, value){
  const e=document.createElement(tag);
  if(value!==undefined)e.textContent=value;
  return e;
}
function table(id, values) {
  $(id).replaceChildren(...Object.entries(values).map(([key,val])=>{
    const row=node('div');
    row.append(node('dt',key),node('dd',val??'—'));
    return row;
  }));
}
function pill(id, text, color=''){
  $(id).textContent=text;
  $(id).className='badge '+color;
}
function toast(text) {
  clearTimeout(toastTimer);
  $('toast').textContent=text;
  $('toast').hidden=false;
  toastTimer=setTimeout(()=>$('toast').hidden=true,2400);
}
function paint(frame) {
  const ctx=$('panel').getContext('2d');
  ctx.clearRect(0,0,64,128);
  if(!frame.installed){
    $('screen').textContent='请先在本机运行 import-oled 导入素材';
    return;
  }
  const data=atob(frame.data);
  ctx.fillStyle='#f5ffff';
  for(let p=0;p<8192;p++){
    if(data.charCodeAt(p>>3)&(1<<(p%8)))ctx.fillRect(p%64,p>>6,1,1);
  }
  $('screen').textContent='原厂素材 · 屏幕 '+frame.id+' · 64 × 128 · 待实机对照';
}
function settings(p, m) {
  $('config').hidden=!p;
  if(!p)return;
  const enabled=x=>x==null?'—':x?'已启用':'关闭';
  const limit=x=>x==null?'—':x>0?bytes(x):'未启用';
  table('profile',{'APN':p.apn||'自动','认证方式':p.auth||'未指定',
    '用户名':p.username_configured?'已设置':'未设置','密码':p.password_configured?'已设置':'未设置'});
  table('limits',{'用量提醒':limit(p.soft),'用量上限':limit(p.hard),
    '阈值':p.thresholds?.length?p.thresholds.join(' / ')+' %':'—','漫游许可':enabled(p.roaming)});
  table('hardware',{'LTE / 配置文件':enabled(p.enabled)+' / '+enabled(p.profile_enabled),
    '模式':p.mode==='failover'?'故障转移':p.mode||'—','外置天线':enabled(p.external_antenna),
    'PoE 透传':enabled(p.poe_passthrough)});
  const used=m.rx+m.tx;
  const stopped=p.hard>0&&used>=p.hard;
  $('limitNotice').hidden=!stopped&&!(p.soft>0&&used>=p.soft);
  $('limitNotice').textContent=stopped?'已达到用量上限，模拟数据会话已停用。':'模拟用量已达到提醒值。';
}
function render(s) {
  current=s;
  const {device:d,modem:m,controller:c,tunnel:g}=s;
  pill('live','实时同步','good');
  $('identity').textContent=d.interface+'  /  '+d.ip+'  /  '+d.mac.toUpperCase();
  $('runtime').textContent='已运行 '+Math.floor(d.uptime/60)+' 分 '+d.uptime%60+' 秒';
  $('locate').textContent=c.locating?'停止定位':'定位';
  $('play').textContent=s.playing?'停止回放':'连续回放';
  paint(s.oled);
  settings(c.settings,m);
  table('firmware',{'机型':d.model+' · e612','项目版本':d.version,'素材版本':d.base,'上报固件':d.firmware,'版本来源':d.firmware_source==='controller'?'控制器下发':'内置'});
  $('scene').textContent=s.scenes[m.scene];
  $('operator').textContent=(m.operator??'未注册')+' · 会话 #'+m.generation;
  [...$('bars').children].forEach((el,i)=>el.classList.toggle('on',i<m.bars));
  $('metrics').replaceChildren(...['rsrp','rsrq','sinr'].map((key,i)=>{
    const box=node('div');
    box.append(node('small',key.toUpperCase()+(i?' · dB':' · dBm')),node('strong',m[key]??'—'));
    return box;
  }));
  table('modem',{'SIM 卡':({ready:'就绪',pin:'需要 PIN',puk:'需要 PUK',absent:'未插卡',unknown:'未知'})[m.sim]+(m.retries==null?'':' · 剩余 '+m.retries+' 次'),
    '数据会话':m.connected?'已建立 · '+m.ip:'未连接','模拟网络':m.reachable?'可达':'不可达','累计用量':bytes(m.rx+m.tx)});
  if(!$('scenario').options.length){
    for(const [k,v] of Object.entries(s.scenes))$('scenario').add(new Option(v,k));
  }
  $('scenario').value=m.scene;
  if(!$('signal').matches(':active'))$('signal').value=m.bars??0;
  $('signal').disabled=!m.registered;
  $('strength').value=(m.bars??'—')+' / 5';
  for(const b of $('commands').children){
    b.disabled=({wrong_pin:m.scene!=='pin',add_usage:!m.connected,repeat:!s.result})[b.dataset.action]??false;
  }
  $('result').textContent=s.result?'上次操作 · '+({ok:'已应用',timeout:'模拟超时',rejected:'PIN 被拒绝'})[s.result.outcome]:'所有操作仅作用于模拟状态。';
  pill('adopt',labels[c.status],c.status==='connected'?'good':c.error?'warn':'');
  table('controller',{'控制器':c.controller??'自动发现中','地址来源':c.source,'发现收发':s.discovery.received+' 收 / '+s.discovery.sent+' 发',
      '最近 inform':clock(c.last_inform)+(c.http?' · HTTP '+c.http:''),'收到 / 已应用':(c.received??'—')+' / '+(c.applied??'—')});
  $('hint').textContent=c.status==='pending'?'请在 UniFi Network 确认设备后点击 Adopt。':c.config_error||c.error||'纳管状态与备用 WAN 的实际可用性分别验证。';
  pill('gre',labels[g.state],g.state==='up'?'good':g.error?'warn':'');
  table('tunnel',{'外层对端':g.outer_peer,'内层地址':g.local?g.local+'/'+g.prefix:'—','内层对端':g.peer,'MTU':g.mtu,'实际计数':g.state==='up'?g.rx+' 收 / '+g.tx+' 发':'暂无接口'});
  $('guard').textContent=g.error?'GRE 未就绪 · '+g.error:'只允许隧道端点之间的 ICMP 测试。模拟模式不提供公网出口。';
  $('events').replaceChildren(...s.events.map(e=>{
    const li=node('li');
    li.append(node('time',clock(e.time)),node('b',e.component),node('span',e.message));return li;
  }));
}
function loginPage(){
  stream?.close();
  token=null;
  $('tools').hidden=$('dashboard').hidden=true;
  $('auth').hidden=false;
  $('password').focus();
}
async function post(path,body={}){
  const r=await fetch('/api/'+path,{method:'POST',headers:{'Content-Type':'application/json','X-CSRF':token||''},body:JSON.stringify(body)});
  if(r.status===401)loginPage();
  if(!r.ok)throw new Error(r.status===429?'登录尝试过多，请稍后再试。':r.status===401?'密码有误或会话已过期。':'操作失败，请检查当前状态。');
  return r.json();
}
async function connect(){
  try{
    const r=await fetch('/api/status');
    if(!r.ok)return loginPage();
    const s=await r.json();token=s.csrf;
    $('auth').hidden=true;
    $('tools').hidden=$('dashboard').hidden=false;
    render(s);
    stream?.close();
    stream=new EventSource('/api/events');
    stream.onmessage=e=>render(JSON.parse(e.data));
    stream.onerror=async()=>{
      pill('live','连接中断','warn');
      $('panel').getContext('2d').clearRect(0,0,64,128);
      $('screen').textContent='数据已过期，等待重新连接';
      $('scene').textContent='状态未知';
      $('operator').textContent='等待同步';
      for(const bar of $('bars').children)bar.classList.remove('on');
      pill('adopt','状态未知');pill('gre','状态未知');
      try{if((await fetch('/api/status')).status===401)loginPage();}catch{}
    };
  }catch{loginPage();$('error').textContent='连接失败，请重试。';}
}
async function command(action,value=''){
  try{
    await post('mock',{id:crypto.randomUUID(),action,value});
    const r=await fetch('/api/status');
    if(r.ok)render(await r.json());
  }catch(e){toast(e.message);}
}
$('login').onsubmit=async e=>{
  e.preventDefault();$('error').textContent='';
  try{await post('login',{password:$('password').value});await connect();}
  catch(err){$('error').textContent=err.message;}
  $('password').value='';
};
$('logout').onclick=async()=>{try{await post('logout');}finally{loginPage();}};
$('scenario').onchange=e=>command('scene',e.target.value);
$('signal').oninput=e=>$('strength').value=e.target.value+' / 5';
$('signal').onchange=e=>command('signal',e.target.value);
$('locate').onclick=()=>command('locate');
$('play').onclick=()=>command(current.playing?'stop':'play');
for(const btn of $('commands').children)btn.onclick=()=>command(btn.dataset.action);
connect();
