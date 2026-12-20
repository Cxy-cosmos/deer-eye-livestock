/* ============================================================
   鹿眸智牧 · 巡检工作流独立大屏
   数据源：/api/camera/status（与硬件实时演示同一个后端状态）
   节点亮灭完全对应真实运行状态，不造假
   ============================================================ */
(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);

  const STEPS = [
    { k: 'start', no: '01', name: '启动巡检' },
    { k: 'capture', no: '02', name: '采集画面' },
    { k: 'detect', no: '03', name: '端侧识别' },
    { k: 'presence', no: '04', name: '鹿在场确认' },
    { k: 'behavior', no: '05', name: '行为判定' },
    { k: 'alert', no: '06', name: '分级预警' },
    { k: 'ai', no: '07', name: 'AI 解读' },
    { k: 'archive', no: '08', name: '归档统计' },
  ];

  const nodes = {};
  const links = [];
  const track = $('wfTrack');
  let lastKey = '';

  /* ---------------- 构建节点 ---------------- */
  STEPS.forEach((s, i) => {
    const node = document.createElement('div');
    node.className = 'wf-node';
    node.dataset.k = s.k;

    const no = document.createElement('span');
    no.className = 'wf-no';
    no.textContent = s.no;
    const name = document.createElement('b');
    name.className = 'wf-name';
    name.textContent = s.name;
    const val = document.createElement('small');
    val.className = 'wf-val';
    val.textContent = '待机';
    const dot = document.createElement('i');
    dot.className = 'wf-dot';

    node.append(no, name, val, dot);
    track.appendChild(node);
    nodes[s.k] = node;

    if (i < STEPS.length - 1) {
      const link = document.createElement('div');
      link.className = 'wf-link';
      track.appendChild(link);
      links.push(link);
    }
  });

  /* ---------------- 渲染 ---------------- */
  function fmt(n, d) {
    const v = Number(n);
    return Number.isFinite(v) ? v.toFixed(d == null ? 0 : d) : '--';
  }

  /** 运行时长：50808s 这种读数不直观，转成 14h06m */
  function fmtUptime(sec) {
    const total = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    if (h > 0) return `${h}h${String(m).padStart(2, '0')}m`;
    if (total >= 60) return `${m}m`;
    return `${total}s`;
  }

  function render(s) {
    const models = s.models || {};
    const behaviorOn = !!models['deer-vision-behavior'];
    const trackOn = !!models['deer-vision-track'];
    const modelOn = behaviorOn || trackOn;
    const present = s.deer_present === true;
    const objects = s.objects || 0;
    const eat = Number(s.eat_sec) || 0;
    const drink = Number(s.drink_sec) || 0;
    const notify = s.notify || {};
    const notifyOn = !!notify.enabled;
    const analysisOn = Object.keys(s.analysis || {}).length > 0;
    const frames = Number(s.frame) || 0;
    const fps = Number(s.read_fps) || 0;

    const set = (k, state, text) => {
      const n = nodes[k];
      if (!n) return;
      n.classList.toggle('on', state === 'on');
      n.classList.toggle('warn', state === 'warn');
      const small = n.querySelector('.wf-val');
      if (small && small.textContent !== text) small.textContent = text;
    };

    // 01 启动巡检
    set('start', s.running ? 'on' : '',
      s.running
        ? (s.mode === 'camera' ? '实时摄像头' : (s.mode === 'demo' ? '演示素材流' : '已启动'))
        : '待机');

    // 02 采集画面
    if (fps > 0) set('capture', 'on', `${fmt(fps)} FPS · ${s.width || '--'}×${s.height || '--'}`);
    else set('capture', s.running ? 'warn' : '', s.running ? '无信号' : '--');

    // 03 端侧识别
    if (modelOn) set('detect', 'on', `${s.model || 'ONNX'} · ${fmt(s.infer_ms)}ms`);
    else set('detect', 'warn', '模型未启用');

    // 04 鹿在场确认
    if (present) set('presence', 'on', `确认 ${s.deer_count || 0} 头`);
    else set('presence', modelOn ? 'warn' : '', modelOn ? '未确认到鹿' : '待判定');

    // 05 行为判定
    if (present && (objects > 0 || eat > 0 || drink > 0)) {
      set('behavior', 'on', `采食 ${fmt(eat, 1)}s · 饮水 ${fmt(drink, 1)}s`);
    } else {
      set('behavior', '', present ? '暂无采食/饮水' : '待判定');
    }

    // 06 分级预警
    const channel = notify.channel === 'dingtalk' ? '钉钉'
      : notify.channel === 'wecom' ? '企业微信'
        : notify.channel === 'serverchan' ? 'Server酱' : 'Webhook';
    set('alert', notifyOn ? 'on' : '', notifyOn ? `${channel}已开启` : '未开启');

    // 07 AI 解读
    set('ai', analysisOn ? 'on' : '', analysisOn ? '画面解析中' : '未启用');

    // 08 归档统计
    set('archive', frames > 0 ? 'on' : '', frames > 0 ? `${frames} 帧 · ${fmtUptime(s.uptime)}` : '0 帧');

    // 连接线：前一步亮则亮
    links.forEach((a, i) => {
      const prev = nodes[STEPS[i].k];
      a.classList.toggle('hot', !!prev && prev.classList.contains('on'));
    });

    // 当前步：最后一个已亮的节点
    let currentKey = '';
    STEPS.forEach((step) => {
      const n = nodes[step.k];
      n.classList.remove('current');
      if (n.classList.contains('on') || n.classList.contains('warn')) currentKey = step.k;
    });
    if (currentKey) nodes[currentKey].classList.add('current');

    // 头部与底部摘要
    const done = STEPS.filter((step) => nodes[step.k].classList.contains('on')).length;
    const warnSteps = STEPS.filter((step) => nodes[step.k].classList.contains('warn'));
    $('wfProgress').textContent = `${done} / ${STEPS.length} 步`;

    if (!s.running) {
      $('wfSource').textContent = '未接入画面';
      $('wfSummary').textContent = '巡检服务在线，等待开始播放 / 接入摄像头';
    } else {
      $('wfSource').textContent = s.mode === 'camera' ? '实时摄像头' : '演示素材流';
      const parts = [];
      if (s.device) parts.push(s.device);
      if (modelOn) parts.push(`${s.model || 'ONNX'} · ${fmt(s.infer_ms)}ms`);
      if (present) parts.push(`确认 ${s.deer_count || 0} 头鹿`);
      else if (modelOn) parts.push('未确认到鹿，AI/推送已暂停');
      if (frames > 0) parts.push(`已巡检 ${frames} 帧`);
      if (warnSteps.length) parts.push(`待处理：${warnSteps.map((x) => x.name).join('、')}`);
      $('wfSummary').textContent = parts.join(' · ');
    }

    const key = JSON.stringify([done, currentKey, warnSteps.map((x) => x.k)]);
    lastKey = key;
  }

  /* ---------------- 轮询 ---------------- */
  async function poll() {
    try {
      const r = await fetch('/api/camera/status', { cache: 'no-store' });
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const s = await r.json();
      render(s);
    } catch (e) {
      $('wfSource').textContent = '服务未启动';
      $('wfSummary').textContent = '连接不上巡检服务，请先双击「启动演示.bat」';
    }
  }

  function tickClock() {
    const d = new Date();
    const p = (n) => String(n).padStart(2, '0');
    $('wfClock').textContent = `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  tickClock();
  setInterval(tickClock, 1000);
  poll();
  setInterval(poll, 900);
})();
