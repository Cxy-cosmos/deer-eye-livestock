/* 鹿眸智牧 · 智慧鹿场 AI 巡检指挥中心
   前端播放调度器 + 三块视图 + AI 巡检官规则问答引擎
   全部接口本地 Flask，零外部依赖。所有播报基于 /api 真实识别数据生成。 */
(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const state = {
    videos: [], current: null, meta: null,
    index: 0, frames: 0, fps: 20,
    playing: false, speed: 1, conf: 0.35,
    map0: '采食 eating', map1: '饮水 drinking', mapMode: 'default',
    seq: 0, lastResult: null,
    trailHistory: new Map(),     // track_id -> [{frame,x,y}]（仅轨迹视频用）
    trailClearedAt: -1,          // 清空拖尾时的帧号，-1 表示未清空
    accTime: 0, lastTs: 0, fpsMeasured: 0, frameCount: 0, fpsTs: 0,
    requesting: false, preprocess: false,
    totalFramesScanned: 0,       // 本场累计巡检帧（KPI 用）
    peakObjects: 0,              // 同帧目标数峰值（本场概览用）
    confSum: 0, confCount: 0,    // 主目标置信度累计，用于算平均值
    alertOn: false,              // 主动巡检告警态（当前帧无采食/饮水行为，active=0）
    playBroadcastArmed: false,   // 按下播放后待发一次"开播播报"
    playStartedAt: 0,            // 本次播放开始时间（行为播报避开开场白）
    behaviorPrev: { eat: false, drink: false },
    behaviorAnnounced: { eat: false, drink: false },
    behaviorNotified: { eat: false, drink: false },
    trackNotified: false,
    behaviorSpeechAt: { eat: 0, drink: 0 },
  };

  const TRAIL_COLORS = ['#2fd8a0', '#f0c060', '#5ec8f0', '#f2655a',
                        '#b39cf5', '#34d67f', '#fb923c', '#ec4899'];
  const colorOf = (id) => TRAIL_COLORS[Number(id) % TRAIL_COLORS.length];

  /* ---------- 工具 ---------- */
  function qs(extra) {
    const p = new URLSearchParams({
      video: state.current ? state.current.id : '',
      index: String(state.index),
      conf: String(state.conf),
      map0: state.map0, map1: state.map1,
    });
    if (extra) Object.entries(extra).forEach(([k, v]) => p.set(k, String(v)));
    return p.toString();
  }
  const pad = (n, w) => String(Math.max(0, Math.floor(n))).padStart(w, '0');
  function timecode(frame, fps) {
    const sec = Math.floor(frame / Math.max(fps, 1));
    return `${pad(Math.floor(sec / 60), 2)}:${pad(sec % 60), 2}`;
  }
  /** 画面时长（秒）-> mm:ss；上限为视频总时长，不产生越界数值 */
  function formatDuration(seconds) {
    const total = Math.max(0, Math.floor(Number(seconds) || 0));
    return `${pad(Math.floor(total / 60), 2)}:${pad(total % 60, 2)}`;
  }
  function setRangeFill(el) {
    const min = Number(el.min || 0), max = Number(el.max || 100);
    const pct = ((Number(el.value) - min) / Math.max(max - min, 1)) * 100;
    el.style.setProperty('--fill', pct.toFixed(1) + '%');
  }
  function bump(el) {
    el.classList.remove('bump');
    void el.offsetWidth;
    el.classList.add('bump');
  }

  /* ================= 巡检动态 + 本场概览（左侧下方） ================= */
  const PULSE_MAX = 40;
  const pulseAt = { eat: 0, drink: 0, track: 0 };

  /** 追加一条现场动态：kind = ok / info / warn */
  function logPulse(kind, title, detail) {
    const list = $('pulseList');
    if (!list) return;
    const placeholder = $('pulseEmpty');
    if (placeholder) placeholder.remove();
    const d = new Date();
    const li = document.createElement('li');
    li.className = 'pulse-item ' + (kind || 'info');

    const line = document.createElement('div');
    line.className = 'pulse-line';
    const dot = document.createElement('i');
    dot.className = 'pulse-dot';
    line.appendChild(dot);

    const body = document.createElement('div');
    body.className = 'pulse-body';
    const t = document.createElement('time');
    t.textContent = `${pad(d.getHours(), 2)}:${pad(d.getMinutes(), 2)}:${pad(d.getSeconds(), 2)}`;
    const b = document.createElement('b');
    b.textContent = title || '';
    const s = document.createElement('span');
    s.textContent = detail || '';
    body.append(t, b, s);

    li.append(line, body);
    // 用户正翻看历史时，新条目插到顶部不要把视线顶走
    const keepTop = list.scrollTop;
    list.prepend(li);
    if (keepTop > 0) list.scrollTop = keepTop + li.offsetHeight;
    while (list.children.length > PULSE_MAX) list.lastElementChild.remove();
    updatePulseNav();
  }

  /** 刷新条数徽标与上/下翻页按钮的可用状态 */
  function updatePulseNav() {
    const list = $('pulseList');
    if (!list) return;
    const countEl = $('pulseCount');
    if (countEl) {
      const real = list.querySelectorAll('.pulse-item:not(#pulseEmpty)').length;
      countEl.textContent = `${real} 条`;
    }
    const older = $('btnPulseOlder');
    const newer = $('btnPulseNewer');
    if (older) older.disabled = list.scrollTop + list.clientHeight >= list.scrollHeight - 2;
    if (newer) newer.disabled = list.scrollTop <= 2;
  }

  /** dir>0 往更早的记录翻一屏；dir<0 回到最新 */
  function pagePulse(dir) {
    const list = $('pulseList');
    if (!list) return;
    if (dir > 0) list.scrollBy({ top: Math.max(52, list.clientHeight * 0.82), behavior: 'smooth' });
    else list.scrollTo({ top: 0, behavior: 'smooth' });
  }

  /** 清空巡检动态：留一条占位说明，避免清完一片空白让人以为坏了 */
  function clearPulse() {
    const list = $('pulseList');
    if (!list) return;
    list.textContent = '';

    const li = document.createElement('li');
    li.className = 'pulse-item info';
    li.id = 'pulseEmpty';

    const line = document.createElement('div');
    line.className = 'pulse-line';
    const dot = document.createElement('i');
    dot.className = 'pulse-dot';
    line.appendChild(dot);

    const body = document.createElement('div');
    body.className = 'pulse-body';
    const t = document.createElement('time');
    t.textContent = '--:--:--';
    const b = document.createElement('b');
    b.textContent = '记录已清空';
    const s = document.createElement('span');
    s.textContent = '点播放继续巡检，新的现场动态会重新记在这里';
    body.append(t, b, s);

    li.append(line, body);
    list.appendChild(li);
    list.scrollTop = 0;
    updatePulseNav();
  }

  /** 本场概览四项指标：巡检帧 / 目标峰值 / 平均置信度 / 推理耗时 */
  function updateOverview(r, dets, top) {
    const set = (id, text) => {
      const el = $(id);
      if (el && el.textContent !== text) el.textContent = text;
    };
    set('ovFrames', state.totalFramesScanned.toLocaleString());
    if (dets.length > state.peakObjects) state.peakObjects = dets.length;
    set('ovPeak', String(state.peakObjects));
    if (top) { state.confSum += Number(top.conf) || 0; state.confCount += 1; }
    if (state.confCount) set('ovConf', ((state.confSum / state.confCount) * 100).toFixed(1));
    const ms = r && r.timing && r.timing.avg_ms;
    set('ovMs', ms ? String(Math.round(ms)) : '--');
    if (state.current) {
      const label = `${state.current.group} · ${state.current.name}`;
      set('ovSource', label);
    }
  }

  /* ================= 实时时钟 ================= */
  function startClock() {
    const tickClock = () => {
      const d = new Date();
      const wk = ['日', '一', '二', '三', '四', '五', '六'][d.getDay()];
      $('clockDate').textContent = `${d.getFullYear()}-${pad(d.getMonth() + 1, 2)}-${pad(d.getDate(), 2)} 周${wk}`;
      $('clockTime').textContent = `${pad(d.getHours(), 2)}:${pad(d.getMinutes(), 2)}:${pad(d.getSeconds(), 2)}`;
    };
    tickClock();
    setInterval(tickClock, 1000);
  }

  /* ---------- 初始化 ---------- */
  async function init() {
    window.__frameError = (img) => {
      img.style.visibility = 'hidden';
      $('screenLoading').style.display = 'flex';
      $('screenLoading').textContent = '画面加载失败，请点击「重新推理」或刷新页面';
    };
    startClock();
    bindControls();
    bindAgent();
    initVoiceWake();
    bindModules();
    initAgentModel();
    setRangeFill($('confRange'));
    setRangeFill($('seekRange'));
    try {
      const res = await fetch('/api/manifest');
      const data = await res.json();
      state.videos = data.videos || [];
      state.conf = data.defaults ? data.defaults.conf : 0.35;
      $('confRange').value = state.conf;
      $('confText').textContent = Number(state.conf).toFixed(2);
      setRangeFill($('confRange'));
      renderLights(data);
      renderCards();
      $('stripHint').textContent = `${state.videos.length} 段视频 · ${data.runtime.device} · 模型随包加载`;
      $('footDevice').textContent = `推理设备：${data.runtime.device}`;
      $('kpiEngine').textContent = data.runtime.device.indexOf('CPU') >= 0 ? 'ONNX·CPU' : 'ONNX';
      logPulse('ok', '巡检系统已就绪',
        `${state.videos.length} 段素材 · ${data.runtime.device} · 模型随包加载`);
      if (state.videos.length) await selectVideo(state.videos[0].id);
      else $('screenLoading').textContent = '未发现演示素材，请检查包内 素材/ 与 models/ 目录';
    } catch (e) {
      $('screenLoading').textContent = '后端未就绪：' + e.message;
      $('stripHint').textContent = '加载失败';
    }
    requestAnimationFrame(tick);
    updatePulseNav();
    window.addEventListener('resize', resizeCanvas);
    window.addEventListener('resize', updatePulseNav);
  }

  function renderLights(data) {
    const models = data.models || [];
    const behavior = models.find((m) => m.key === '行为');
    const track = models.find((m) => m.key === '轨迹');
    const setLight = (id, ok, text) => {
      const el = $(id);
      el.classList.toggle('on', !!ok);
      el.classList.toggle('warn', !ok);
      el.querySelector('span').textContent = text;
    };
    setLight('lightBehavior', behavior && behavior.ready, behavior && behavior.ready ? '行为模型已加载' : '行为模型缺失');
    setLight('lightTrack', track && track.ready, track && track.ready ? '轨迹模型已加载' : '轨迹模型缺失');
    setLight('lightDevice', true, data.runtime.device + (data.runtime.torch_loaded ? ' (含 torch)' : ''));
  }

  function renderCards() {
    const box = $('videoCards');
    box.innerHTML = '';
    state.videos.forEach((v, i) => {
      const btn = document.createElement('button');
      btn.className = 'video-card' + (state.current && state.current.id === v.id ? ' active' : '');
      btn.dataset.id = v.id;
      const isTrack = v.group_key === '轨迹';
      btn.innerHTML = `
        <div class="vc-top">
          <span class="vc-group ${isTrack ? 'track' : ''}">${v.group}</span>
          <span class="vc-index">素材 ${pad(i + 1, 2)}</span>
        </div>
        <span class="vc-name">${v.name}</span>
        <div class="vc-meta">
          <span><i>${v.width}×${v.height}</i></span>
          <span><i>${v.fps}</i> fps</span>
          <span><i>${v.frames}</i> 帧</span>
          <span><i>${Math.round(v.duration)}</i> s</span>
          <span class="vc-cache ${v.cache_ready ? '' : 'miss'}"><i></i>${v.cache_ready ? '缓存就绪' : '待推理'}</span>
        </div>`;
      btn.addEventListener('click', () => selectVideo(v.id));
      box.appendChild(btn);
    });
  }

  /* ---------- 视频切换 ---------- */
  async function selectVideo(id) {
    const v = state.videos.find((x) => x.id === id);
    if (!v) return;
    state.current = v;
    state.frames = Math.max(0, v.frames - 1);
    state.fps = v.fps || 20;
    state.index = 0;
    state.accTime = 0;
    state.playing = false;
    state.playBroadcastArmed = false;
    state.behaviorPrev = { eat: false, drink: false };
    state.trailHistory.clear();
    state.trailClearedAt = -1;
    state.lastResult = null;
    updatePlayButton();
    $('screenName').textContent = v.name;
    $('groupTag').textContent = v.group;
    $('groupTag').classList.toggle('track', v.group_key === '轨迹');
    $('screenMeta').textContent = `${v.width}×${v.height} · ${v.fps} fps · ${v.frames} 帧`;
    $('missionSub').textContent = `非接触式巡检 · ${v.group} · ${v.name.slice(0, 10)}`;
    const isBehavior = v.group_key === '行为';
    $('trailTitle').textContent = isBehavior ? '当前帧检测框示意' : '轨迹可视化';
    $('btnClearTrail').hidden = isBehavior;
    $('seekRange').max = String(state.frames);
    $('seekRange').value = '0';
    setRangeFill($('seekRange'));
    $('screenLoading').style.display = 'flex';
    $('screenLoading').innerHTML = '<span class="spinner"></span>正在加载演示画面…';
    logPulse('info', `切换素材：${v.group}`,
      `${v.name} · ${v.width}×${v.height} · ${v.fps} fps · ${v.frames} 帧`);
    renderCards();
    try {
      const m = await (await fetch('/api/meta?' + qs())).json();
      state.meta = m;
      $('footCache').textContent = `缓存：${m.cache_ready ? `已就绪 ${m.cached_frames} 帧` : '生成中'}`;
      $('footTiming').textContent = `推理耗时：${m.avg_ms ? m.avg_ms + ' ms/帧' : '--'}`;
    } catch (e) { /* 非致命 */ }
    const c = $('trailCanvas');
    if (c) c.getContext('2d').clearRect(0, 0, c.width, c.height);
    $('trailLegend').innerHTML = '';
    resizeCanvas();
    await loadFrame(true);
    renderFlow();
    if (!state.current.cache_ready) startPreprocess(false, v.id);
  }

  /* ---------- 同帧拉取 ---------- */
  async function loadFrame(force) {
    if (!state.current || (state.requesting && !force)) return;
    state.requesting = true;
    const seq = ++state.seq;
    const myVideo = state.current.id;
    const myIndex = state.index;
    const query = qs();
    try {
      const res = await fetch('/api/result?' + query);
      const result = await res.json();
      if (seq !== state.seq || myVideo !== state.current.id) return;
      state.lastResult = result;
      // 先计数再渲染：KPI 与概览的"已巡检帧"从第一帧起就是对的
      state.frameCount++;
      state.totalFramesScanned++;
      applyResult(result, myIndex);
      const img = $('frameImg');
      img.style.visibility = 'visible';
      img.src = '/api/frame?' + query + '&_=' + seq;
      img.onload = () => {
        if (seq === state.seq) $('screenLoading').style.display = 'none';
      };
      state.frameCount++;
      state.totalFramesScanned++;
      $('screenLoading').style.display = 'none';
    } catch (e) {
      if (seq === state.seq) $('screenLoading').textContent = '帧数据加载失败：' + e.message;
    } finally {
      state.requesting = false;
    }
  }

  /* ---------- 巡检工作流节点图：每一步都对应真实状态 ---------- */
  function renderFlow() {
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

    const v = state.current;
    const r = state.lastResult;
    const dets = (r && r.detections) || [];
    const st = (r && r.stats) || {};
    const isTrack = v && v.group_key !== '行为';
    const eatSec = st.eating_seconds != null ? st.eating_seconds : (st.eating || 0) / (st.fps || 20);
    const drinkSec = st.drinking_seconds != null ? st.drinking_seconds : (st.drinking || 0) / (st.fps || 20);

    // 01 选择素材
    paint('pick', v ? 'on' : '', v ? `${v.group} · ${String(v.name).slice(0, 6)}` : '未选择');

    // 02 逐帧推理
    if (r) {
      const ms = r.timing && r.timing.avg_ms;
      paint('infer', 'on', `${r.cache_ready ? '缓存命中' : '现场推理'}${ms ? ` · ${ms}ms` : ''}`);
    } else {
      paint('infer', v ? 'warn' : '', v ? '加载中…' : '待加载');
    }

    // 03 目标检测
    if (dets.length) paint('detect', 'on', `${dets.length} 个目标`);
    else paint('detect', '', r ? '当前帧无目标' : '待判定');

    // 04 行为判定
    if (isTrack) paint('behavior', '', '本段看走位');
    else if (eatSec > 0 || drinkSec > 0) {
      paint('behavior', 'on', `采食 ${formatDuration(eatSec)} · 饮水 ${formatDuration(drinkSec)}`);
    } else paint('behavior', '', dets.length ? '暂无采食/饮水' : '待判定');

    // 05 轨迹跟踪
    if (isTrack) {
      const n = Object.keys((r && r.trails) || {}).length;
      paint('track', n ? 'on' : '', n ? `${n} 条轨迹` : '等待轨迹');
    } else paint('track', '', '本段无轨迹');

    // 06 预警推送
    const notified = state.behaviorNotified.eat || state.behaviorNotified.drink || state.trackNotified;
    paint('alert', notified ? 'on' : '', notified ? '已推送一次' : '未触发');

    // 07 AI 解读
    const LLM = window.DeerLLM;
    const cur = LLM && LLM.getCurrent ? LLM.getCurrent() : null;
    const isRule = !cur || !LLM || cur.id === LLM.RULE_ID;
    paint('ai', isRule ? '' : 'on', isRule ? '本地规则核' : (cur.name || '大模型'));

    // 08 本场统计
    const frames = state.totalFramesScanned;
    paint('archive', frames > 0 ? 'on' : '', frames > 0 ? `${frames.toLocaleString()} 帧` : '0 帧');

    // 前一步跑通，这段连接线跟着亮
    const order = ['pick', 'infer', 'detect', 'behavior', 'track', 'alert', 'ai', 'archive'];
    flow.querySelectorAll('.flow-arrow').forEach((a, i) => {
      const prev = nodes[order[i]];
      a.classList.toggle('hot', !!prev && prev.classList.contains('on'));
    });
  }

  /** 主动巡检告警：联动顶部告警条 + 画面琥珀高亮 + 小鹿担忧表情（端侧轻量、基于真实 active 数，可解释） */
  function applyAlert(on, msg) {
    const app = $('app');
    if (app) app.classList.toggle('is-alert', on);
    const av = $('deerAvatar');
    if (av) av.classList.toggle('is-worried', on);
    const banner = $('alertBanner');
    if (banner) banner.hidden = !on;
    if (msg) { const m = $('alertMsg'); if (m) m.textContent = msg; }
  }

  function applyResult(r, idx) {
    $('frameBadge').textContent = `${Math.floor(idx / Math.max(state.fps, 1))} 秒 / ${Math.floor(state.frames / Math.max(state.fps, 1))} 秒`;
    const mmss = (f) => { const s = Math.floor(f / Math.max(state.fps, 1)); return `${pad(Math.floor(s / 60), 2)}:${pad(s % 60, 2)}`; };
    $('timecode').textContent = `${mmss(idx)} / ${mmss(state.frames)}`;
    if (!$('seekRange').matches(':active')) {
      $('seekRange').value = String(idx);
      setRangeFill($('seekRange'));
    }

    const dets = r.detections || [];
    const top = dets.slice().sort((a, b) => b.conf - a.conf)[0];
    $('confRing').style.setProperty('--p', top ? Math.round(top.conf * 100) : 0);
    $('confValue').textContent = top ? Math.round(top.conf * 100) + '%' : '--';
    $('primaryLabel').textContent = top ? top.label : (r.cache_ready ? '当前帧无目标' : '等待推理结果');
    $('primarySub').textContent = top
      ? `当前帧主行为 · 置信度 ${(top.conf * 100).toFixed(1)}%`
      : '当前帧主行为 · 置信度';
    $('objectCount').textContent = dets.length + ' 个';

    const list = $('targetList');
    if (!dets.length) {
      list.innerHTML = '<div class="empty-hint">当前帧未检测到目标</div>';
    } else {
      list.innerHTML = dets.slice(0, 12).map((d, i) => `
        <div class="target-row" style="animation-delay:${i * 25}ms">
          <span class="tr-name" style="color:${colorOf(d.cls === 0 ? 0 : 1)}">${d.label}</span>
          <span class="tr-conf">${(d.conf * 100).toFixed(1)}%</span>
          <span class="tr-id">目标 ID ${d.track_id > 0 ? d.track_id : '--'} · 置信度</span>
          <span class="tr-id">${Math.round(d.bbox[2] - d.bbox[0])}×${Math.round(d.bbox[3] - d.bbox[1])}</span>
          <div class="tr-bar"><i style="width:${Math.round(d.conf * 100)}%"></i></div>
        </div>`).join('');
    }

    const s = r.stats || {};
    const eatSec = s.eating_seconds != null ? s.eating_seconds : s.eating / (s.fps || 20);
    const drinkSec = s.drinking_seconds != null ? s.drinking_seconds : s.drinking / (s.fps || 20);
    const activeN = s.active || 0;
    const display = [
      ['statEating', formatDuration(eatSec)],
      ['statDrinking', formatDuration(drinkSec)],
      ['statActive', String(activeN)],
    ];
    display.forEach(([id, text]) => {
      const el = $(id);
      if (el && el.textContent !== text) { el.textContent = text; bump(el); }
    });
    $('footCache').textContent = `缓存：${r.cache_ready ? `命中 · ${r.cached_frames} 帧` : '未就绪'}`;
    $('footTiming').textContent = `推理耗时：${r.timing && r.timing.avg_ms ? r.timing.avg_ms + ' ms/帧' : '--'}`;
    $('footMapping').textContent = `映射：${state.mapMode === 'raw' ? '原始 ID' : `0=${state.map0.split(' ')[0]} · 1=${state.map1.split(' ')[0]}`}`;

    // KPI 态势条
    $('kpiActive').textContent = activeN;
    $('kpiEat').textContent = formatDuration(eatSec);
    $('kpiFrames').textContent = state.totalFramesScanned.toLocaleString();
    const healthEl = $('kpiHealth');
    const isTrack = state.current && state.current.group_key !== '行为';
    updateOverview(r, dets, top);

    // 行为播报：检测到采食/饮水从"无"变为"有"时播一次（同类 6 秒冷却）
    if (!isTrack) {
      const eatN = dets.filter((d) => d.cls === 0).length;
      const drinkN = dets.filter((d) => d.cls === 1).length;
      const canSpeak = state.playing
        && Date.now() - state.playStartedAt > 2600
        && !(window.__deerTTS && window.__deerTTS.speaking);
      // 检测到行为 → 钉钉只推一次（每次播放各类型一次）
      if (state.playing && eatN > 0 && !state.behaviorNotified.eat) {
        state.behaviorNotified.eat = true;
        pushBehaviorNotify('采食', eatN, r);
      }
      if (state.playing && drinkN > 0 && !state.behaviorNotified.drink) {
        state.behaviorNotified.drink = true;
        pushBehaviorNotify('饮水', drinkN, r);
      }

      // 语音也只播一次，不反复打断
      if (canSpeak && eatN > 0 && !state.behaviorAnnounced.eat
          && behaviorBroadcast('采食', eatN)) {
        state.behaviorAnnounced.eat = true;
      }
      if (canSpeak && drinkN > 0 && !state.behaviorAnnounced.drink
          && behaviorBroadcast('饮水', drinkN)) {
        state.behaviorAnnounced.drink = true;
      }
      // 动态时间线：从"没在吃/喝"变成"在吃/喝"时记一条（同类 6 秒冷却，避免抖动刷屏）
      const nowPulse = Date.now();
      if (eatN > 0 && !state.behaviorPrev.eat && nowPulse - pulseAt.eat > 6000) {
        pulseAt.eat = nowPulse;
        logPulse('ok', `识别到 ${eatN} 个目标采食`,
          `累计采食 ${formatDuration(eatSec)} · 主目标置信度 ${top ? (top.conf * 100).toFixed(1) + '%' : '--'}`);
      }
      if (drinkN > 0 && !state.behaviorPrev.drink && nowPulse - pulseAt.drink > 6000) {
        pulseAt.drink = nowPulse;
        logPulse('ok', `识别到 ${drinkN} 个目标饮水`, `累计饮水 ${formatDuration(drinkSec)}`);
      }
      state.behaviorPrev = { eat: eatN > 0, drink: drinkN > 0 };
    }

    // 轨迹视频：检测到轨迹 → 钉钉推一次
    if (isTrack && state.playing && dets.length > 0 && !state.trackNotified) {
      state.trackNotified = true;
      pushTrackNotify(dets, r);
    }
    if (isTrack && dets.length && Date.now() - pulseAt.track > 6000) {
      pulseAt.track = Date.now();
      logPulse('ok', '锁定鹿个体轨迹',
        `${dets.length} 个目标 · ${Object.keys(r.trails || {}).length} 条轨迹`);
    }
    if (isTrack) {
      healthEl.textContent = '跟踪中';
      healthEl.className = 'health-good';
    } else if (activeN === 0) {
      healthEl.textContent = '无目标';
      healthEl.className = 'health-warn';
    } else if (drinkSec > eatSec && drinkSec > 0) {
      healthEl.textContent = '关注饮水';
      healthEl.className = 'health-warn';
    } else {
      healthEl.textContent = '正常';
      healthEl.className = 'health-good';
    }

    // 无行为预警已取消：不再因为 active=0 弹告警条，只在检测到行为时播报/推送

    if (!isTrack) {
      Object.entries(r.trails || {}).forEach(([tid, pts]) => {
        const last = pts[pts.length - 1];
        if (!last) return;
        if (!state.trailHistory.has(tid)) state.trailHistory.set(tid, []);
        const arr = state.trailHistory.get(tid);
        arr.push({ frame: idx, x: last[0], y: last[1] });
        if (arr.length > 240) arr.shift();
      });
    }
    drawCanvas(r, idx);

    renderFlow();

    // 按播放后的第一帧结果到了 → 发开播播报
    if (state.playing && state.playBroadcastArmed) broadcastPlay();
  }

  /* ---------- 轨迹画布 / 检测框示意 ---------- */
  function resizeCanvas() {
    const c = $('trailCanvas');
    if (!c) return;
    const rect = c.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    c.width = Math.max(320, Math.round(rect.width * dpr));
    c.height = Math.max(180, Math.round(rect.height * dpr));
    if (state.lastResult) drawCanvas(state.lastResult, state.index);
  }

  function drawCanvas(r, idx) {
    const c = $('trailCanvas');
    const ctx = c.getContext('2d');
    const W = c.width, H = c.height;
    ctx.clearRect(0, 0, W, H);

    ctx.strokeStyle = 'rgba(150,200,178,.075)';
    ctx.lineWidth = 1;
    for (let i = 1; i < 8; i++) { ctx.beginPath(); ctx.moveTo(W * i / 8, 0); ctx.lineTo(W * i / 8, H); ctx.stroke(); }
    for (let i = 1; i < 5; i++) { ctx.beginPath(); ctx.moveTo(0, H * i / 5); ctx.lineTo(W, H * i / 5); ctx.stroke(); }

    if (state.current.group_key === '行为') {
      drawDetectionBoxes(ctx, W, H, r);
      return;
    }

    const vw = Math.max(r.width || state.current.width, 1);
    const vh = Math.max(r.height || state.current.height, 1);
    const sx = W / vw, sy = H / vh;
    const keep = state.trailClearedAt >= 0
      ? Math.max(1, idx - state.trailClearedAt + 1) : Infinity;
    const trails = Object.entries(r.trails || {});
    let shown = 0;
    trails.forEach(([tid, allPts]) => {
      const recent = allPts.slice(-Math.min(allPts.length, keep, 120));
      if (recent.length < 1 || shown >= 12) return;
      shown++;
      const col = colorOf(tid);
      for (let i = 1; i < recent.length; i++) {
        ctx.strokeStyle = col;
        ctx.globalAlpha = 0.15 + 0.8 * (i / recent.length);
        ctx.lineWidth = Math.max(1.4, W / 420);
        ctx.beginPath();
        ctx.moveTo(recent[i - 1][0] * sx, recent[i - 1][1] * sy);
        ctx.lineTo(recent[i][0] * sx, recent[i][1] * sy);
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
      const last = recent[recent.length - 1];
      ctx.fillStyle = col;
      ctx.shadowColor = col; ctx.shadowBlur = 12;
      ctx.beginPath(); ctx.arc(last[0] * sx, last[1] * sy, Math.max(3, W / 150), 0, Math.PI * 2); ctx.fill();
      ctx.shadowBlur = 0;
    });
    ctx.globalAlpha = 1;
    $('trailLegend').innerHTML = trails.slice(0, 12)
      .map(([id]) => `<span class="legend-item"><i style="background:${colorOf(id)}"></i>ID ${id}</span>`).join('')
      || '<span class="trail-note">播放后显示个体轨迹拖尾（按 ID 分色）</span>';
  }

  function drawDetectionBoxes(ctx, W, H, r) {
    const vw = Math.max(r.width || state.current.width, 1);
    const vh = Math.max(r.height || state.current.height, 1);
    const sx = W / vw, sy = H / vh;
    const fontPx = Math.max(12, Math.round(W / 52));
    ctx.font = `${fontPx}px ${getComputedStyle(document.body).fontFamily}`;
    ctx.textBaseline = 'top';

    ctx.strokeStyle = 'rgba(150,200,178,.35)';
    ctx.lineWidth = 1.2;
    ctx.strokeRect(1, 1, W - 2, H - 2);

    const labelRects = [];
    const dets = r.detections || [];
    dets.forEach((d) => {
      const [x1, y1, x2, y2] = d.bbox;
      const bx = x1 * sx, by = y1 * sy, bw = (x2 - x1) * sx, bh = (y2 - y1) * sy;
      const color = d.cls === 0 ? '#2fd8a0' : '#f0c060';
      ctx.strokeStyle = color;
      ctx.lineWidth = Math.max(2, W / 320);
      ctx.strokeRect(bx, by, bw, bh);
      ctx.fillStyle = color;
      ctx.globalAlpha = 0.1;
      ctx.fillRect(bx, by, bw, bh);
      ctx.globalAlpha = 1;

      const short = d.label.split(' ')[0] || d.label;
      const label = `${short} ${(d.conf * 100).toFixed(0)}%`;
      const tw = ctx.measureText(label).width + 10;
      const th = fontPx + 6;
      const tx = Math.min(Math.max(0, bx), Math.max(0, W - tw));
      let ty = by > th + 2 ? by - th : Math.min(by + 2, H - th);
      for (let k = 0; k < 8; k++) {
        const hit = labelRects.some((b) => tx < b[2] && tx + tw > b[0]
          && ty < b[3] && ty + th > b[1]);
        if (!hit) break;
        ty = Math.min(ty + th + 2, Math.max(0, H - th));
      }
      labelRects.push([tx, ty, tx + tw, ty + th]);
      ctx.fillStyle = color;
      ctx.fillRect(tx, ty, tw, th);
      ctx.fillStyle = '#06120d';
      ctx.fillText(label, tx + 5, ty + 3);
    });

    if (!dets.length) {
      ctx.fillStyle = 'rgba(150,200,178,.75)';
      ctx.textAlign = 'center';
      ctx.fillText('当前帧未检测到行为目标', W / 2, H / 2 - fontPx);
      ctx.textAlign = 'left';
    }

    const s = r.stats || {};
    const eating = formatDuration(s.eating_seconds != null ? s.eating_seconds : 0);
    const drinking = formatDuration(s.drinking_seconds != null ? s.drinking_seconds : 0);
    $('trailLegend').innerHTML =
      `<span class="legend-item"><i style="background:#2fd8a0"></i>采食时长 ${eating}</span>` +
      `<span class="legend-item"><i style="background:#f0c060"></i>饮水时长 ${drinking}</span>` +
      `<span class="trail-note">· 当前帧 ${dets.length} 个检测框</span>`;
  }

  /* ---------- 播放调度 ---------- */
  function tick(ts) {
    requestAnimationFrame(tick);
    if (!state.lastTs) state.lastTs = ts;
    const dt = Math.min(ts - state.lastTs, 120);
    state.lastTs = ts;
    if (!state.fpsTs) state.fpsTs = ts;
    if (ts - state.fpsTs >= 1000) {
      state.fpsMeasured = Math.round(state.frameCount * 1000 / (ts - state.fpsTs));
      state.frameCount = 0; state.fpsTs = ts;
      const fpsText = `${state.fpsMeasured || '--'} FPS`;
      $('fpsBadge').textContent = fpsText;
      $('kpiFps').textContent = fpsText;
    }
    if (!state.playing || !state.current || state.preprocess) return;
    const stepMs = 1000 / Math.max(state.fps, 1) / state.speed;
    state.accTime += dt;
    if (state.accTime >= stepMs) {
      const advance = Math.floor(state.accTime / stepMs);
      state.accTime -= advance * stepMs;
      const next = state.index + advance;
      if (next > state.frames) { setIndex(0); state.playing = false; updatePlayButton(); return; }
      setIndex(next);
      loadFrame(false);
    }
  }

  function setIndex(i) {
    state.index = Math.max(0, Math.min(i, state.frames));
    $('seekRange').value = String(state.index);
    setRangeFill($('seekRange'));
  }
  function updatePlayButton() {
    $('playText').textContent = state.playing ? '暂停' : '播放';
    document.querySelector('#btnPlay .icon-play').hidden = state.playing;
    document.querySelector('#btnPlay .icon-pause').hidden = !state.playing;
  }
  function togglePlay() {
    if (!state.current) return;
    state.playing = !state.playing;
    state.accTime = 0;
    if (state.playing) {
      // 一按播放就发一条本段巡检播报；等当前帧结果到了再开口，避免念旧数据
      state.playStartedAt = Date.now();
      state.behaviorPrev = { eat: false, drink: false };
      state.behaviorAnnounced = { eat: false, drink: false };
      state.behaviorNotified = { eat: false, drink: false };
      state.trackNotified = false;
      state.playBroadcastArmed = true;
      if (state.lastResult) {
        setTimeout(() => {
          if (state.playing && state.playBroadcastArmed) broadcastPlay();
        }, 320);
      }
    } else {
      state.playBroadcastArmed = false;
    }
    if (state.current) {
      if (state.playing) {
        logPulse('ok', '开始逐帧巡检',
          `${state.current.group} · ${state.current.name} · ${state.speed}× 倍速`);
      } else {
        logPulse('info', '巡检已暂停', `本场累计巡检 ${state.totalFramesScanned} 帧`);
      }
    }
    updatePlayButton();
  }

  /** 播放开始时的一次性巡检播报（内容来自当前帧真实识别结果） */
  function broadcastPlay() {
    const r = state.lastResult;
    if (!r || !state.playing) return;
    state.playBroadcastArmed = false;
    const s = r.stats || {};
    const dets = r.detections || [];
    const active = s.active || 0;
    const isTrack = state.current && state.current.group_key !== '行为';
    const kindName = isTrack ? '轨迹跟踪视频' : '采食行为视频';
    const eatSec = s.eating_seconds != null ? s.eating_seconds : (s.eating || 0) / (s.fps || 20);
    const drinkSec = s.drinking_seconds != null ? s.drinking_seconds : (s.drinking || 0) / (s.fps || 20);
    let text;
    if (isTrack) {
      const trails = Object.keys(r.trails || {}).length;
      text = `开始巡检。这段是${kindName}，我盯住了 ${active} 头鹿、${trails} 条轨迹，正在逐个跟 ID，走位我都记着呢。`;
    } else {
      const top = dets.slice().sort((a, b) => b.conf - a.conf)[0];
      const label = top ? top.label.split(' ')[0] : '没瞧出明确动作';
      text = `开始巡检。这段是${kindName}，画面里 ${dets.length} 个目标、${active} 头鹿在活动，`
        + `眼下以${label}为主；累计吃了 ${formatDuration(eatSec)}、喝了 ${formatDuration(drinkSec)}。`;
    }
    const bubble = addChat(text, 'bot');
    typeInto(bubble, text);
  }

  /** 检测到采食/饮水 → 钉钉推送（和语音播报分开，后端 15 秒冷却） */
  function pushBehaviorNotify(label, count, r) {
    const s = (r && r.stats) || {};
    const dets = (r && r.detections) || [];
    const stats = {
      mode: 'playback',
      demo_name: (state.current && state.current.name) || '',
      objects: dets.length,
      active: s.active || 0,
      eat_sec: s.eating_seconds != null ? s.eating_seconds : (s.eating || 0) / (s.fps || 20),
      drink_sec: s.drinking_seconds != null ? s.drinking_seconds : (s.drinking || 0) / (s.fps || 20),
      infer_ms: (r && r.timing && r.timing.avg_ms) || 0,
    };
    fetch('/api/notify/behavior', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: label === '采食' ? 'eat' : 'drink', count, stats }),
    }).catch(() => { /* 预警没配好不影响回放 */ });
  }

  /** 检测到轨迹 → 钉钉推送（每次播放只推一次） */
  function pushTrackNotify(dets, r) {
    const s = (r && r.stats) || {};
    const stats = {
      mode: 'playback',
      demo_name: (state.current && state.current.name) || '',
      objects: dets.length,
      active: s.active || dets.length,
      track_count: dets.length,
      track_total: Object.keys((r && r.trails) || {}).length || dets.length,
      infer_ms: (r && r.timing && r.timing.avg_ms) || 0,
    };
    fetch('/api/notify/track', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ stats }),
    }).catch(() => { /* 预警没配好不影响回放 */ });
  }

  /** 检测到采食/饮水时的一次性播报（不是预警，不推钉钉） */
  function behaviorBroadcast(label, count) {
    const key = label === '采食' ? 'eat' : 'drink';
    const now = Date.now();
    if (now - (state.behaviorSpeechAt[key] || 0) < 6000) return false;
    state.behaviorSpeechAt[key] = now;
    const text = `检测到 ${count} 个目标在${label}。`;
    const bubble = addChat(text, 'bot');
    typeInto(bubble, text);
    return true;
  }

  /* ---------- 重新推理 ---------- */
  async function startPreprocess(force, videoId) {
    if (state.preprocess) return;
    state.preprocess = true;
    const wasPlaying = state.playing;
    state.playing = false; updatePlayButton();
    const overlay = $('progressOverlay');
    if (force) overlay.hidden = false;
    logPulse('info', force ? '现场重新推理' : '生成识别缓存',
      '逐帧重算本机识别结果，证明不是录屏回放');
    try {
      const res = await fetch('/api/preprocess', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ video: videoId || (state.current && state.current.id), force: !!force }),
      });
      const data = await res.json();
      if (!data.started) { state.preprocess = false; state.playing = wasPlaying; updatePlayButton(); return; }
      await pollProgress();
      const m = await (await fetch('/api/manifest')).json();
      state.videos = m.videos || [];
      renderCards();
      renderLights(m);
      setIndex(0);
      await loadFrame(true);
      $('footCache').textContent = '缓存：已重新生成（现场推理）';
      logPulse('ok', '推理完成', '缓存已重建，现在播放的就是刚算出来的结果');
    } catch (e) {
      $('stripHint').textContent = '重新推理失败：' + e.message;
    } finally {
      overlay.hidden = true;
      state.preprocess = false;
      state.playing = wasPlaying; updatePlayButton();
    }
  }

  function pollProgress() {
    return new Promise((resolve) => {
      const check = async () => {
        try {
          const p = await (await fetch('/api/progress')).json();
          $('progressBar').style.width = (p.percent || 0) + '%';
          $('progressText').textContent = `${p.current || 0} / ${p.total || 0} 帧 · ${p.message || ''}`;
          $('stripHint').textContent = p.message;
          if (p.error) { $('stripHint').textContent = '推理失败：' + p.error; return resolve(); }
          if (!p.running) return resolve();
        } catch (e) { return resolve(); }
        setTimeout(check, 350);
      };
      check();
    });
  }

  /* ================= 小鹿语音播报（DeerVoice · 固定声线 · 只在提问后开口） =================
     声线/语速/音调由 deer-voice.js 统一锁定，本模块只负责开关、口型和回调收口。
     诚实口径：这是系统内置 TTS，不是大模型语音、也不联网，端侧仍是规则引擎。 */
  const TTS = (() => {
    const state = {
      supported: !!(window.DeerVoice && window.DeerVoice.supported),
      enabled: true, voiceReady: false, voice: null,
      voices: [], speaking: false, speakCount: 0, lastText: '', reason: '',
      mood: 'base', voiceStyle: null, voiceFallback: null, activeVoice: '', appliedPitch: 0,
    };
    window.__deerTTS = state; // 自动化测试和现场诊断可读

    // 声线、语速、音调全部由 DeerVoice 统一锁定，这里只同步诊断字段
    function sync() {
      if (!window.DeerVoice) return;
      const v = window.DeerVoice.getState();
      state.voiceReady = !!v.voiceName;
      state.activeVoice = v.activeVoice;
      state.appliedPitch = v.pitch;
      state.voiceStyle = v.voiceName ? { name: v.voiceName, local: !!v.local } : null;
      state.reason = v.reason;
    }

    let stopTimer = 0;
    /** 停止按钮的"正在朗读"状态；onEnd 会关掉，另有 30 秒兜底 */
    function setStopBtn(on) {
      const btn = document.getElementById('stopSpeak');
      if (!btn) return;
      btn.classList.toggle('speaking', !!on);
      clearTimeout(stopTimer);
      if (on) stopTimer = setTimeout(() => setStopBtn(false), 30000);
    }

    function cancel() {
      state.speaking = false;
      setStopBtn(false);
      if (window.DeerListen) window.DeerListen.setBusy('');
      if (window.DeerVoice) window.DeerVoice.cancel();
    }

    function speak(text, opts) {
      opts = opts || {};
      state.speakCount++;
      state.lastText = String(text || '');
      state.reason = '';
      if (!state.supported || !window.DeerVoice) { state.reason = 'unsupported'; return false; }
      if (!state.enabled && !opts.force) { state.reason = 'disabled'; return false; }
      if (!text) { state.reason = 'empty'; return false; }
      cancel(); // 打断上一段，避免排队叠加
      const ok = window.DeerVoice.speak(String(text), {
        onStart: () => {
          state.speaking = true;
          sync();
          setStopBtn(true);
          if (window.DeerListen) window.DeerListen.setBusy('speaking');
          if (opts.onStart) opts.onStart();
        },
        onEnd: () => {
          state.speaking = false;
          sync();
          setStopBtn(false);
          if (window.DeerListen) window.DeerListen.setBusy('');
          if (opts.onEnd) opts.onEnd();
        },
      });
      if (!ok) { state.reason = 'speak-failed'; setStopBtn(false); return false; }
      state.speaking = true; // 视觉先响应，口型不必等语音真正起振
      setStopBtn(true);
      return true;
    }

    function setEnabled(v) {
      state.enabled = !!v;
      if (!state.enabled) cancel();
      try { localStorage.setItem('deer_tts_enabled', state.enabled ? '1' : '0'); } catch (e) { /* noop */ }
      return state.enabled;
    }

    try {
      const saved = localStorage.getItem('deer_tts_enabled');
      if (saved != null) state.enabled = (saved === '1');
    } catch (e) { /* noop */ }

    if (window.DeerVoice) {
      window.DeerVoice.warmup();     // 提前锁定声线，避免第一句和后面不是一个人
      sync();
    }

    // 绑定语音开关（defer 脚本执行时 DOM 已就绪）
    function bindVoiceUI() {
      const btn = document.getElementById('btnVoice');
      if (!btn) return;
      const label = document.getElementById('voiceLabel');
      const sync = () => {
        btn.classList.toggle('is-on', state.enabled && state.supported);
        btn.classList.toggle('is-off', !state.enabled || !state.supported);
        btn.setAttribute('aria-pressed', state.enabled && state.supported ? 'true' : 'false');
        if (label) label.textContent = !state.supported ? '不支持' : (state.enabled ? '语音开' : '语音关');
        btn.title = !state.supported
          ? '当前浏览器不支持语音合成（建议用 Edge / Chrome）'
          : (state.enabled ? '小鹿语音：开（点击关闭）' : '小鹿语音：关（点击开启）');
      };
      sync();
      btn.addEventListener('click', () => {
        if (!state.supported) return;
        setEnabled(!state.enabled);
        sync();
        if (state.enabled) speak('好嘞，语音打开啦，我接着替你盯着这群鹿～', { force: true });
      });
    }
    bindVoiceUI();

    return { speak, cancel, setEnabled, state };
  })();

  /* ================= AI 巡检官 · 规则问答引擎 =================
     所有结论来自 state.lastResult（/api/result 真实数据），不臆造指标 */
  const RESTING_STATUS = '<i></i>正盯着画面呢 · 有事您说话';
  const nowTime = () => {
    const d = new Date();
    return `${pad(d.getHours(), 2)}:${pad(d.getMinutes(), 2)}`;
  };

  function addChat(text, who) {
    const box = $('agentChat');
    const msg = document.createElement('div');
    msg.className = 'chat-msg ' + (who === 'user' ? 'user' : 'bot');
    const bubble = document.createElement('div');
    bubble.className = 'chat-bubble';
    const time = document.createElement('span');
    time.className = 'chat-time';
    time.textContent = who === 'user' ? '我 · ' + nowTime() : '小鹿 · ' + nowTime();
    msg.appendChild(bubble);
    msg.appendChild(time);
    box.appendChild(msg);
    box.scrollTop = box.scrollHeight;
    return bubble;
  }

  /** 打字机 + 语音：文字逐字显示，口型跟着语音走，打字与语音都结束才收嘴 */
  function typeInto(bubble, text, done) {
    let i = 0;
    bubble.classList.add('cursor-blink');
    const av = $('deerAvatar');
    const status = document.querySelector('.agent-status');
    const speakingHTML = '<i></i>小鹿正跟你念叨…';
    let typingDone = false, speechDone = false;
    const openMouth = () => {
      if (av) av.classList.add('speaking');
      if (status) status.innerHTML = speakingHTML;
    };
    const maybeFinish = () => {
      if (!typingDone || !speechDone) return;
      bubble.classList.remove('cursor-blink');
      if (av) av.classList.remove('speaking');
      if (status) status.innerHTML = RESTING_STATUS;
      if (TTS.state.speaking) TTS.cancel(); // 兜底：确保停止
      if (done) done();
    };

    // 语音播报：结束回调里收口；若关闭/不支持则立即视为已完成，只留打字动画
    let guardTimer = null;
    const spoke = TTS.speak(text, {
      onStart: openMouth,
      onEnd: () => { if (guardTimer) clearTimeout(guardTimer); speechDone = true; maybeFinish(); },
    });
    if (!spoke) speechDone = true;
    else {
      // 兜底：个别环境 speechSynthesis 不回调 onend（无语音包/被系统拦截），
      // 按文本长度给一个宽裕上限，到点强制收口，避免小鹿一直张着嘴。
      const maxWait = Math.min(22000, Math.max(5000, text.length * 230));
      guardTimer = setTimeout(() => { speechDone = true; maybeFinish(); }, maxWait);
    }
    openMouth(); // 视觉先响应，不必等语音真正起振

    const speed = 16;
    const step = () => {
      bubble.textContent = text.slice(0, ++i);
      $('agentChat').scrollTop = $('agentChat').scrollHeight;
      if (i < text.length) setTimeout(step, speed);
      else { typingDone = true; maybeFinish(); }
    };
    step();
  }

  /** 根据当前帧真实数据回答问题 —— 小鹿的口语版，数据源/正则/红线都不动，只换说法 */
  function answerQuestion(q) {
    const r = state.lastResult;
    if (!r) {
      return '哎，这会儿画面还没读进来呢。你先点下播放，等画面出来了，我再一帧一帧给你念叨。';
    }
    const s = r.stats || {};
    const dets = r.detections || [];
    const eatingSec = s.eating_seconds != null ? s.eating_seconds : s.eating / (s.fps || 20);
    const drinkSec = s.drinking_seconds != null ? s.drinking_seconds : s.drinking / (s.fps || 20);
    const active = s.active || 0;
    const isTrack = state.current && state.current.group_key !== '行为';
    const frameTxt = `${Math.floor(state.index / Math.max(state.fps, 1))} 秒处`;

    // 「这段视频/画面里检测到几个目标、几头鹿」→ 直接报本帧真实识别结果
    if (/几头|几只|几个目标|多少头|头数|数量|检测到|识别到|检测出|框出|画面里|这段|视频|镜头/.test(q)
        && !/论文|研究|算法|准确率|产业|吉林省/.test(q)) {
      if (!dets.length) {
        return `${frameTxt}这段画面里模型没框出目标——可能是空档、距离远，或者置信度调得太高。你把置信度往下拽拽，或者拖进度条看前后几帧。`;
      }
      const cnt = {};
      dets.forEach((d) => { const k = d.label.split(' ')[0]; cnt[k] = (cnt[k] || 0) + 1; });
      const parts = Object.entries(cnt).map(([k, v]) => `${k} ${v} 头`);
      const trailTxt = isTrack ? `，跟踪到 ${Object.keys(r.trails || {}).length} 条轨迹` : '';
      return `${frameTxt}模型在这段画面里框出 ${dets.length} 个目标、${active} 头鹿在活动${trailTxt}${parts.length ? `，其中${parts.join('、')}` : ''}。这些数都是本机逐帧算的，你拖进度条可以核对任意一帧。`;
    }

    if (/什么情况|现在情况|现场情况|现状|情况怎么样|情况咋样/.test(q)) {
      if (!dets.length) {
        return `这会儿${frameTxt}画面里没框出目标——可能鹿没在镜头里，或者置信度调得太高。你把置信度往下拽拽，或者拖进度条看前后几帧。`;
      }
      return `${frameTxt}画面里 ${dets.length} 个目标、${active} 头鹿在活动，累计采食 ${formatDuration(eatingSec)}、饮水 ${formatDuration(drinkSec)}${isTrack ? '，正在做轨迹跟踪' : ''}。都挺稳当，没瞧见扎堆闹腾的。`;
    }

    if (/帧简报|简报|summary|这一帧|当前帧/.test(q)) {
      if (isTrack) {
        const ids = Object.keys(r.trails || {});
        return `这是走位画面哈——${frameTxt}我盯住了 ${active} 头鹿，给它们各记了一条道儿（编号 ${ids.slice(0, 6).join('、') || '—'}）。每条道儿一个颜色，谁往哪儿溜达，一眼就瞧得出来。`;
      }
      const topLabel = dets.slice().sort((a, b) => b.conf - a.conf)[0];
      const label = topLabel ? topLabel.label.split(' ')[0] : '没瞧出明确动作';
      return `好嘞，${frameTxt}我给你数了数：画面里 ${dets.length} 个目标、${active} 头鹿在活动，眼下大多在「${label}」。从开播到现在，累计吃了 ${formatDuration(eatingSec)}、喝了 ${formatDuration(drinkSec)}。这些数都是模型在本机一帧帧算出来的，不是我拍脑袋编的。`;
    }
    if (/健康|状态|正常|health/.test(q)) {
      if (active === 0) return `${frameTxt}我一头鹿都没瞅见，八成是画面空档、或者它溜达出镜头了。你拖拖进度条看看前后几帧，咱再确认，别急。`;
      if (isTrack) return `这会儿是走位画面，我跟住了 ${active} 头、${Object.keys(r.trails || {}).length} 条道儿，走得都挺稳当。不过话说回来，这轨迹是给大家看个 ID 和路线热闹，跟论文里那个跟踪精度不是一码事，我可不敢往一块儿算。`;
      const ratio = eatingSec > 0 ? (drinkSec / eatingSec) : 0;
      if (ratio > 1 && drinkSec > 0) return `有点意思——到这会儿，喝水累计 ${formatDuration(drinkSec)}、吃食 ${formatDuration(eatingSec)}，喝的比吃的还多。我建议你去水那边瞅瞅，是不是有抢水的、或者谁赖着不走。这判断就图个参考，具体还得人去看哈。`;
      return `${frameTxt}，${active} 头鹿都挺精神，采食 ${formatDuration(eatingSec)}、饮水 ${formatDuration(drinkSec)}，一门心思吃草，没瞧见扎堆闹腾的。不过我把话说前头——我这是看图说话，真有个头疼脑热还得请兽医来定，我可不敢下诊断。`;
    }
    if (/干什|行为|采食|吃|饮水|喝|behavior/.test(q)) {
      if (isTrack) return '这段咱看的是走位，吃啊喝啊的我这儿没数。想看谁在吃、谁在喝，切到前面两段「行为识别」的素材，我立马给你数清楚。';
      const cnt = {};
      dets.forEach((d) => { const k = d.label.split(' ')[0]; cnt[k] = (cnt[k] || 0) + 1; });
      const parts = Object.entries(cnt).map(([k, v]) => `${k} ${v} 头`);
      return parts.length
        ? `来，${frameTxt}给你报一下：${parts.join('、')}。累计吃 ${formatDuration(eatingSec)}、喝 ${formatDuration(drinkSec)}。这些个叫法是照映射表标的，你要是想换个说法，随时喊我改。`
        : `${frameTxt}没认出啥明确动作来。你把置信度往下拽拽，或者翻翻旁边几帧，兴许就有了。`;
    }
    if (/异常|落单|关注|告警|abnormal|危险/.test(q)) {
      if (isTrack) {
        const ids = Object.keys(r.trails || {});
        return `这段轨迹上一共 ${ids.length} 条道儿，就这一帧看，都跟得好好的，没谁掉队。不过"落单"这事儿得把整段轨迹摊开、比一比谁离谁远才算数，我这儿只管让你看个热闹，可不敢拍胸脯说谁孤零零的。`;
      }
      if (active === 0) return `${frameTxt}这会儿没瞅见采食或饮水，多半是鹿在歇着，你留个心眼哈：要是连着好几帧都这样，最好人工过去瞄一眼，确认下是不是真没在吃。`;
      return `我扫了一圈，${frameTxt}有 ${active} 头鹿、${dets.length} 个框，眼下没瞧出啥不对劲的。跟你说实话，咱判"异常"靠的是几条死规矩——比如老趴着不动、半天不吃东西，得攒一整天的数据才算数，就凭一帧我可不下结论。`;
    }
    if (/实时|真的|录屏|现场|重跑/.test(q)) {
      return '这个你尽管验——点右上角「重新推理」，模型当场用本机的 ONNX 一帧一帧重算给你看，进度条明明白白走一遍，这就是"不是录屏"最硬的证据。不过再啰嗦一句：我这跟踪用的是轻量 IoU，跟论文那个 BoTSORT 不是一回事，别混为一谈哈。';
    }
    if (/模型|精度|准确率|yolo|onnx/.test(q)) {
      return '这页面上跑的是俩 ONNX 模型，从学长学姐论文的 YOLO11 权重导出来的，一个认行为、一个认鹿，做过同帧一致性校验，精度是对得上的。但你记牢喽——论文里那个 98.7% 是离线测的指标，不是我这页面现场测出来的，可别给我张冠李戴。';
    }
    // 兜底：不装懂，就着画面唠两句，再引导用快捷问题
    return `你问的「${q}」，我尽量照着画面给你唠两句——${frameTxt}有 ${dets.length} 个目标、${active} 头鹿${isTrack ? '，正做着走位跟踪' : `，眼下以${(dets[0] ? dets[0].label.split(' ')[0] : '—')}为主`}。你要是懒得打字，点下面那几个快捷问题，我都照着真数据答，不糊弄你。`;
  }

  /* ---------------- 提问路由：现场/检测问题优先走规则核，知识问题才查知识库 ---------------- */
  const KNOWLEDGE_RE = /知识库|论文|文献|研究|报告|政策|补贴|申报|产业|发展趋势|吉林省|表型|品种|鹿茸|疾病|疫病|繁育|饲喂|营养|标准|算法|准确率|识别率|YOLO|数据增强|智能养殖|养殖规模|产值|市场/;
  // 只要在问"眼前的画面/这段视频/检测结果"，就必须用真实识别数据回答，不能查知识库
  const LIVE_RE = /画面|镜头|这一帧|当前帧|实时画面|视频|这段|检测结果|识别结果|检测到|识别到|几个目标|目标数|检测目标|几头|几只|头数|检测框|识别框|框出|框住|帧率|延迟|每帧|推理耗时|在干嘛|干什么|什么情况|现场情况|现在情况|情况怎么样|情况咋样|采食时长|饮水时长|活跃|硬件|跑得动|简报|巡检简报|重跑|录屏|播放|你用的哪个模型/;

  let agentBusy = false;
  let askSeq = 0;
  let modelSel = null;

  function siteContext() {
    const ctx = { module: '巡检指挥中心' };
    if (state.current) ctx.video = state.current.name || state.current.id;
    const r = state.lastResult;
    if (r) {
      const s = r.stats || {};
      ctx.objects = (r.detections || []).length;
      ctx.active = s.active || 0;
      if (s.eating_seconds != null) ctx.eat_sec = Math.round(s.eating_seconds);
      else if (s.eating != null) ctx.eat_sec = Math.round(s.eating / (s.fps || 20));
      if (s.drinking_seconds != null) ctx.drink_sec = Math.round(s.drinking_seconds);
      else if (s.drinking != null) ctx.drink_sec = Math.round(s.drinking / (s.fps || 20));
      ctx.frame = state.index;
    }
    return ctx;
  }

  async function ask(text, fromQuick, opts) {
    const q = (text || '').trim();
    if (!q || agentBusy) return;
    if (!fromQuick) addChat(q, 'user');
    if (!fromQuick) $('agentInput').value = '';
    const bubble = addChat('', 'bot');
    const msgEl = bubble.closest('.chat-msg');

    const LLM = window.DeerLLM;
    const forceKb = !!(opts && opts.forceKb);
    const fromVoice = !!(opts && opts.voice);
    // 先判现场：问画面/视频/检测结果时，一律用模型真实识别结果答，不查知识库
    // 语音提问例外：有可用大模型就交给它组织语言（数据仍来自端侧识别）
    const site = !forceKb && !fromVoice && LIVE_RE.test(q);
    const knowledge = forceKb || (!site && KNOWLEDGE_RE.test(q));
    const model = LLM ? LLM.getCurrent() : null;
    const useModel = !!(LLM && model && model.id !== LLM.RULE_ID);

    // 现场问题 / 选了离线决策核又非知识问题 → 本地规则（真实数据，零延迟）
    if (!LLM || site || (!useModel && !knowledge)) {
      typeInto(bubble, answerQuestion(q));
      return;
    }

    // 知识问题：先翻知识库；有模型就用模型组织语言，没有就给原文摘录
    agentBusy = true;
    const seq = ++askSeq;
    bubble.classList.add('cursor-blink');
    bubble.textContent = '我翻翻知识库…';
    const restore = () => { bubble.classList.remove('cursor-blink'); agentBusy = false; };
    try {
      const out = await LLM.chat({
        model: useModel ? model.id : LLM.RULE_ID,
        kbOnly: !useModel,
        question: q,
        context: siteContext(),
      });
      if (seq !== askSeq) return;
      if (out && out.mode === 'rule') {
        restore();
        typeInto(bubble, answerQuestion(q));
        return;
      }
      if (out && out.ok && out.reply) {
        restore();
        typeInto(bubble, out.reply);
        LLM.renderSources(msgEl, out);
        if (out.mode === 'kb-extract') {
          LLM.toast('大模型这会儿没连上，先给你念一段知识库原文', 'warn');
        }
        return;
      }
      restore();
      // 不向用户解释"知识库没命中"，直接按现场规则正常回答
      typeInto(bubble, answerQuestion(q));
    } catch (e) {
      if (seq !== askSeq) return;
      restore();
      typeInto(bubble, answerQuestion(q));
    }
  }

  function bindAgent() {
    $('quickAsks').addEventListener('click', (e) => {
      const chip = e.target.closest('.ask-chip');
      if (!chip) return;
      const map = {
        summary: '说说这一帧',
        health: '大伙儿状态咋样',
        behavior: '它们在干什么呀',
        abnormal: '有没有异常的家伙',
        kbBehavior: '梅花鹿采食行为识别用的是什么算法？',
        kbIndustry: '吉林省梅花鹿养殖规模有多大？',
      };
      const key = chip.dataset.q;
      ask(map[key] || chip.textContent, true, {
        forceKb: key === 'kbBehavior' || key === 'kbIndustry',
      });
    });
    $('agentForm').addEventListener('submit', (e) => {
      e.preventDefault();
      ask($('agentInput').value, false);
    });
    $('stopSpeak').addEventListener('click', () => {
      TTS.cancel();
      const av = $('deerAvatar');
      if (av) av.classList.remove('speaking');
      const status = document.querySelector('.agent-status');
      if (status) status.innerHTML = RESTING_STATUS;
    });
    $('btnClearChat').addEventListener('click', () => {
      TTS.cancel(); // 清空对话时立即停播，避免"人走了嘴还在动"
      const av = $('deerAvatar');
      if (av) av.classList.remove('speaking');
      const status = document.querySelector('.agent-status');
      if (status) status.innerHTML = RESTING_STATUS;
      const box = $('agentChat');
      box.innerHTML = '';
      addChat('行，本子翻篇儿了哈～画面我还盯着呢，想问啥随时喊我。', 'bot');
    });
  }

  /* ================= 语音唤醒：说「小鹿小鹿」直接提问 ================= */
  function initVoiceWake() {
    const btn = $('btnMic');
    const L = window.DeerListen;
    if (!btn || !L) return;

    if (!L.supported()) {
      btn.disabled = true;
      btn.title = '当前浏览器不支持语音识别（建议用 Edge / Chrome）';
      return;
    }

    const setStatus = (html) => {
      const st = document.querySelector('.agent-status');
      if (st) st.innerHTML = html;
    };

    L.onWake(() => {
      addChat('我在，您说。', 'bot');
      TTS.speak('我在，您说。');     // 小鹿语音关着时只出文字，不硬推
      setStatus('<i></i>听着呢，您尽管说…');
    });

    L.onCommand(async (text) => {
      if (L.setBusy) L.setBusy('thinking');
      try {
        await ask(text, false, { voice: true });
      } finally {
        if (L.setBusy) L.setBusy('');
      }
    });

    L.onState((s) => {
      btn.classList.toggle('on', s.on);
      btn.classList.toggle('listening', s.on && s.phase === 'listening');
      btn.setAttribute('aria-pressed', s.on ? 'true' : 'false');
      if (s.error) {
        btn.title = s.error;
        if (window.DeerLLM && window.DeerLLM.toast) window.DeerLLM.toast(s.error, 'warn');
      } else {
        btn.title = s.on
          ? '语音唤醒：开 · 说「小鹿小鹿」叫我（点一下关闭）'
          : '语音唤醒：关（点一下开启，之后说「小鹿小鹿」叫我）';
      }
      if (s.on && s.phase === 'thinking') setStatus('<i></i>我想想…');
      else if (s.on && s.phase === 'speaking') setStatus('<i></i>小鹿正跟你念叨…');
      else if (s.on && s.phase === 'listening') setStatus('<i></i>听着呢，您尽管说…');
      else if (s.on && !s.capturing) setStatus(RESTING_STATUS);
    });

    btn.addEventListener('click', () => {
      const on = L.toggle();
      if (on && window.DeerLLM && window.DeerLLM.toast) {
        window.DeerLLM.toast('语音唤醒已开启：说「小鹿小鹿」叫我', 'ok');
      }
    });
  }

  /* ================= 模块切换：巡检指挥中心 / 硬件实时演示 ================= */
  function bindModules() {
    document.querySelectorAll('.module-tab').forEach((btn) => {
      btn.addEventListener('click', () => setModule(btn.dataset.module));
    });
    const frame = $('liveFrame');
    if (frame) frame.addEventListener('load', () => { $('liveFrameMask').hidden = true; });
    const reload = $('btnLiveReload');
    if (reload) reload.addEventListener('click', () => {
      const f = $('liveFrame');
      if (!f) return;
      $('liveFrameMask').hidden = false;
      f.src = f.dataset.src + '&t=' + Date.now();
      setLiveHint('重新载入中…', 2600);
    });
    window.addEventListener('hashchange', () => {
      setModule(location.hash === '#live' ? 'live' : 'patrol', { hash: false });
    });
    setModule(location.hash === '#live' ? 'live' : 'patrol', { hash: false });
    loadKbMeta();
  }

  function setLiveHint(text, revertMs) {
    const el = $('liveFrameHint');
    if (!el) return;
    el.textContent = text;
    if (revertMs) {
      setTimeout(() => { el.textContent = '摄像头已接入 · 画面源可在模块内切换'; }, revertMs);
    }
  }

  async function loadKbMeta() {
    try {
      const d = await (await fetch('/api/kb/stats')).json();
      if ($('moduleKb')) {
        $('moduleKb').textContent = `知识库 ${d.docs || 0} 篇 · ${d.chunks || 0} 段已索引`;
      }
    } catch (e) { /* 统计失败不影响页面 */ }
  }

  function pausePatrol() {
    if (state.playing) { state.playing = false; updatePlayButton(); }
    try { TTS.cancel(); } catch (e) { /* 语音未初始化时忽略 */ }
  }

  function setModule(name, opts) {
    const isLive = name === 'live';
    const patrol = $('modPatrol');
    const live = $('modLive');
    if (!patrol || !live) return;
    document.querySelectorAll('.module-tab').forEach((t) => {
      const on = t.dataset.module === name;
      t.classList.toggle('active', on);
      t.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    patrol.hidden = isLive;
    live.hidden = !isLive;
    document.body.dataset.module = name;

    if (isLive) {
      pausePatrol();     // 切走时停素材回放与小鹿播报，避免两个画面同时动
      const frame = $('liveFrame');
      if (frame && !frame.src) {
        $('liveFrameMask').hidden = false;
        frame.src = frame.dataset.src;      // 首次切到本模块才接摄像头
        setLiveHint('正在接入摄像头…', 4000);
      }
      if (!opts || opts.hash !== false) history.replaceState(null, '', '#live');
    } else {
      try {
        const w = $('liveFrame') && $('liveFrame').contentWindow;
        if (w && w.speechSynthesis) w.speechSynthesis.cancel();
      } catch (e) { /* 跨文档语音取消失败可忽略 */ }
      if (!opts || opts.hash !== false) history.replaceState(null, '', location.pathname + location.search);
      resizeCanvas();
    }
  }

  function initAgentModel() {
    if (!window.DeerLLM) return;
    modelSel = window.DeerLLM.createSelector($('agentModelHost'), {});
  }

  /* ---------- 事件绑定 ---------- */
  function bindControls() {
    $('btnPlay').addEventListener('click', togglePlay);
    $('btnReplay').addEventListener('click', () => { setIndex(0); state.accTime = 0; loadFrame(true); });
    $('btnPrev').addEventListener('click', () => { state.playing = false; updatePlayButton(); setIndex(state.index - 1); loadFrame(true); });
    $('btnNext').addEventListener('click', () => { state.playing = false; updatePlayButton(); setIndex(state.index + 1); loadFrame(true); });
    $('seekRange').addEventListener('input', (e) => {
      state.playing = false; updatePlayButton();
      setIndex(Number(e.target.value)); loadFrame(true);
    });
    $('speedSelect').addEventListener('change', (e) => { state.speed = Number(e.target.value); state.accTime = 0; });
    $('confRange').addEventListener('input', (e) => {
      state.conf = Number(e.target.value);
      $('confText').textContent = state.conf.toFixed(2);
      setRangeFill(e.target);
      loadFrame(true);
    });
    $('mappingSelect').addEventListener('change', (e) => {
      const mode = e.target.value;
      state.mapMode = mode;
      if (mode === 'swap') { state.map0 = '饮水 drinking'; state.map1 = '采食 eating'; }
      else if (mode === 'raw') { state.map0 = '0'; state.map1 = '1'; }
      else { state.map0 = '采食 eating'; state.map1 = '饮水 drinking'; }
      loadFrame(true);
    });
    $('btnReinfer').addEventListener('click', () => startPreprocess(true));
    $('btnClearTrail').addEventListener('click', () => {
      state.trailHistory.clear();
      state.trailClearedAt = state.index;
      if (state.lastResult) drawCanvas(state.lastResult, state.index);
    });
    $('btnClearPulse').addEventListener('click', (e) => {
      clearPulse();
      const btn = e.currentTarget;
      btn.textContent = '已清空';
      setTimeout(() => { btn.textContent = '清空'; }, 1200);
    });
    // 巡检动态翻动：鼠标滚轮直接翻（鼠标放面板任意位置都行），▲▼ 作辅助
    $('btnPulseNewer').addEventListener('click', () => pagePulse(-1));
    $('btnPulseOlder').addEventListener('click', () => pagePulse(1));
    const pulseList = $('pulseList');
    const pulsePanel = pulseList && pulseList.closest('.pulse-panel');
    if (pulsePanel && pulseList) {
      pulsePanel.addEventListener('wheel', (e) => {
        if (!e.deltaY) return;
        // 内容不足一屏：不拦截，交还给页面滚动
        if (pulseList.scrollHeight <= pulseList.clientHeight + 1) return;
        const atTop = pulseList.scrollTop <= 0;
        const atBottom = pulseList.scrollTop + pulseList.clientHeight >= pulseList.scrollHeight - 1;
        // 已经翻到顶 / 底，同方向继续滚就交还给页面
        if ((e.deltaY < 0 && atTop) || (e.deltaY > 0 && atBottom)) return;
        e.preventDefault();
        // deltaMode：0=像素 1=行 2=页（Firefox 可能给"行"）
        const step = e.deltaMode === 1 ? e.deltaY * 16
          : (e.deltaMode === 2 ? e.deltaY * pulseList.clientHeight : e.deltaY);
        pulseList.scrollTop += step;
      }, { passive: false });
    }
    let pulseNavTimer = 0;
    $('pulseList').addEventListener('scroll', () => {
      if (pulseNavTimer) return;
      pulseNavTimer = setTimeout(() => { pulseNavTimer = 0; updatePulseNav(); }, 120);
    });
    $('btnFullscreen').addEventListener('click', toggleFullscreen);
    document.addEventListener('keydown', (e) => {
      if (['INPUT', 'SELECT', 'TEXTAREA'].includes(document.activeElement.tagName)) return;
      if (e.code === 'Space') { e.preventDefault(); togglePlay(); }
      else if (e.key === 'ArrowLeft') { e.preventDefault(); $('btnPrev').click(); }
      else if (e.key === 'ArrowRight') { e.preventDefault(); $('btnNext').click(); }
      else if (e.key.toLowerCase() === 'r') $('btnReplay').click();
      else if (e.key.toLowerCase() === 'f') toggleFullscreen();
    });
    document.addEventListener('fullscreenchange', () => {
      $('app').classList.toggle('is-fullscreen', !!document.fullscreenElement);
      resizeCanvas();
    });
  }

  function toggleFullscreen() {
    if (document.fullscreenElement) document.exitFullscreen();
    else {
      const el = document.documentElement;
      (el.requestFullscreen ? el.requestFullscreen() : Promise.resolve())
        .catch(() => $('app').classList.toggle('is-fullscreen'));
      $('app').classList.add('is-fullscreen');
    }
  }

  document.addEventListener('DOMContentLoaded', init);
})();
