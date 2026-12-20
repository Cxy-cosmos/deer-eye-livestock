/* ============================================================
   鹿眸智牧 · 语音唤醒 + 语音提问（浏览器端，零后端依赖）
   ------------------------------------------------------------
   用浏览器自带的 SpeechRecognition（Edge / Chrome 支持）做两件事：
     1. 常驻监听唤醒词：「小鹿小鹿」「你好小鹿」「嘿小鹿」
     2. 唤醒后把接下来那句话当成提问，交给页面现有的 ask() 走问答流程

   设计要点
   - 只有一个识别会话：capturing=false 时只认唤醒词，true 时把下一句当命令
   - 小鹿自己说话时自动暂停识别，避免把自己的声音听成指令（防止自唤醒）
   - 浏览器静音超时会自己结束识别，这里自动重启；连续报错则退避，不刷屏
   - 断网 / 没麦克风权限时如实说明，并自动关闭，不做无声空转
   - 唤醒只响一声轻提示音（WebAudio），不等语音合成，保证"一喊就听"

   对外接口
   window.DeerListen = {
     supported(), isOn(), start(), stop(), toggle(),
     onWake(cb), onCommand(cb), onState(cb), getState()
   }
   ============================================================ */
'use strict';

(function () {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;

  // 唤醒词带同音字容错：语音识别常把"小鹿"写成"小路/小鲁/小六"，不认死理
  const WAKE_RE = /(小[鹿路鲁六陆]小[鹿路鲁六陆])|(你好小[鹿路鲁六陆])|(小[鹿路鲁六陆]你好)|(嘿小[鹿路鲁六陆])|(喂小[鹿路鲁六陆])/;

  // 高频识别错字纠正（只放明确的，避免把正常话改歪）
  const FIXES = [
    [/采石|才食|采十/g, '采食'],
    [/引水|饮氺/g, '饮水'],
    [/梅花路|梅花录/g, '梅花鹿'],
    [/轨迹跟中|轨迹根踪/g, '轨迹跟踪'],
    [/巡检指灰|巡检指挥中芯/g, '巡检指挥中心'],
  ];
  const SESSION_MS = 20000;       // 一次唤醒后的连续对话窗口：期间可以直接接着问
  const RESTART_DELAY = 260;      // 识别被动结束后的重启延迟
  const MAX_RESTARTS = 30;        // 一分钟内最多重启次数，防死循环

  const state = {
    supported: !!SR,
    on: false,
    // idle 未开 | standby 等唤醒 | listening 聆听中 | thinking 思考中 | speaking 回答中
    phase: 'idle',
    error: '',
    lastText: '',
    lastWakeAt: 0,
    restarts: 0,
  };

  let rec = null;
  let wantOn = false;
  let running = false;
  let paused = false;          // 小鹿说话时暂停
  let capturing = false;       // 是否在等一句提问（唤醒后整个会话期间都为 true）
  let busy = '';               // '' | 'thinking' | 'speaking'，由页面驱动
  let cmdTimer = 0;
  let restartTimer = 0;
  let pauseSafety = 0;
  let restartWindow = 0;
  let speakDepth = 0;          // 正在朗读的句子数（连续播报时不要中途恢复识别）

  let wakeCb = null;
  let commandCb = null;
  let stateCb = null;

  /* ---------------- 工具 ---------------- */
  const stripPunct = (s) => String(s || '').replace(/[，,。.、；;：:！!？?“”"'（）()\s]/g, '');
  const now = () => Date.now();

  let ac = null;
  function beep(freq) {
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return;
      ac = ac || new AC();
      if (ac.state === 'suspended') ac.resume();
      const o = ac.createOscillator();
      const g = ac.createGain();
      o.type = 'sine';
      o.frequency.value = freq || 880;
      g.gain.setValueAtTime(0.0001, ac.currentTime);
      g.gain.exponentialRampToValueAtTime(0.14, ac.currentTime + 0.02);
      g.gain.exponentialRampToValueAtTime(0.0001, ac.currentTime + 0.22);
      o.connect(g);
      g.connect(ac.destination);
      o.start();
      o.stop(ac.currentTime + 0.24);
    } catch (e) { /* 没声音也不影响识别 */ }
  }

  function getState() {
    return {
      supported: state.supported,
      on: state.on,
      phase: state.phase,
      busy,
      capturing,
      error: state.error,
      lastText: state.lastText,
    };
  }

  function emit() {
    const base = capturing ? 'listening' : (running ? 'standby' : 'starting');
    state.phase = !state.on ? 'idle'
      : (busy || (paused ? 'speaking' : base));
    if (stateCb) {
      try { stateCb(getState()); } catch (e) { /* 页面回调异常不能带崩识别 */ }
    }
  }

  function fail(msg) {
    state.error = msg || '';
    emit();
  }

  /* ---------------- 识别会话 ---------------- */
  function ensureRunning() {
    if (!rec || !wantOn || paused || running) return;
    // 重启频率保护：识别服务异常时不要疯狂重启
    const t = now();
    if (t - restartWindow > 60000) { restartWindow = t; state.restarts = 0; }
    if (state.restarts >= MAX_RESTARTS) {
      fail('语音识别反复中断，已暂停（可再点一次话筒重试）');
      stop();
      return;
    }
    state.restarts += 1;
    try {
      rec.start();
    } catch (e) { /* 已经在跑或状态非法：忽略 */ }
  }

  function build() {
    if (rec) return;
    rec = new SR();
    rec.lang = 'zh-CN';
    rec.continuous = true;
    rec.interimResults = true;
    rec.maxAlternatives = 1;

    rec.onstart = () => {
      running = true;
      if (state.error) state.error = '';
      emit();
    };

    rec.onend = () => {
      running = false;
      emit();
      if (wantOn && !paused) {
        clearTimeout(restartTimer);
        restartTimer = setTimeout(ensureRunning, RESTART_DELAY);
      }
    };

    rec.onerror = (ev) => {
      const err = (ev && ev.error) || '';
      if (err === 'no-speech' || err === 'aborted') return;   // 常态，交给 onend 重启
      if (err === 'not-allowed' || err === 'service-not-allowed') {
        fail('麦克风权限被拒绝：请在地址栏允许麦克风后重试');
        stop();
        return;
      }
      if (err === 'network') {
        fail('语音识别需要联网（浏览器语音服务在云端），已自动关闭');
        stop();
        return;
      }
      fail('语音识别出错：' + err);
    };

    rec.onresult = (ev) => {
      let finalText = '';
      let interim = '';
      for (let i = ev.resultIndex; i < ev.results.length; i += 1) {
        const r = ev.results[i];
        const t = (r[0] && r[0].transcript) || '';
        if (r.isFinal) finalText += t;
        else interim += t;
      }

      // 会话进行中：拿到一句完整的话就走问答
      if (capturing) {
        const raw = stripPunct(finalText);
        if (!raw) return;
        const cmd = raw.replace(WAKE_RE, '');
        if (!cmd) {
          // 只喊了唤醒词：续期会话窗口，继续听
          if (WAKE_RE.test(raw)) startSession();
          return;
        }
        finishCommand(cmd);
        return;
      }

      // 待命状态：只认唤醒词（interim 也能提前响应，体验更跟口）
      const text = stripPunct(finalText || interim);
      if (!WAKE_RE.test(text)) return;

      // 「小鹿小鹿，现在什么情况」一口气说完的：final 里的后半句才可信，
      // interim 可能只是说到一半，先只进入聆听，等 final 再取命令
      const rest = (text.split(WAKE_RE).pop() || '').trim();
      wake(finalText ? rest : '');
    };
  }

  /* ---------------- 唤醒与提问 ---------------- */
  function wake(rest) {
    state.lastWakeAt = now();
    capturing = true;
    busy = '';
    beep(920);
    emit();
    if (wakeCb) {
      try { wakeCb({ text: rest || '' }); } catch (e) { /* 忽略页面异常 */ }
    }
    startSession();
    if (rest && rest.length >= 2) {
      setTimeout(() => finishCommand(rest), 160);
    }
  }

  /** 识别结果的常见错字纠正，让问句更容易命中问答规则 */
  function fixText(s) {
    let out = String(s || '');
    FIXES.forEach(([re, to]) => { out = out.replace(re, to); });
    return out;
  }

  /** 开启/续期会话：窗口内可以直接接着问，不用每次喊唤醒词 */
  function startSession() {
    capturing = true;
    clearTimeout(cmdTimer);
    cmdTimer = setTimeout(endSession, SESSION_MS);
  }

  function endSession() {
    if (!capturing) return;
    capturing = false;
    busy = '';
    emit();
  }

  function finishCommand(text) {
    const cmd = fixText(stripPunct(text).replace(WAKE_RE, ''));
    if (!cmd) { startSession(); emit(); return; }
    state.lastText = cmd;
    beep(1180);
    startSession();     // 回答完还能接着问，工作流不断
    emit();
    if (commandCb) {
      try { commandCb(cmd); } catch (e) { /* 忽略页面异常 */ }
    }
  }

  /** 页面告知"正在思考 / 正在回答"，用于状态条与按钮展示 */
  function setBusy(kind) {
    const v = (kind === 'thinking' || kind === 'speaking') ? kind : '';
    if (v === busy) return;
    busy = v;
    emit();
  }

  /* ---------------- 与小鹿语音互斥 ---------------- */
  function pauseForSpeech() {
    if (!wantOn) return;
    paused = true;
    clearTimeout(pauseSafety);
    // 兜底：万一语音合成的 onEnd 没回来，15 秒后强制恢复监听
    pauseSafety = setTimeout(() => {
      paused = false;
      ensureRunning();
      emit();
    }, 15000);
    try { if (rec && running) rec.stop(); } catch (e) { /* 忽略 */ }
    emit();
  }

  function resumeAfterSpeech() {
    if (!wantOn) return;
    if (speakDepth > 0) return;      // 还有一句在念，等它结束
    paused = false;
    clearTimeout(pauseSafety);
    ensureRunning();
    emit();
  }

  function hookTts() {
    const dv = window.DeerVoice;
    if (!dv || dv.__listenHooked) return;
    const raw = dv.speak;
    dv.speak = function (text, opts) {
      const cfg = Object.assign({}, opts || {});
      const userOnEnd = cfg.onEnd;
      speakDepth += 1;
      cfg.onEnd = function () {
        speakDepth = Math.max(0, speakDepth - 1);
        if (speakDepth === 0) setTimeout(resumeAfterSpeech, 140);
        if (userOnEnd) userOnEnd();
      };
      pauseForSpeech();
      const out = raw.call(dv, text, cfg);
      // 没受理（空文本 / 不支持）时立刻恢复，别把识别卡住
      if (!out) {
        speakDepth = Math.max(0, speakDepth - 1);
        if (speakDepth === 0) setTimeout(resumeAfterSpeech, 60);
      }
      return out;
    };
    dv.__listenHooked = true;
  }

  /* ---------------- 对外接口 ---------------- */
  function start() {
    if (!state.supported) {
      state.error = '当前浏览器不支持语音识别（建议用 Edge / Chrome）';
      emit();
      return false;
    }
    if (wantOn) return true;
    wantOn = true;
    state.on = true;
    state.error = '';
    state.restarts = 0;
    restartWindow = now();
    build();
    hookTts();
    ensureRunning();
    beep(660);      // 开启提示音：顺带在用户手势里解锁 WebAudio
    emit();
    return true;
  }

  function stop() {
    wantOn = false;
    state.on = false;
    capturing = false;
    busy = '';
    paused = false;
    clearTimeout(cmdTimer);
    clearTimeout(restartTimer);
    clearTimeout(pauseSafety);
    try { if (rec) rec.stop(); } catch (e) { /* 忽略 */ }
    running = false;
    emit();
    return false;
  }

  function toggle() {
    return state.on ? stop() : start();
  }

  window.DeerListen = {
    supported: () => state.supported,
    isOn: () => state.on,
    start,
    stop,
    toggle,
    getState,
    setBusy,
    /** 结束当前会话（回答完不想继续听时调用） */
    endSession,
    onWake: (cb) => { wakeCb = cb; },
    onCommand: (cb) => { commandCb = cb; },
    onState: (cb) => { stateCb = cb; },
  };

  // 语音合成可能比本脚本更早加载，这里补一次挂载
  hookTts();
  Promise.resolve().then(hookTts);
})();
