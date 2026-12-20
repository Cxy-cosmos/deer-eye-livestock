/* ============================================================
   鹿眸智牧 · 两页共用的小鹿声线
   目标：同一次演示里音色、语速、音调始终一致
   - 本地普通话女声优先（Huihui → Yaoyao → 其他本地女声），断网也不换人
   - 选中一次后锁定，语音列表异步加载也不会中途换声
   - 固定 rate / pitch，不再按情绪变调
   - 出错只用同一个 voice 重试一次，绝不切备用声
   ============================================================ */
'use strict';

(function () {
  const synth = ('speechSynthesis' in window) ? window.speechSynthesis : null;

  const RATE = 1.05;
  const PITCH = 1.15;
  const VOLUME = 1.0;
  const WAIT_VOICE_MS = 600;

  const state = {
    supported: !!synth,
    voice: null,
    voiceName: '',
    voiceLocal: false,
    speaking: false,
    rate: RATE,
    pitch: PITCH,
    volume: VOLUME,
    lastReason: '',
    speakCount: 0,
    pickedAt: 0,
  };

  const MALE = /kangkang|康康|yunxi|云希|yunyang|云扬|yunhao|云皓|male|男声|david|george|mark|james/i;
  const DIALECT = /northeastern|zhongyuan|cantonese|taiwanese|东北|中原|粤语|台湾|香港/i;
  const LOCAL_GIRL = /huihui|慧慧|yaoyao|瑶瑶|xiaoxiao|晓晓|xiaoyi|晓伊|female|女声/i;

  function isMandarin(v) {
    return /zh[-_]?cn/i.test(v.lang || '') || /mandarin|普通话/i.test(v.name || '');
  }

  function score(v) {
    const name = (v.name || '') + ' ' + (v.voiceURI || '');
    let s = 0;
    if (v.localService) s += 40;          // 本地声最稳：断网、无延迟、不会中途失败
    if (LOCAL_GIRL.test(name)) s += 12;
    if (MALE.test(name)) s -= 100;
    if (DIALECT.test(name)) s -= 20;
    if (isMandarin(v)) s += 6;
    return s;
  }

  function rank() {
    if (!synth) return [];
    const all = synth.getVoices() || [];
    const zh = all.filter((v) => /^zh/i.test(v.lang || '') || isMandarin(v));
    return zh.slice().sort((a, b) => score(b) - score(a));
  }

  /** 只在尚未锁定时选一次；已锁定就永远不换 */
  function lockVoice(force) {
    if (state.voice && !force) return state.voice;
    const ranked = rank();
    if (!ranked.length) return null;
    const best = ranked[0];
    state.voice = best;
    state.voiceName = best.name || best.voiceURI || '';
    state.voiceLocal = !!best.localService;
    state.pickedAt = Date.now();
    state.lastReason = state.voiceLocal ? 'locked:local' : 'locked:remote';
    return best;
  }

  /** 语音列表异步加载：首句前最多等 WAIT_VOICE_MS，之后一旦拿到就锁定 */
  function whenReady(cb) {
    if (!synth) { cb(); return; }
    if (state.voice || rank().length) { lockVoice(); cb(); return; }
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      lockVoice();
      cb();
    };
    try {
      synth.addEventListener('voiceschanged', finish, { once: true });
    } catch (e) {
      synth.onvoiceschanged = finish;
    }
    setTimeout(finish, WAIT_VOICE_MS);
  }

  function apply(u) {
    if (state.voice) {
      u.voice = state.voice;
      u.lang = state.voice.lang || 'zh-CN';
    } else {
      u.lang = 'zh-CN';
    }
    u.rate = state.rate;
    u.pitch = state.pitch;
    u.volume = state.volume;
  }

  // 用户主动打断（点"停止"/被新一句顶掉）时记下代际：这一代绝不允许重试，
  // 否则 Edge 报 interrupted 会走到重试分支，听起来就是"停了又从头念一遍"
  let cancelledGen = 0;

  function cancel() {
    state.speaking = false;
    state.generation = (state.generation || 0) + 1;
    cancelledGen = state.generation;
    if (!synth) return;
    try { synth.cancel(); } catch (e) { /* noop */ }
  }

  /**
   * 朗读一段文本。
   * @returns {boolean} 是否已受理（真正起振由 onStart 通知）
   */
  function speak(text, opts) {
    const cfg = opts || {};
    state.speakCount++;
    if (!synth) { state.lastReason = 'unsupported'; return false; }
    const body = String(text == null ? '' : text).trim();
    if (!body) { state.lastReason = 'empty'; return false; }

    cancel();   // 打断上一段，避免排队叠加
    state.generation = (state.generation || 0) + 1;
    const gen = state.generation;
    let finished = false;
    const finish = (reason) => {
      if (finished) return;
      finished = true;
      // 只有最新一次朗读才能改 speaking，避免旧句子被 cancel 后把新口型关掉
      if (gen === state.generation) state.speaking = false;
      if (reason) state.lastReason = reason;
      if (cfg.onEnd) cfg.onEnd();
    };
    let retried = false;

    function play() {
      let u;
      try { u = new SpeechSynthesisUtterance(body); }
      catch (e) { state.lastReason = 'utterance-error'; finish('utterance-error'); return; }
      apply(u);
      u.onstart = () => {
        if (gen === state.generation) state.speaking = true;
        state.lastReason = state.voiceLocal ? 'speaking:local' : 'speaking:remote';
        if (cfg.onStart) cfg.onStart();
      };
      u.onend = () => finish('ended');
      u.onerror = (ev) => {
        const err = (ev && ev.error) || 'unknown';
        // 被用户停止 / 被新一句顶掉 → 直接结束，绝不重读
        const userStopped = gen <= cancelledGen
          || err === 'canceled'
          || err === 'interrupted'
          || err === 'interrupted-by-user';
        if (userStopped) {
          finish('stopped');
          return;
        }
        // 同一个 voice 重试一次：解决 Chrome 偶发 synthesis-failed
        if (!retried) {
          retried = true;
          state.lastReason = 'retry:' + err;
          setTimeout(() => {
            if (gen <= cancelledGen) { finish('stopped'); return; }   // 重试途中被停止
            try { synth.speak(u2()); } catch (e) { finish('retry-speak-error:' + e.message); }
          }, 80);
          return;
        }
        finish('error:' + err);
      };
      try {
        synth.speak(u);
      } catch (e) {
        if (gen <= cancelledGen) { finish('stopped'); return; }   // 已停止，不再补读
        if (!retried) {
          retried = true;
          setTimeout(() => {
            if (gen <= cancelledGen) { finish('stopped'); return; }
            try { synth.speak(u2()); } catch (e2) { finish('speak-error:' + e2.message); }
          }, 80);
          return;
        }
        finish('speak-error:' + e.message);
      }
    }

    // 重试用同一个 voice（state.voice 已锁定），音色不会变
    function u2() {
      const u = new SpeechSynthesisUtterance(body);
      apply(u);
      u.onstart = () => {
        state.speaking = true;
        if (cfg.onStart) cfg.onStart();
      };
      u.onend = () => finish('ended');
      u.onerror = (ev) => finish('retry-error:' + ((ev && ev.error) || 'unknown'));
      return u;
    }

    whenReady(() => {
      // Chrome/Edge：cancel 后需极短延迟再 speak，否则可能不出声
      setTimeout(play, 40);
    });
    state.speaking = true;   // 视觉先响应，口型不必等真正起振
    return true;
  }

  function getState() {
    return {
      supported: state.supported,
      activeVoice: state.voiceName || '浏览器默认',
      voiceName: state.voiceName,
      local: state.voiceLocal,
      rate: state.rate,
      pitch: state.pitch,
      volume: state.volume,
      speaking: state.speaking,
      speakCount: state.speakCount,
      reason: state.lastReason,
    };
  }

  // 等语音列表稳定再锁定：Edge 首次 getVoices() 可能只有在线声，稍后本地 Huihui 才出现。
  // 若一开始就锁，会把"在线声"钉死，断网时反而没声；这里用一次防抖再选。
  let warmTimer = null;
  function scheduleLock(delay) {
    clearTimeout(warmTimer);
    warmTimer = setTimeout(() => {
      if (!state.voice) {
        try { lockVoice(); } catch (e) { /* noop */ }
      }
    }, delay);
  }

  if (synth) {
    try {
      synth.addEventListener('voiceschanged', () => scheduleLock(250));
    } catch (e) { /* 老浏览器忽略 */ }
    setTimeout(() => scheduleLock(0), 900);
  }

  window.DeerVoice = {
    supported: !!synth,
    speak,
    cancel,
    getState,
    /** 供页面启动时预热：延迟选声，给本地语音留出加载时间 */
    warmup: () => { scheduleLock(450); },
  };
})();
