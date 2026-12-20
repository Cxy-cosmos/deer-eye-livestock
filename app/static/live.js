/* ============================================================
   鹿眸智牧 · 硬件实时演示大屏 · 前端逻辑
   数据全部来自本机接口：/api/camera/*、/api/llm/*
   ============================================================ */
'use strict';

const $ = (id) => document.getElementById(id);
const state = {
  status: null,
  models: [],
  modelsOn: {},            // 端侧视觉模型启用状态
  analysisOn: {},          // 参与视频解析的大模型
  visionStatus: null,      // 解析间隔 / 最近一次时间
  lastVisionId: 0,
  visionInit: false,
  chatModel: 'deer-rule-core',
  chatModelName: '鹿眸·决策核',
  events: [],
  lastEventKey: '',
  lastEventT: 0,
  eventInit: false,
  behaviorSpeechAt: { 采食: 0, 饮水: 0 },
  busy: false,
  ttsOn: true,
};

const EMBED = /[?&]embed=1/.test(location.search);

/* ---------------- 工具 ---------------- */
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const fmt = (n, d = 0) => (Number.isFinite(+n) ? (+n).toFixed(d) : '--');

async function jget(url, opt) {
  const r = await fetch(url, opt);
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}

/* ---------------- 时钟 ---------------- */
function tickClock() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, '0');
  $('clock').textContent = `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
setInterval(tickClock, 1000); tickClock();

/* ---------------- 直播流 ---------------- */
function attachStream() {
  const img = $('stream');
  img.src = '/api/camera/stream?t=' + Date.now();
  img.onload = () => { $('screenMask').hidden = true; };
  img.onerror = () => {
    $('screenMask').hidden = false;
    setTimeout(attachStream, 2000);
  };
}

/* ---------------- 状态轮询 ---------------- */
async function pollStatus() {
  if (sys.halted) return;
  try {
    const s = await jget('/api/camera/status');
    state.status = s;
    renderStatus(s);
    $('livePill').classList.toggle('off', !s.running);
  } catch (e) {
    $('livePill').classList.add('off');
  }
}

/* ---------------- 预警推送 ---------------- */
let notifyHasSecret = false;
let notifyHint = '';

const NOTIFY_CHANNELS = {
  dingtalk: { label: '钉钉', ph: '钉钉机器人 Webhook（oapi.dingtalk.com/robot/send?access_token=…）' },
  wecom: { label: '企业微信', ph: '企业微信群机器人 Webhook' },
  serverchan: { label: 'Server酱', ph: 'Server酱 SendKey' },
  webhook: { label: 'Webhook', ph: '自定义 Webhook 地址' },
};

function notifyPlaceholder(channel) {
  const meta = NOTIFY_CHANNELS[channel] || NOTIFY_CHANNELS.webhook;
  return notifyHasSecret
    ? `已保存 ${notifyHint}，留空保持不变`
    : '粘贴' + meta.ph;
}

function renderNotify(n) {
  const el = $('notifyState');
  if (!el) return;
  n = n || {};
  let txt = '未配置';
  let cls = '';
  if (n.has_secret) {
    if (!n.enabled) {
      txt = '已配置 · 未开启';
      cls = 'warn';
    } else {
      const ch = (NOTIFY_CHANNELS[n.channel] || NOTIFY_CHANNELS.webhook).label;
      txt = '已开启 · ' + ch;
      cls = 'on';
    }
  }
  el.textContent = txt;
  el.className = 'notify-state ' + cls;
  el.title = (n.last && n.last.clock)
    ? `上次推送：${n.last.ok ? '成功' : '失败'} ${n.last.clock}`
    : '';
}

async function openNotify() {
  try {
    const d = await jget('/api/notify/config');
    $('notifyEnabled').value = d.enabled ? '1' : '0';
    $('notifyChannel').value = d.channel || 'dingtalk';
    $('notifySecret').value = '';
    notifyHasSecret = !!d.has_secret;
    notifyHint = d.secret_hint || '';
    $('notifySecret').placeholder = notifyPlaceholder($('notifyChannel').value);
    $('notifyBehavior').value = d.behavior_alerts === false ? '0' : '1';
    $('notifyTrack').value = d.track_alerts === false ? '0' : '1';
    $('notifyMsg').textContent = (d.last && d.last.clock)
      ? `上次推送：${d.last.ok ? '成功' : '失败'} ${d.last.clock}`
      : '';
    renderNotify(d);
    $('notifyModal').hidden = false;
  } catch (e) {
    pushLocalEvent('error', '读取预警配置失败：' + e.message);
  }
}

async function saveNotify(silent) {
  const payload = {
    enabled: $('notifyEnabled').value === '1',
    channel: $('notifyChannel').value,
    secret: $('notifySecret').value.trim(),
    behavior_alerts: $('notifyBehavior').value === '1',
    track_alerts: $('notifyTrack').value === '1',
  };
  const d = await jpost('/api/notify/config', payload);
  if (!d.ok) {
    $('notifyMsg').textContent = d.error || '保存失败';
    return false;
  }
  renderNotify(d);
  if (!silent) {
    $('notifyMsg').textContent = '已保存';
    setTimeout(() => { $('notifyModal').hidden = true; }, 600);
    pushLocalEvent('info', '微信预警配置已保存');
  }
  return true;
}

async function testNotify() {
  $('notifyMsg').textContent = '先保存，再发送测试…';
  if (!(await saveNotify(true))) return;
  $('notifyMsg').textContent = '正在发送测试预警…';
  try {
    const d = await jpost('/api/notify/test', {});
    if (d.ok) {
      $('notifyMsg').textContent = '测试已发送，去微信看看';
      pushLocalEvent('warn', '微信预警测试已发送');
    } else {
      $('notifyMsg').textContent = '发送失败：' + (d.error || d.detail || '未知原因');
    }
  } catch (e) {
    $('notifyMsg').textContent = '发送失败：' + e.message;
  }
  try { renderNotify(await jget('/api/notify/config')); } catch (e) { /* 忽略 */ }
}

function syncDemoPicker(s) {
  const sel = $('demoPick');
  if (!sel) return;
  const list = s.demo_list || [];
  if (list.length && sel.options.length !== list.length) {
    sel.innerHTML = list.map((d) => {
      // 下拉里只显示短标签，完整文件名放 title，避免把工具条撑爆
      return `<option value="${d.index}" title="${escapeHtml(d.name)}">`
        + `${d.index + 1}. ${escapeHtml(d.group)}视频</option>`;
    }).join('');
  }
  const onDemo = s.mode === 'demo';
  sel.hidden = !onDemo;
  if (onDemo && s.demo_index >= 0 && sel.value !== String(s.demo_index)) {
    sel.value = String(s.demo_index);
  }
}

function renderStatus(s) {
  if (!s) return;
  const live = s.mode === 'camera';
  $('srcTag').textContent = live ? '实时摄像头'
    : (s.mode === 'demo'
      ? `演示流 ${s.demo_index + 1}/${s.demo_total || 3}`
      : '未接入');
  $('resTag').textContent = `${s.width || '--'}×${s.height || '--'} · ${fmt(s.read_fps, 0)} FPS`;
  syncDemoPicker(s);
  if (s.notify) renderNotify(s.notify);

  const behaviorOn = !!(s.models && s.models['deer-vision-behavior']);
  const trackOn = !!(s.models && s.models['deer-vision-track']);

  $('kObj').textContent = s.objects ?? 0;
  $('kAct').textContent = s.active ?? 0;
  $('kFps').textContent = fmt(s.read_fps, 0);
  $('kMs').textContent = fmt(s.infer_ms, 0);
  // 行为模型没开时，采食/饮水时长本来就不会累计，用 -- 表示"未启用"而不是 0.0
  $('kEat').textContent = behaviorOn ? fmt(s.eat_sec, 1) : '--';
  $('kDrink').textContent = behaviorOn ? fmt(s.drink_sec, 1) : '--';
  $('kUp').textContent = fmt(s.uptime, 0);
  renderFlow(s, behaviorOn, trackOn);
  syncDeerTag(s, behaviorOn || trackOn);
  syncModelStates(s);
  syncAnalysisPill();

  if (s.error) pushLocalEvent('error', s.error);

  const dim = s.mode === 'camera' && (s.brightness ?? 255) < 28 && (s.uptime ?? 0) > 3;
  $('dimHint').hidden = !dim;

  document.querySelectorAll('.src-btn').forEach((b) => {
    b.classList.toggle('active', b.dataset.mode === s.mode);
    if (b.dataset.mode === 'camera') b.disabled = !s.camera_ok && s.mode !== 'camera';
  });
}

/* 巡检工作流节点图：每一步都对应真实运行状态，跑通就亮，卡住就黄 */
function renderFlow(s, behaviorOn, trackOn) {
  const flow = $('flow');
  if (!flow) return;
  const nodes = {};
  flow.querySelectorAll('.flow-node').forEach((n) => { nodes[n.dataset.k] = n; });

  const paint = (k, state, text) => {
    const n = nodes[k];
    if (!n) return;
    n.classList.toggle('on', state === 'on');
    n.classList.toggle('warn', state === 'warn');
    const small = n.querySelector('small');
    if (small && text != null && small.textContent !== text) small.textContent = text;
  };

  const modelOn = behaviorOn || trackOn;
  const present = s.deer_present === true;
  const objects = s.objects ?? 0;
  const eat = s.eat_sec ?? 0;
  const drink = s.drink_sec ?? 0;
  const notify = s.notify || {};
  const notifyOn = !!notify.enabled;
  const analysisOn = Object.keys(s.analysis || {}).length > 0;
  const frames = s.frame ?? 0;
  const fps = s.read_fps ?? 0;

  // 01 启动巡检
  paint('start', s.running ? 'on' : '',
    s.running
      ? (s.mode === 'camera' ? '实时摄像头' : (s.mode === 'demo' ? '演示素材流' : '已启动'))
      : '待机');

  // 02 采集画面
  if (fps > 0) paint('capture', 'on', `${fmt(fps, 0)} FPS · ${s.width || '--'}×${s.height || '--'}`);
  else paint('capture', s.running ? 'warn' : '', s.running ? '无信号' : '--');

  // 03 端侧识别
  if (modelOn) paint('detect', 'on', `${s.model || 'ONNX'} · ${fmt(s.infer_ms, 0)}ms`);
  else paint('detect', 'warn', '模型未启用');

  // 04 鹿在场确认
  if (present) paint('presence', 'on', `确认 ${s.deer_count ?? 0} 头`);
  else paint('presence', modelOn ? 'warn' : '', modelOn ? '未确认到鹿' : '待判定');

  // 05 行为判定
  if (present && (objects > 0 || eat > 0 || drink > 0)) {
    paint('behavior', 'on', `采食 ${fmt(eat, 1)}s · 饮水 ${fmt(drink, 1)}s`);
  } else {
    paint('behavior', '', present ? '暂无采食/饮水' : '待判定');
  }

  // 06 分级预警
  const channel = notify.channel === 'dingtalk' ? '钉钉'
    : notify.channel === 'wecom' ? '企业微信'
      : notify.channel === 'serverchan' ? 'Server酱' : 'Webhook';
  paint('alert', notifyOn ? 'on' : '', notifyOn ? `${channel}已开启` : '未开启');

  // 07 AI 解读
  paint('ai', analysisOn ? 'on' : '', analysisOn ? '画面解析中' : '未启用');

  // 08 归档统计
  paint('archive', frames > 0 ? 'on' : '', frames > 0 ? `${frames} 帧 · ${fmt(s.uptime, 0)}s` : '0 帧');

  // 前一步跑通，这段连接线也跟着亮
  const order = ['start', 'capture', 'detect', 'presence', 'behavior', 'alert', 'ai', 'archive'];
  flow.querySelectorAll('.flow-arrow').forEach((a, i) => {
    const prev = nodes[order[i]];
    a.classList.toggle('hot', !!prev && prev.classList.contains('on'));
  });
}

/* 鹿在场徽标：没确认到鹿时明确告诉现场"AI/推送已暂停"，而不是静悄悄什么都不出 */
function syncDeerTag(s, modelOn) {
  const el = $('deerTag');
  if (!el) return;
  if (!modelOn) { el.hidden = true; return; }
  el.hidden = false;
  if (s.deer_present === true) {
    el.textContent = `确认鹿 ${s.deer_count ?? 0} 头`;
    el.classList.add('on');
    el.title = `最高置信度 ${fmt(s.deer_conf, 2)} · 形状分 ${fmt(s.deer_shape, 2)}`;
  } else {
    el.textContent = '画面无鹿 · AI/推送已暂停';
    el.classList.remove('on');
    el.title = s.deer_idle_sec ? `已 ${fmt(s.deer_idle_sec, 0)} 秒没确认到鹿` : '模型还没确认到鹿';
  }
}

/* 视频解析按钮：无鹿时显示"等待鹿入镜"，避免现场以为卡住了 */
function syncAnalysisPill() {
  const pill = $('analysisToggle');
  if (!pill || !pill.querySelector('span')) return;
  const on = !!state.analysisOn[analysisPick];
  if (!on) { pill.classList.remove('wait'); return; }
  const interval = (state.visionStatus && state.visionStatus.interval) || 25;
  const waiting = !!state.status && state.status.deer_present === false;
  pill.querySelector('span').textContent = waiting
    ? '等待鹿入镜 · 暂停解析'
    : `解析中 · 每 ${interval}s`;
  pill.classList.toggle('wait', waiting);
}

/* ---------------- 事件流 ---------------- */
async function pollEvents() {
  if (sys.halted) return;
  try {
    const d = await jget('/api/camera/events');
    const list = (d.events || []).slice();
    if (!list.length) return;
    const newest = Math.max(...list.map((e) => Number(e.t) || 0));
    if (!state.eventInit) {
      // 首次只对齐游标，不把上一轮的旧行为倒出来重播
      state.eventInit = true;
      state.lastEventT = newest;
      state.events = list;
      renderEvents();
      return;
    }
    const fresh = list.filter((e) => (Number(e.t) || 0) > state.lastEventT)
      .sort((a, b) => (Number(a.t) || 0) - (Number(b.t) || 0));
    if (!fresh.length) return;
    state.lastEventT = newest;
    state.events = list;
    renderEvents();
    fresh.forEach((e) => announceBehavior(e));
  } catch (e) { /* 忽略 */ }
}

/* 检测到采食/饮水 → 立刻用同一个声音播报（同类 4 秒冷却，避免刷屏） */
function announceBehavior(ev) {
  if (!ev || ev.kind !== 'ok') return;
  const m = String(ev.text || '').match(/检测到\s*(采食|饮水)[（(](\d+)\s*个目标[）)]/);
  if (!m) return;
  const action = m[1];
  const count = m[2];
  const now = Date.now();
  if (now - (state.behaviorSpeechAt[action] || 0) < 4000) return;
  state.behaviorSpeechAt[action] = now;
  if (state.busy) return;       // 用户正在提问时不插嘴
  const vs = window.DeerVoice && window.DeerVoice.getState();
  if (vs && vs.speaking) return; // 正在念回答时不打断
  sayBot(`检测到 ${count} 个目标在${action}。`, { meta: '行为播报' });
}

function renderEvents() {
  const box = $('eventList');
  const list = state.events.slice(0, 24);
  $('eventCount').textContent = state.events.length + ' 条';
  if (!list.length) { box.innerHTML = '<div class="event-empty">等待事件…</div>'; return; }
  box.innerHTML = list.map((e) => `
    <div class="event-item ${e.kind || 'info'}">
      <time>${e.clock || ''}</time><i class="dot"></i><span>${escapeHtml(e.text)}</span>
    </div>`).join('');
}

/* 清空实时事件流：后端缓存一起清，否则下次轮询会把旧事件又拉回来 */
async function clearEvents(btn) {
  try {
    await jpost('/api/camera/events/clear', {});
  } catch (e) { /* 后端异常也照清前端，按钮不能没反应 */ }
  state.events = [];
  state.lastEventT = Date.now() / 1000;   // 秒，与后端事件时间同单位
  renderEvents();
  if (btn) {
    btn.textContent = '已清空';
    setTimeout(() => { btn.textContent = '清空'; }, 1200);
  }
}

function pushLocalEvent(kind, text) {
  const d = new Date();
  const p = (n) => String(n).padStart(2, '0');
  const item = { kind, text, clock: `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`, t: Date.now() };
  if (state.events[0] && state.events[0].text === text && state.events[0].clock === item.clock) return;
  state.events.unshift(item);
  state.events = state.events.slice(0, 40);
  renderEvents();
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

/* ---------------- 视频解析（大模型按需启用后定时/手动解析） ---------------- */
async function pollVision() {
  if (sys.halted) return;
  try {
    const d = await jget('/api/vision/results?since=' + state.lastVisionId);
    const list = (d.results || []).slice().sort((a, b) => a.id - b.id);
    if (!state.visionInit) {
      // 首次拉取只对齐游标，避免把上一轮的旧结果一次性倒进对话
      state.visionInit = true;
      if (list.length) state.lastVisionId = list[list.length - 1].id;
      return;
    }
    list.forEach((r) => {
      state.lastVisionId = Math.max(state.lastVisionId, r.id);
      sayBot(r.text, {
        silent: true,       // 解析结果只上屏，不主动朗读，避免打断提问
        meta: `${r.model_name} · ${r.image_used ? '看图' : '数据'} · ${fmt(r.latency_ms, 0)}ms`,
      });
    });
  } catch (e) { /* 忽略 */ }
}

async function analyzeNow() {
  const pid = Object.keys(state.analysisOn || {})[0];
  if (!pid) {
    pushLocalEvent('warn', '先在模型矩阵里启用一个语言模型（如 DeepSeek-V4.1-Flash），再让它解析画面');
    return;
  }
  const btn = $('analyzeBtn');
  btn.disabled = true;
  try {
    const d = await jpost('/api/vision/analyze', { model: pid });
    if (!d.ok) pushLocalEvent('warn', '解析没成功：' + (d.error || '未知原因'));
  } catch (e) {
    pushLocalEvent('error', '解析请求失败：' + e.message);
  } finally {
    setTimeout(() => { btn.disabled = false; }, 600);
  }
}

/* ---------------- 模型矩阵（按需启用：不勾选就不运行） ---------------- */
async function loadModels() {
  try {
    const d = await jget('/api/llm/models');
    // 模型矩阵只保留两个训练好的端侧模型；语言模型放到下面「视频解析」一行里
    state.models = (d.models || []).filter((m) => m.kind === 'vision');
    $('modelCount').textContent = `${state.models.length} 个`;
  } catch (e) {
    $('modelCount').textContent = '加载失败';
  }
  await loadModelSwitches();
  if (window.DeerLLM) {
    await window.DeerLLM.loadModels();
    syncChatModel();
  }
  renderModels();
  renderAnalysisBar();
}

/* ---------------- 视频解析控制条（语言模型不占矩阵卡片） ---------------- */
let analysisPick = localStorage.getItem('deer.analysis.model') || 'deepseek-flash';

function analysisCandidates() {
  const list = (window.DeerLLM && window.DeerLLM.state.models) || [];
  return list.filter((m) => m.kind === 'llm' || m.kind === 'custom');
}

function renderAnalysisBar() {
  const sel = $('analysisModel');
  const pill = $('analysisToggle');
  if (!sel || !pill) return;
  const list = analysisCandidates();
  if (!list.length) {
    sel.innerHTML = '<option value="">无可用模型</option>';
    sel.disabled = true;
    pill.disabled = true;
    return;
  }
  sel.disabled = false;
  if (!list.some((m) => m.id === analysisPick)) analysisPick = list[0].id;
  sel.innerHTML = list.map((m) => {
    const tag = m.vision ? ' · 看图' : '';
    const un = m.available ? '' : '（不可用）';
    return `<option value="${m.id}" ${m.id === analysisPick ? 'selected' : ''}>${escapeHtml(m.name + tag + un)}</option>`;
  }).join('');
  const on = !!state.analysisOn[analysisPick];
  pill.classList.toggle('on', on);
  pill.setAttribute('aria-pressed', on ? 'true' : 'false');
  pill.querySelector('span').textContent = on ? '解析中' : '未启用';
  syncAnalysisPill();
  const cur = list.find((m) => m.id === analysisPick);
  pill.disabled = !on && !(cur && cur.available);
}

async function toggleAnalysis() {
  const list = analysisCandidates();
  const m = list.find((x) => x.id === analysisPick);
  if (!m) return;
  const on = !!state.analysisOn[m.id];
  if (!on && !m.available) {
    pushLocalEvent('warn', `${m.name} 暂不可用，先在「模型设置」里配置`);
    if (window.DeerLLM) window.DeerLLM.openSettings(m.id);
    return;
  }
  try {
    if (!on) {
      // 只保留一个解析模型，避免同时烧两份额度
      for (const pid of Object.keys(state.analysisOn || {})) {
        if (pid !== m.id) await jpost('/api/camera/models', { id: pid, enabled: false });
      }
    }
    const d = await jpost('/api/camera/models', { id: m.id, enabled: !on });
    if (!d.ok) {
      pushLocalEvent('warn', d.error || '视频解析开关失败');
      if (window.DeerLLM) window.DeerLLM.openSettings(m.id);
      return;
    }
    state.analysisOn = d.analysis || {};
    await loadModelSwitches();
    renderAnalysisBar();
  } catch (e) {
    pushLocalEvent('error', '视频解析开关失败：' + e.message);
  }
}

async function loadModelSwitches() {
  try {
    const d = await jget('/api/camera/models');
    state.modelsOn = d.models || {};
    state.analysisOn = d.analysis || {};
    state.visionStatus = d.vision || null;
  } catch (e) { /* 摄像头还没起来时忽略，稍后轮询会补上 */ }
}

const STATE_TXT = {
  running: '运行中', ready: '就绪', unauthorized: '鉴权失败', offline: '离线',
  unconfigured: '待配置', missing: '缺权重',
};

function syncChatModel() {
  if (!window.DeerLLM) return;
  const cur = window.DeerLLM.getCurrent();
  state.chatModel = cur.id;
  state.chatModelName = cur.name;
  renderModels();
}

function isOn(m) {
  if (m.kind === 'vision') return !!state.modelsOn[m.id];
  if (m.kind === 'rule') return true;
  return !!state.analysisOn[m.id];
}

function stateFor(m) {
  if (m.kind === 'rule') return { txt: '常驻', cls: 'ready' };
  if (isOn(m)) return { txt: m.kind === 'vision' ? '运行中' : '解析中', cls: 'ready' };
  if (m.kind === 'vision') {
    return m.available === false ? { txt: '缺权重', cls: 'off' } : { txt: '未启用', cls: 'off' };
  }
  const txt = STATE_TXT[m.state] || m.state;
  const cls = (m.state === 'ready' || m.state === 'running') ? 'ready'
    : (m.state === 'unauthorized' ? 'unauthorized' : 'off');
  return { txt, cls };
}

function renderModels() {
  const grid = $('modelGrid');
  const interval = (state.visionStatus && state.visionStatus.interval) || 25;
  grid.innerHTML = state.models.map((m) => {
    const s = stateFor(m);
    const switchable = m.kind === 'vision' || m.kind === 'llm' || m.kind === 'custom';
    const on = switchable && isOn(m);
    const sub = (m.kind === 'llm' && on)
      ? `每 ${interval} 秒${m.vision ? '看图' : '数据'}解析`
      : (m.task || m.desc || '');
    return `
      <div class="mcard ${m.kind} ${on ? 'on' : ''}" data-id="${m.id}" data-kind="${m.kind}" title="${escapeHtml(m.desc || '')}">
        <div class="mcard-top">
          <span class="mcard-name">${escapeHtml(m.name)}</span>
          ${switchable
            ? `<span class="mswitch ${on ? 'on' : ''}" role="switch" aria-checked="${on}" aria-label="启用 ${escapeHtml(m.name)}"><i></i></span>`
            : '<span class="mstate ready"><i></i>常驻</span>'}
        </div>
        <div class="mcard-sub">
          ${switchable ? `<span class="mstate ${s.cls}"><i></i>${s.txt}</span>` : ''}
          <em>${escapeHtml(m.params || '')}</em><span>·</span><span>${escapeHtml(sub)}</span>
        </div>
      </div>`;
  }).join('');

  grid.querySelectorAll('.mcard').forEach((card) => {
    card.addEventListener('click', (e) => {
      if (e.target.closest('.mswitch') || e.target.closest('.mcard')) {
        toggleModel(card.dataset.id, card.dataset.kind);
      }
    });
  });
}

async function toggleModel(id, kind) {
  const m = state.models.find((x) => x.id === id);
  if (!m) return;
  if (kind === 'rule') {
    pushLocalEvent('info', '决策核常驻在线，断网时的兜底，不需要开关');
    return;
  }
  const want = !isOn(m);
  if (want && m.available === false) {
    const why = m.warning || (kind === 'vision' ? '缺少 ONNX 权重文件' : '模型还没配置好');
    pushLocalEvent('warn', `${m.name} 暂不可用：${why}`);
    if (kind !== 'vision' && window.DeerLLM) window.DeerLLM.openSettings(id);
    return;
  }
  try {
    const d = await jpost('/api/camera/models', { id, enabled: want });
    if (!d.ok) {
      pushLocalEvent('warn', d.error || '启用失败');
      if (window.DeerLLM && kind !== 'vision') window.DeerLLM.openSettings(id);
      return;
    }
    if (d.models) state.modelsOn = d.models;
    if (d.analysis) state.analysisOn = d.analysis;
    await loadModelSwitches();
    renderModels();
  } catch (e) {
    pushLocalEvent('error', '模型开关失败：' + e.message);
  }
}

function syncModelStates(s) {
  if (!s) return;
  const models = s.models || {};
  const analysis = s.analysis || {};
  if (JSON.stringify(models) !== JSON.stringify(state.modelsOn)
      || JSON.stringify(analysis) !== JSON.stringify(state.analysisOn)) {
    state.modelsOn = models;
    state.analysisOn = analysis;
    if (s.vision) state.visionStatus = s.vision;
    renderModels();
    renderAnalysisBar();
  } else if (s.vision) {
    state.visionStatus = s.vision;
  }
}

/* ---------------- 对话 ---------------- */
function addMsg(role, text, meta) {
  const box = $('chat');
  const el = document.createElement('div');
  el.className = 'msg ' + (role === 'me' ? 'me' : 'bot');
  el.innerHTML = `
    <div class="avatar">${role === 'me' ? '🧑‍🌾' : '🦌'}</div>
    <div class="msg-body">
      <div class="bubble">${escapeHtml(text)}${meta ? `<span class="meta">${escapeHtml(meta)}</span>` : ''}</div>
    </div>`;
  box.appendChild(el);
  box.scrollTop = box.scrollHeight;
  return el;
}

function addTyping() {
  const box = $('chat');
  const el = document.createElement('div');
  el.className = 'msg bot';
  el.innerHTML = `<div class="avatar">🦌</div>
    <div class="msg-body"><div class="bubble typing"><i></i><i></i><i></i></div></div>`;
  box.appendChild(el);
  box.scrollTop = box.scrollHeight;
  return el;
}

/* ---------------- 语音（声线由 DeerVoice 统一锁定，不再每次重选） ---------------- */
let stopTimer = 0;
let ttsSpeaking = false;

/**
 * 语音工作流状态条：待唤醒 → 聆听 → 思考 → 回答 → 回到聆听
 * 现场只要看这一条，就知道小鹿当前在哪一步、能不能打断。
 */
function syncVoiceBar() {
  const bar = $('voiceBar');
  const text = $('voiceBarText');
  const stop = $('voiceStop');
  if (!bar || !text || !stop) return;
  const L = window.DeerListen;
  const s = L ? L.getState() : null;
  let stage = '';
  if (s && s.on) {
    if (ttsSpeaking) stage = 'speaking';
    else if (s.phase === 'thinking') stage = 'thinking';
    else if (s.phase === 'listening') stage = 'listening';
  }
  const labels = {
    listening: '正在聆听，请说…',
    thinking: '小鹿正在想…',
    speaking: '小鹿正在说话…',
  };
  bar.hidden = !stage;
  if (stage) bar.className = 'voice-bar ' + stage;
  text.textContent = labels[stage] || '';
  stop.hidden = stage !== 'speaking';
}

/** 停止按钮 + 朗读状态（onEnd 会关掉，另有 30 秒兜底） */
function setStopSpeak(on) {
  const btn = $('stopSpeak');
  ttsSpeaking = !!on;
  if (btn) btn.classList.toggle('speaking', !!on);
  if (window.DeerListen && window.DeerListen.setBusy) {
    window.DeerListen.setBusy(on ? 'speaking' : '');
  }
  syncVoiceBar();
  clearTimeout(stopTimer);
  if (on) stopTimer = setTimeout(() => setStopSpeak(false), 30000);
}

/** 立即闭嘴：打断当前朗读，口型和按钮一起复位（会话还在，可以接着问） */
function stopSpeaking() {
  if (window.DeerVoice) window.DeerVoice.cancel();
  else if (window.speechSynthesis) {
    try { speechSynthesis.cancel(); } catch (e) { /* 忽略 */ }
  }
  setStopSpeak(false);
}

function speak(text) {
  if (!state.ttsOn || !text) return;
  const body = String(text).replace(/[「」“”]/g, '');
  if (window.DeerVoice) {
    setStopSpeak(true);
    const ok = window.DeerVoice.speak(body, { onEnd: () => setStopSpeak(false) });
    if (!ok) setStopSpeak(false);
    return;
  }
  // 极端兜底：DeerVoice 未加载时仍保证能出声
  if (!window.speechSynthesis) return;
  try {
    speechSynthesis.cancel();
    const u = new SpeechSynthesisUtterance(body);
    u.lang = 'zh-CN'; u.rate = 1.05; u.pitch = 1.15; u.volume = 1.0;
    u.onend = () => setStopSpeak(false);
    setStopSpeak(true);
    speechSynthesis.speak(u);
  } catch (e) { setStopSpeak(false); /* 静默失败 */ }
}

/* ---------------- 本地规则核 ---------------- */
function localAnswer(q, s) {
  const ql = (q || '').toLowerCase();
  if (!s || !s.running) {
    return '摄像头这会儿还没接上呢，你先让我把眼睛睁开——等首帧进来，我再跟你唠现场情况。';
  }
  const live = s.mode === 'camera';
  const src = live ? '摄像头' : '素材兜底流';
  const obj = s.objects ?? 0, act = s.active ?? 0;

  if (/硬件|跑得动|性能|延迟|cpu|算力|卡不卡/.test(ql)) {
    return `我这套是纯本地跑的：${src}进画面，ONNX Runtime 在 CPU 上推理，一帧大约 ${fmt(s.infer_ms, 0)} 毫秒，读取帧率 ${fmt(s.read_fps, 0)} 帧，不吃显卡、也不联外网。硬件就一台普通电脑加一个 USB 摄像头，成本压得很低，现场断网也能转。`;
  }
  if (/模型|用的哪个|什么模型|大脑|几个模型/.test(ql)) {
    return `我脑子里装了一排：端侧的「决策核」离线即答、零延迟；要更会聊天，能切到 Qwen、DeepSeek，还有你们自己的行业模型——右边模型矩阵你点一下就换。视觉这边是「鹿眸·视界」，专认采食和饮水两类行为。`;
  }
  if (/几头|几只|几个目标|多少头|头数|数量|检测到|识别到|检测出|框出|画面里|这段|视频|镜头/.test(ql)) {
    if (obj === 0) {
      return `这段${src}里模型暂时没框出目标——可能画面前没鹿、距离远，或者只是站着休息。你把鹿或采食的画面往镜头前一放，我立马就能框出来。`;
    }
    return `这段${src}里模型框出 ${obj} 个目标、${act} 头在活动，推理 ${fmt(s.infer_ms, 0)} 毫秒一帧。这些数都是端侧 ONNX 逐帧算的，不是预先写好的。`;
  }
  if (/简报|总结|汇报|日报|写一份/.test(ql)) {
    return `【现场巡检简报】\n画面来源：${src}，${s.width}×${s.height}；当前检测到 ${obj} 个目标、${act} 头活跃；累计采食 ${fmt(s.eat_sec, 1)} 秒、饮水 ${fmt(s.drink_sec, 1)} 秒；端侧推理 ${fmt(s.infer_ms, 0)} 毫秒/帧，已连续运行 ${fmt(s.uptime, 0)} 秒。以上都是模型在本机逐帧算出来的，没有一个是编的。`;
  }
  if (/情况|现状|怎么样|在干嘛|有没有鹿|状态/.test(ql)) {
    if (obj === 0) {
      return `这会儿${src}里没认出采食或饮水的目标——要么画面前没鹿，要么它只是站着歇着。我盯的是行为，不是"有没有鹿"，所以显示 0 是正常的。你把鹿或者采食的画面往镜头前一放，我立马就能框出来。`;
    }
    return `现在画面里 ${obj} 个目标、${act} 头在动，累计采食 ${fmt(s.eat_sec, 1)} 秒、饮水 ${fmt(s.drink_sec, 1)} 秒，推理延迟 ${fmt(s.infer_ms, 0)} 毫秒。眼下没瞧出啥不对劲的，要真有异常我会亮告警。`;
  }
  return `你问的「${q}」，我照着现场给你说：${src} ${s.width}×${s.height}，${obj} 个目标、${act} 头活跃，推理 ${fmt(s.infer_ms, 0)} 毫秒一帧。想听细的，你点下面那几个快捷问题，我都按真实数据答。`;
}

/* ---------------- 对话主流程 ---------------- */
const QUICK_TEXT = {
  status: '现在什么情况',
  hardware: '硬件跑得动吗',
  model: '你用的哪个模型',
  summary: '生成巡检简报',
  kbBehavior: '梅花鹿采食行为识别用的是什么算法？',
  kbIndustry: '吉林省梅花鹿养殖规模有多大？',
};

const KNOWLEDGE_RE = /知识库|论文|文献|研究|报告|政策|补贴|申报|产业|发展趋势|吉林省|表型|品种|鹿茸|疾病|疫病|繁育|饲喂|营养|标准|算法|准确率|识别率|YOLO|数据增强|智能养殖|养殖规模|产值|市场/;
// 画面/视频/检测结果类问题 → 一律用本地真实识别数据回答
const LIVE_RE = /画面|镜头|这一帧|当前帧|视频|这段|检测结果|识别结果|检测到|识别到|几个目标|目标数|几头|几只|头数|检测框|识别框|帧率|延迟|每帧|推理耗时|在干嘛|干什么|什么情况|现场情况|现在情况|情况怎么样|情况咋样|采食时长|饮水时长|活跃|硬件|跑得动|简报|巡检简报|重跑|录屏|你用的哪个模型|用的哪个模型/;

function liveContext() {
  const s = state.status;
  if (!s) return { module: '硬件实时演示' };
  return {
    module: '硬件实时演示',
    mode: s.mode, width: s.width, height: s.height,
    objects: s.objects, active: s.active,
    eat_sec: s.eat_sec, drink_sec: s.drink_sec,
    infer_ms: s.infer_ms, read_fps: s.read_fps, uptime: s.uptime,
  };
}

async function ask(q, opts) {
  if (state.busy) return;
  const text = (QUICK_TEXT[q] || q || '').trim();
  if (!text) return;
  addMsg('me', text);

  const s = state.status;
  const LLM = window.DeerLLM;
  const model = LLM ? LLM.getCurrent() : null;
  const isRule = !model || !LLM || model.id === LLM.RULE_ID;
  const fromVoice = !!(opts && opts.voice);
  const site = LIVE_RE.test(text);
  const knowledge = !site && KNOWLEDGE_RE.test(text);

  // 现场问题 / 离线决策核兼非知识问题：本地规则答，零延迟
  // 语音提问例外：有可用大模型就交给它组织语言（数字仍由端侧数据提供），听起来自然得多
  if (!LLM || (!fromVoice && site) || (isRule && !knowledge)) {
    state.busy = true;
    const typing = addTyping();
    await sleep(420);
    typing.remove();
    sayBot(localAnswer(text, s));
    state.busy = false;
    return;
  }

  // 知识问题：知识库优先，模型不可用时给原文摘录
  state.busy = true;
  const typing = addTyping();
  try {
    const d = await LLM.chat({
      model: isRule ? LLM.RULE_ID : model.id,
      kbOnly: isRule,
      question: text,
      context: liveContext(),
    });
    typing.remove();
    if (d && d.mode === 'rule') {
      sayBot(localAnswer(text, s));
    } else if (d && d.ok && d.reply) {
      const used = d.mode === 'kb-extract' ? '知识库原文 · 大模型暂不可用'
        : `${d.model || (model && model.name) || ''} · ${fmt(d.latency_ms, 0)}ms${d.kb && d.kb.hit ? ' · 知识库命中' : ''}`;
      sayBot(d.reply, { meta: used, sources: d.sources, mode: d.mode });
      if (d.mode === 'kb-extract') pushLocalEvent('warn', '大模型暂不可用，已用知识库原文作答');
    } else if (d && d.code === 'UNCONFIGURED') {
      sayBot('我还没接到大模型上——点我名字旁边的下拉进「模型设置」，把地址填好，我立刻就能用。');
      LLM.openSettings(d.provider);
    } else {
      sayBot(`大模型没调通（${(d && d.error) || '未知原因'}），我先用离线决策核答：${localAnswer(text, s)}`);
    }
  } catch (e) {
    typing.remove();
    sayBot('网络这边出了点岔子，我先用离线决策核顶一下：' + localAnswer(text, s));
  }
  state.busy = false;
}

function sayBot(text, opt = {}) {
  const el = addMsg('bot', text, opt.meta);
  if (opt.sources && opt.sources.length && window.DeerLLM) {
    window.DeerLLM.renderSources(el.querySelector('.msg-body'), {
      sources: opt.sources,
      mode: opt.mode,
    });
  }
  if (!opt.silent) speak(text);
  return el;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function jpost(url, body) {
  const r = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  return r.json();
}

/* ---------------- 模型设置 / 绑定 ---------------- */
function openModelSettings(pid) {
  if (window.DeerLLM) window.DeerLLM.openSettings(pid || state.chatModel);
}

function bind() {
  $('composer').addEventListener('submit', (e) => {
    e.preventDefault();
    const v = $('input').value;
    $('input').value = '';
    ask(v);
  });
  $('quick').addEventListener('click', (e) => {
    const b = e.target.closest('.chip');
    if (b) ask(b.dataset.q);
  });
  $('cfgBtn').addEventListener('click', () => openModelSettings());
  $('analyzeBtn').addEventListener('click', analyzeNow);
  $('eventClear').addEventListener('click', (e) => clearEvents(e.currentTarget));
  $('stopSpeak').addEventListener('click', stopSpeaking);
  $('voiceStop').addEventListener('click', stopSpeaking);
  $('notifyBtn').addEventListener('click', openNotify);
  $('notifyClose').addEventListener('click', () => { $('notifyModal').hidden = true; });
  $('notifySave').addEventListener('click', () => saveNotify(false));
  $('notifyTest').addEventListener('click', testNotify);
  $('notifyChannel').addEventListener('change', (e) => {
    $('notifySecret').placeholder = notifyPlaceholder(e.target.value);
  });
  $('notifyModal').addEventListener('click', (e) => {
    if (e.target.id === 'notifyModal') e.currentTarget.hidden = true;
  });
  $('analysisToggle').addEventListener('click', toggleAnalysis);
  $('analysisModel').addEventListener('change', async (e) => {
    const prev = analysisPick;
    const next = e.target.value;
    const wasOn = !!state.analysisOn[prev];
    analysisPick = next;
    try { localStorage.setItem('deer.analysis.model', next); } catch (err) { /* noop */ }
    if (wasOn && next !== prev) {
      try {
        await jpost('/api/camera/models', { id: prev, enabled: false });
        const d = await jpost('/api/camera/models', { id: next, enabled: true });
        if (!d.ok) pushLocalEvent('warn', d.error || '切换解析模型失败');
        await loadModelSwitches();
      } catch (err) {
        pushLocalEvent('warn', '切换解析模型失败：' + err.message);
      }
    }
    renderAnalysisBar();
  });
  $('flowBtn').addEventListener('click', () => {
    // 用静态路径：不依赖后端新增路由，服务没重启也能直接打开
    window.open('/static/flow.html', '_blank', 'noopener');
  });
  $('fsBtn').addEventListener('click', () => {
    if (!document.fullscreenElement) document.documentElement.requestFullscreen?.();
    else document.exitFullscreen?.();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'F11') { e.preventDefault(); $('fsBtn').click(); }
    if (e.key === 'Escape' && !$('powerModal').hidden) closePower();
  });

  // 安全关闭：二次确认 + 等资源真正释放
  $('powerBtn').addEventListener('click', openPower);
  $('powerKeep').addEventListener('click', closePower);
  $('powerCancel').addEventListener('click', closePower);
  $('powerOk').addEventListener('click', doShutdown);
  $('powerModal').addEventListener('click', (e) => { if (e.target.id === 'powerModal') closePower(); });
  document.querySelectorAll('.src-btn').forEach((b) => {
    b.addEventListener('click', async () => {
      const mode = b.dataset.mode;
      if (mode === state.status?.mode) return;
      b.disabled = true;
      try {
        await jget('/api/camera/source?mode=' + mode);
        pushLocalEvent('info', mode === 'camera' ? '画面源：实时摄像头' : '画面源：演示素材流（用于展示检测）');
      } catch (e) {
        pushLocalEvent('error', '画面源切换失败');
      }
      setTimeout(() => { b.disabled = false; pollStatus(); }, 1200);
    });
  });

  $('demoPick').addEventListener('change', async (e) => {
    const idx = Number(e.target.value);
    const label = e.target.selectedOptions[0] ? e.target.selectedOptions[0].textContent : `第 ${idx + 1} 段`;
    try {
      await jpost('/api/camera/demo', { index: idx });
      pushLocalEvent('info', '演示流切到：' + label);
      setTimeout(pollStatus, 400);
    } catch (err) {
      pushLocalEvent('error', '演示视频切换失败：' + err.message);
    }
  });
}

/* ---------------- 系统生命周期：状态 / 安全关闭 ---------------- */
const sys = { base: 0, halted: false, info: null };

function fmtDur(sec) {
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  const mm = String(m).padStart(2, '0');
  const ss = String(s).padStart(2, '0');
  return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

function renderUptime() {
  if (!sys.base) return;
  $('sysUptime').textContent = '运行 ' + fmtDur((Date.now() - sys.base) / 1000);
}
setInterval(renderUptime, 1000);

async function pollSystem() {
  if (sys.halted) return;
  try {
    const s = await jget('/api/system/status');
    sys.info = s;
    sys.base = Date.now() - (s.uptime || 0) * 1000;
    renderUptime();
    const chip = $('sysChip');
    chip.classList.toggle('booting', s.phase === 'booting');
    chip.classList.toggle('down', s.phase === 'degraded');
    chip.title = `pid ${s.pid} · 端口 ${s.port} · v${s.version} · ${s.started_text || ''}`;
  } catch (e) {
    $('sysChip').classList.add('down');
  }
}

function openPower() {
  $('powerState').textContent = '';
  $('powerOk').disabled = false;
  $('powerKeep').disabled = false;
  $('powerModal').hidden = false;
}
function closePower() { $('powerModal').hidden = true; }

async function doShutdown() {
  const okBtn = $('powerOk');
  const keepBtn = $('powerKeep');
  okBtn.disabled = true;
  keepBtn.disabled = true;
  sys.halted = true;              // 立刻停轮询，关闭过程中不再刷连接错误
  $('powerState').textContent = '正在停止采集…';

  try {
    await jget('/api/system/shutdown', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason: 'power-button' }),
    });
  } catch (e) { /* 进程可能已先退出 */ }

  // 等端口真正关闭，避免页面停在半死状态
  let alive = true;
  for (let i = 0; i < 24; i++) {
    await new Promise((r) => setTimeout(r, 400));
    try { await jget('/api/system/ping'); } catch (e) { alive = false; break; }
    $('powerState').textContent = `正在释放摄像头与端口… ${((i + 1) * 0.4).toFixed(1)}s`;
  }

  if (alive) {
    // 没关掉：恢复现场，给出可执行的提示，而不是假装成功
    sys.halted = false;
    okBtn.disabled = false;
    keepBtn.disabled = false;
    $('powerState').textContent = '关闭超时，服务仍在运行';
    return;
  }

  $('powerModal').hidden = true;
  $('shutdownScreen').hidden = false;
  document.title = '已安全关闭 · 鹿眸智牧';
}

/* ---------------- 语音唤醒：说「小鹿小鹿」直接提问 ---------------- */
function initVoiceWake() {
  const btn = $('micBtn');
  const L = window.DeerListen;
  if (!btn || !L) return;

  if (!L.supported()) {
    btn.disabled = true;
    btn.title = '当前浏览器不支持语音识别（建议用 Edge / Chrome 打开大屏）';
    return;
  }

  L.onWake(() => {
    pushLocalEvent('info', '语音唤醒 · 小鹿在听');
    sayBot('我在，您说。', { meta: '语音唤醒' });
  });

  L.onCommand(async (text) => {
    pushLocalEvent('info', `语音提问：${text}`);
    if (L.setBusy) L.setBusy('thinking');
    try {
      await ask(text, { voice: true });
    } catch (e) {
      pushLocalEvent('warn', '语音问答出错：' + e.message);
    } finally {
      if (L.setBusy) L.setBusy('');
    }
  });

  let wasCapturing = false;
  L.onState((s) => {
    if (wasCapturing && !s.capturing) {
      pushLocalEvent('info', '语音会话结束，再喊「小鹿小鹿」就能接着问');
    }
    wasCapturing = !!s.capturing;
    btn.classList.toggle('on', s.on);
    btn.classList.toggle('listening', s.on && s.phase === 'listening');
    btn.setAttribute('aria-pressed', s.on ? 'true' : 'false');
    if (s.error) {
      pushLocalEvent('warn', s.error);
      btn.title = s.error;
    } else {
      btn.title = s.on
        ? '语音唤醒：开 · 说「小鹿小鹿」叫我（点一下关闭）'
        : '语音唤醒：关（点一下开启，之后说「小鹿小鹿」叫我）';
    }
    syncVoiceBar();
  });

  btn.addEventListener('click', () => {
    const on = L.toggle();
    pushLocalEvent('info', on ? '语音唤醒已开启：说「小鹿小鹿」叫我' : '语音唤醒已关闭');
  });
}

async function greet() {
  // 被「鹿脸唤醒」叫醒的：先把这件事讲出来，再自报家门
  let wake = null;
  try { wake = await jget('/api/wake'); } catch (e) { /* 无记录就走常规开场 */ }
  if (wake && wake.active) {
    pushLocalEvent('ok', `鹿脸唤醒 · 置信度 ${wake.conf ?? '-'} · ${wake.time || ''}`);
    sayBot('哎？镜头里有鹿——我自己就醒了。小鹿在，随时可以开始巡检。', { silent: true });
    return;
  }

  let s = null;
  try { s = await jget('/api/system/status'); } catch (e) { /* 用默认话术 */ }
  const cam = s?.camera || {};
  const bad = (s?.selfcheck || []).filter((c) => !c.ok);
  const camTxt = cam.running
    ? (cam.mode === 'camera' ? '摄像头已接上' : '摄像头就绪，当前走演示素材流')
    : '画面源稍后接入';
  const modelTxt = s?.models?.onnx ? `${s.models.onnx} 个视觉模型在线` : '视觉模型加载中';
  const warn = bad.length ? `，不过 ${bad.map((c) => c.label).join('、')} 有点情况` : '';
  sayBot(`系统自检完成：${camTxt}，${modelTxt}${warn}。我是小鹿，这儿的巡检官。`
    + '模型矩阵默认都关着，您点哪张卡，我就加载哪个模型；选了 DeepSeek 还能让它看画面讲情况。', { silent: true });
}

/* ---------------- 启动 ---------------- */
async function boot() {
  bind();
  initVoiceWake();
  if (EMBED) document.documentElement.classList.add('embed');
  if (window.DeerLLM) {
    window.DeerLLM.createSelector($('agentModelHost'), {
      onSelect: () => {
        syncChatModel();
        pushLocalEvent('info', `对话模型已切换：${state.chatModelName}`);
      },
    });
  }
  attachStream();
  // 先放开摄像头（幂等）
  jget('/api/camera/start').catch(() => {});
  await loadModels();
  pollStatus();
  setInterval(pollStatus, 900);
  pollEvents();
  setInterval(pollEvents, 1500);
  pollVision();
  setInterval(pollVision, 2500);
  pollSystem();
  setInterval(pollSystem, 4000);

  // 开场：先自检，再开口（文字提示保留，不自动朗读）
  setTimeout(greet, 1100);

  if (window.DeerVoice) window.DeerVoice.warmup();
}

boot();
