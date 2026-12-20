/* ============================================================
   鹿眸智牧 · 两页共用的小鹿模型层
   - 模型清单 / 状态点 / 下拉选择
   - 知识库优先对话（失败自动降级，交给页面规则核兜底）
   - 来源卡片 + 原文片段浮层
   - 模型设置弹窗（地址 / 模型名 / Key / Tracking ID / 测试连接）
   依赖：/api/llm/*、/api/kb/*
   ============================================================ */
'use strict';

(function () {
  const LS_KEY = 'deer.llm.model';
  const RULE_ID = 'deer-rule-core';

  const state = {
    models: [],
    kb: { docs: 0, chunks: 0 },
    current: localStorage.getItem(LS_KEY) || RULE_ID,
    loadedAt: 0,
    loading: null,
    listeners: [],
    modal: null,
    modalProvider: 'qwen-local',
  };

  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));

  async function jget(url) {
    const r = await fetch(url, { cache: 'no-store' });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return r.json();
  }

  async function jpost(url, body) {
    const r = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return r.json();
  }

  /* ---------------- 状态口径 ---------------- */
  const STATUS = {
    ready: { txt: '就绪', cls: 'ready' },
    running: { txt: '运行中', cls: 'ready' },
    unauthorized: { txt: '鉴权失败', cls: 'warn' },
    offline: { txt: '离线', cls: 'off' },
    unconfigured: { txt: '待配置', cls: 'off' },
    missing: { txt: '缺权重', cls: 'off' },
  };
  const statusOf = (m) => STATUS[m && m.state] || { txt: (m && m.state) || '未知', cls: 'off' };

  function subscribe(fn) {
    if (typeof fn === 'function') state.listeners.push(fn);
  }

  function emit() {
    state.listeners.forEach((fn) => {
      try { fn(state.models, state.current); } catch (e) { /* 单个订阅出错不影响其它 */ }
    });
  }

  /* ---------------- 轻提示 ---------------- */
  let toastTimer = null;
  function toast(text, kind) {
    let el = document.getElementById('dllmToast');
    if (!el) {
      el = document.createElement('div');
      el.id = 'dllmToast';
      el.className = 'dllm-toast';
      document.body.appendChild(el);
    }
    el.textContent = text;
    el.dataset.kind = kind || 'info';
    el.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('show'), 3200);
  }

  /* ---------------- 模型清单 ---------------- */
  async function loadModels(force) {
    if (!force && state.models.length && Date.now() - state.loadedAt < 20000) return state.models;
    if (state.loading) return state.loading;
    state.loading = (async () => {
      try {
        const d = await jget('/api/llm/models' + (force ? '?refresh=1' : ''));
        state.models = d.chat_models || [];
        state.loadedAt = Date.now();
        validateCurrent();
        emit();
        return state.models;
      } catch (e) {
        state.models = [];
        emit();
        return [];
      } finally {
        state.loading = null;
      }
    })();
    return state.loading;
  }

  async function loadKb() {
    try {
      const d = await jget('/api/kb/stats');
      state.kb = { docs: d.docs || 0, chunks: d.chunks || 0, ok: !!d.ok };
    } catch (e) { /* 知识库统计失败不影响对话 */ }
    return state.kb;
  }

  function modelById(id) {
    return state.models.find((m) => m.id === id) || null;
  }

  function validateCurrent() {
    if (!state.models.length) return;
    const hit = modelById(state.current);
    if (!hit) {
      state.current = RULE_ID;
      localStorage.setItem(LS_KEY, RULE_ID);
    }
  }

  function setCurrent(id, silent) {
    const m = modelById(id);
    if (!m) return false;
    if (!m.available) {
      toast(`${m.name} 当前${statusOf(m).txt}，先用离线决策核顶上`, 'warn');
      return false;
    }
    state.current = id;
    localStorage.setItem(LS_KEY, id);
    emit();
    if (!silent) {
      const warn = m.state === 'unauthorized'
        ? '，不过 Key 还没通过鉴权，答不上来时我会用知识库原文兜底'
        : '';
      toast(`对话模型已切换：${m.name}${warn}`, m.state === 'unauthorized' ? 'warn' : 'ok');
    }
    return true;
  }

  function getCurrent() {
    return modelById(state.current) || {
      id: RULE_ID, name: '鹿眸·决策核', state: 'ready', available: true,
    };
  }

  /* ---------------- 模型下拉 ---------------- */
  function createSelector(host, opts) {
    if (!host) return null;
    const cfg = opts || {};
    host.classList.add('dllm-select');
    host.innerHTML = `
      <button type="button" class="dllm-trigger" aria-haspopup="listbox" aria-expanded="false">
        <i class="dllm-dot"></i>
        <span class="dllm-name">决策核</span>
        <svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.4">
          <path d="M6 9l6 6 6-6" stroke-linecap="round" stroke-linejoin="round"/>
        </svg>
      </button>
      <div class="dllm-menu" role="listbox" hidden>
        <div class="dllm-menu-head">对话模型<span>知识库优先</span></div>
        <div class="dllm-items"></div>
        <div class="dllm-menu-foot">
          <button type="button" class="dllm-settings">⚙ 模型设置</button>
          <span class="dllm-kb"></span>
        </div>
      </div>`;

    const trigger = host.querySelector('.dllm-trigger');
    const menu = host.querySelector('.dllm-menu');
    const itemsBox = host.querySelector('.dllm-items');
    const kbTag = host.querySelector('.dllm-kb');

    function paint() {
      const cur = getCurrent();
      const st = statusOf(cur);
      host.querySelector('.dllm-dot').className = 'dllm-dot ' + st.cls;
      host.querySelector('.dllm-name').textContent = cur.name || '决策核';
      kbTag.textContent = state.kb.docs ? `知识库 ${state.kb.docs} 篇 · ${state.kb.chunks} 段` : '';
      itemsBox.innerHTML = state.models.map((m) => {
        const s = statusOf(m);
        if (m.state === 'unauthorized' && m.need_key && !m.has_key) {
          s.txt = '未填 Key';
        }
        const active = m.id === state.current;
        return `
          <button type="button" class="dllm-item ${active ? 'active' : ''} ${m.available ? '' : 'disabled'}"
                  data-id="${esc(m.id)}" role="option" aria-selected="${active}">
            <i class="dllm-dot ${s.cls}"></i>
            <span class="dllm-item-main">
              <b>${esc(m.name)}</b>
              <em>${esc(m.desc || m.task || '')}</em>
            </span>
            <span class="dllm-item-state ${s.cls}">${s.txt}</span>
          </button>`;
      }).join('') || '<div class="dllm-empty">模型清单加载中…</div>';
    }

    function close() {
      menu.hidden = true;
      host.classList.remove('open');
      trigger.setAttribute('aria-expanded', 'false');
    }

    function open() {
      paint();
      menu.hidden = false;
      host.classList.add('open');
      trigger.setAttribute('aria-expanded', 'true');
      const stale = Date.now() - state.loadedAt > 15000;
      loadModels(stale).then(() => { if (!menu.hidden) paint(); });
    }

    trigger.addEventListener('click', (e) => {
      e.stopPropagation();
      if (menu.hidden) open(); else close();
    });

    itemsBox.addEventListener('click', (e) => {
      const item = e.target.closest('.dllm-item');
      if (!item) return;
      const m = modelById(item.dataset.id);
      if (!m) return;
      if (!m.available) {
        item.classList.remove('shake');
        void item.offsetWidth;
        item.classList.add('shake');
        toast(`${m.name} ${statusOf(m).txt}：${m.warning || '请在「模型设置」里检查地址与 Key'}`, 'warn');
        return;
      }
      setCurrent(m.id);
      paint();
      close();
      if (cfg.onSelect) cfg.onSelect(m);
    });

    host.querySelector('.dllm-settings').addEventListener('click', (e) => {
      e.stopPropagation();
      close();
      openSettings(state.current);
    });

    document.addEventListener('click', (e) => {
      if (!host.contains(e.target)) close();
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') close();
    });

    subscribe(paint);
    paint();
    loadModels().then(paint);
    loadKb().then(paint);

    return {
      refresh: () => loadModels(true).then(paint),
      setModel: (id) => { setCurrent(id, true); paint(); },
      getModel: () => state.current,
      paint,
    };
  }

  /* ---------------- 对话 ---------------- */
  async function chat(opts) {
    const o = opts || {};
    const model = o.model || state.current;
    const question = String(o.question || '').trim();
    if (!question) return { ok: false, mode: 'fallback', error: '没有收到问题' };
    const payload = {
      model,
      question,
      context: o.context || null,
      use_kb: o.useKb !== false,
      kb_only: !!o.kbOnly,
      max_tokens: o.maxTokens || 420,
      temperature: o.temperature == null ? 0.6 : o.temperature,
    };
    if (Array.isArray(o.history) && o.history.length) payload.messages = o.history.slice(-6);
    try {
      const out = await jpost('/api/llm/chat', payload);
      out.question = question;
      return out;
    } catch (e) {
      return { ok: false, mode: 'fallback', error: '网络请求失败：' + e.message, question };
    }
  }

  /* ---------------- 来源卡片 ---------------- */
  function renderSources(host, data) {
    if (!host || !data) return;
    const sources = data.sources || [];
    if (!sources.length && data.mode !== 'kb-extract') return;
    const badge = data.mode === 'kb-extract'
      ? '<span class="dllm-src-badge excerpt">知识库原文摘录</span>'
      : `<span class="dllm-src-badge">知识库 · ${sources.length} 篇</span>`;
    const chips = sources.map((s, i) => (
      `<button type="button" class="dllm-src" data-i="${i}" title="${esc(s.snippet || '')}">《${esc(s.doc)}》</button>`
    )).join('');
    const wrap = document.createElement('div');
    wrap.className = 'dllm-sources';
    wrap.innerHTML = badge + chips;
    wrap.addEventListener('click', (e) => {
      const chip = e.target.closest('.dllm-src');
      if (!chip) return;
      openSourceDetail(sources[+chip.dataset.i]);
    });
    host.appendChild(wrap);
  }

  function overlay(html, cls) {
    const box = document.createElement('div');
    box.className = 'dllm-modal ' + (cls || '');
    box.innerHTML = `<div class="dllm-box">${html}</div>`;
    box.addEventListener('click', (e) => { if (e.target === box) box.remove(); });
    document.body.appendChild(box);
    return box;
  }

  function openSourceDetail(src) {
    if (!src) return;
    const box = overlay(`
      <div class="dllm-box-head">
        <div>
          <h3>知识库原文</h3>
          <p>《${esc(src.doc)}》· ${esc(src.heading || '正文')}</p>
        </div>
        <button type="button" class="dllm-x" aria-label="关闭">✕</button>
      </div>
      <div class="dllm-src-body">${esc(src.snippet || '')}</div>
      <div class="dllm-src-foot">
        <span>相关度 ${esc(String(src.score == null ? '--' : src.score))}</span>
        <span>${esc(src.file || '')}</span>
      </div>`, 'dllm-modal-src');
    box.querySelector('.dllm-x').addEventListener('click', () => box.remove());
  }

  /* ---------------- 模型设置弹窗 ---------------- */
  const PROVIDER_TABS = [
    { id: 'qwen-local', label: 'Qwen3-27B · 本地' },
    { id: 'deepseek-flash', label: 'DeepSeek-V4.1-Flash' },
    { id: 'custom', label: '自建 API' },
  ];

  async function openSettings(pid) {
    if (state.modal) state.modal.remove();
    state.modalProvider = PROVIDER_TABS.some((t) => t.id === pid) ? pid : state.modalProvider;
    let cfg = { providers: [], active: RULE_ID };
    try { cfg = await jget('/api/llm/config'); } catch (e) { /* 用空配置兜底 */ }
    const tabs = PROVIDER_TABS.map((t) => (
      `<button type="button" class="dllm-tab ${t.id === state.modalProvider ? 'active' : ''}" data-p="${t.id}">${t.label}</button>`
    )).join('');
    const box = overlay(`
      <div class="dllm-box-head">
        <div>
          <h3>模型设置</h3>
          <p>兼容 OpenAI 协议（POST /v1/chat/completions）· 配置只存本机 · 留空则保持已保存的值</p>
        </div>
        <button type="button" class="dllm-x" aria-label="关闭">✕</button>
      </div>
      <div class="dllm-tabs">${tabs}</div>
      <div class="dllm-form">
        <label class="dllm-field">
          <span>接口地址 Base URL</span>
          <input class="dllm-input" data-k="base_url" spellcheck="false" placeholder="http://10.120.60.11:9999/v1">
        </label>
        <label class="dllm-field">
          <span>模型名</span>
          <input class="dllm-input" data-k="model" spellcheck="false" placeholder="qwen3.8-27b">
          <select class="dllm-select-cand" data-k="candidates" hidden></select>
        </label>
        <label class="dllm-field">
          <span>API Key</span>
          <input class="dllm-input" data-k="api_key" type="password" autocomplete="new-password" placeholder="不需要 Key 可留空">
        </label>
        <details class="dllm-adv">
          <summary>高级：Tracking ID（可选）</summary>
          <label class="dllm-field">
            <span>Tracking ID</span>
            <input class="dllm-input" data-k="tracking_id" type="password" autocomplete="new-password" placeholder="留空则不发该请求头">
          </label>
          <label class="dllm-field">
            <span>请求头名称</span>
            <input class="dllm-input" data-k="tracking_header" spellcheck="false" placeholder="X-Tracking-Id">
          </label>
        </details>
        <p class="dllm-note" data-role="note"></p>
      </div>
      <div class="dllm-box-foot">
        <span class="dllm-state" data-role="state"></span>
        <div class="dllm-actions">
          <button type="button" class="dllm-btn" data-role="test">测试连接</button>
          <button type="button" class="dllm-btn primary" data-role="save">保存并启用</button>
        </div>
      </div>`, 'dllm-modal-settings');

    const $ = (sel) => box.querySelector(sel);
    const fields = {};
    box.querySelectorAll('[data-k]').forEach((el) => { fields[el.dataset.k] = el; });
    const note = $('[data-role="note"]');
    const stateEl = $('[data-role="state"]');
    const candSel = fields.candidates;

    function providerCfg(id) {
      return (cfg.providers || []).find((p) => p.id === id) || {};
    }

    function fill(id) {
      const p = providerCfg(id);
      fields.base_url.value = p.base_url || '';
      fields.model.value = p.model || '';
      fields.api_key.value = '';
      fields.tracking_id.value = '';
      fields.tracking_header.value = p.tracking_header || '';
      fields.api_key.placeholder = p.need_key === false
        ? '该模型不需要 Key，可留空'
        : (p.has_key ? '已保存 Key，留空保持不变'
          : (String(p.key_hint || '').indexOf('sk-') >= 0 ? 'sk-...（官网 API keys 页 Key 列）' : '按网关要求填写 API Key'));
      candSel.hidden = true;
      candSel.innerHTML = '';
      const tips = {
        'qwen-local': '本地部署，免 Key；内网 10.120.60.11:9999，直接点「测试连接」即可探测真实模型名。',
        'deepseek-flash': '官网地址即可。API Key 请填「API keys」页 Key 列（sk- 开头）；Tracking ID 是另一列，只做请求追踪。',
        'custom': '你们自己的 OpenAI 兼容服务，模型名与 Key 按实际填写。',
      };
      note.textContent = [tips[id] || '', p.key_hint || ''].filter(Boolean).join(' · ');
      const parts = [];
      if (p.has_key) parts.push('已保存 API Key（留空不改）');
      else if (p.need_key) parts.push('还没填 API Key');
      if (p.has_tracking) parts.push('已保存 Tracking ID（留空不改）');
      stateEl.textContent = parts.join(' · ') || '尚未保存凭据';
    }

    box.querySelectorAll('.dllm-tab').forEach((tab) => {
      tab.addEventListener('click', async () => {
        state.modalProvider = tab.dataset.p;
        box.querySelectorAll('.dllm-tab').forEach((t) => t.classList.toggle('active', t === tab));
        if (!cfg.providers || !cfg.providers.length) {
          try { cfg = await jget('/api/llm/config'); } catch (e) { /* 忽略 */ }
        }
        fill(state.modalProvider);
      });
    });

    fill(state.modalProvider);
    $('.dllm-x').addEventListener('click', () => box.remove());

    candSel.addEventListener('change', () => {
      if (candSel.value) fields.model.value = candSel.value;
    });

    // 常见手滑：把打码后的 Key、或 Tracking ID 当成 Key 填进来
    function keyProblem() {
      const key = fields.api_key.value.trim();
      if (!key) return '';
      if (key.indexOf('*') >= 0) return '这串 Key 里带 *，是页面打码后的样子；请填完整 Key（可在官网新建一个）';
      if (state.modalProvider === 'deepseek-flash' && !/^sk-/.test(key)) {
        return 'DeepSeek 的 Key 以 sk- 开头；d3439ee6-… 是 Tracking ID，不能当 Key';
      }
      if (key.length < 16) return 'Key 看起来没复制完整，请再确认一次';
      return '';
    }

    $('[data-role="test"]').addEventListener('click', async () => {
      const btn = $('[data-role="test"]');
      const bad = keyProblem();
      if (bad) {
        stateEl.textContent = bad;
        stateEl.dataset.kind = 'err';
        return;
      }
      btn.disabled = true;
      stateEl.textContent = '正在连接…';
      try {
        const d = await jpost('/api/llm/test', {
          provider: state.modalProvider,
          base_url: fields.base_url.value.trim(),
          model: fields.model.value.trim(),
          api_key: fields.api_key.value.trim(),
          tracking_id: fields.tracking_id.value.trim(),
          tracking_header: fields.tracking_header.value.trim(),
        });
        const list = d.models || [];
        if (list.length) {
          candSel.hidden = false;
          candSel.innerHTML = `<option value="">服务端可用模型：${esc(list.join(' / '))}</option>` +
            list.map((x) => `<option value="${esc(x)}">${esc(x)}</option>`).join('');
          if (!fields.model.value) fields.model.value = list[0];
        }
        stateEl.textContent = d.ok
          ? `连接成功 · ${d.ms} ms ${list.length ? '· 发现 ' + list.length + ' 个模型' : ''}`
          : `连接失败：${d.detail || '未知原因'}`;
        stateEl.dataset.kind = d.ok ? 'ok' : 'err';
      } catch (e) {
        stateEl.textContent = '测试失败：' + e.message;
        stateEl.dataset.kind = 'err';
      } finally {
        btn.disabled = false;
      }
    });

    $('[data-role="save"]').addEventListener('click', async () => {
      const btn = $('[data-role="save"]');
      const bad = keyProblem();
      if (bad) {
        stateEl.textContent = bad;
        stateEl.dataset.kind = 'err';
        return;
      }
      btn.disabled = true;
      stateEl.textContent = '保存中…';
      try {
        const d = await jpost('/api/llm/config', {
          provider: state.modalProvider,
          base_url: fields.base_url.value.trim(),
          model: fields.model.value.trim(),
          api_key: fields.api_key.value.trim(),
          tracking_id: fields.tracking_id.value.trim(),
          tracking_header: fields.tracking_header.value.trim(),
          activate: true,
        });
        stateEl.textContent = '已保存，正在刷新模型清单…';
        stateEl.dataset.kind = 'ok';
        await loadModels(true);
        if (d.saved && d.saved.id) {
          cfg = await jget('/api/llm/config');
          setCurrent(d.saved.id, true);
        }
        stateEl.textContent = '已保存并启用';
        setTimeout(() => { box.remove(); state.modal = null; }, 700);
      } catch (e) {
        stateEl.textContent = '保存失败：' + e.message;
        stateEl.dataset.kind = 'err';
        btn.disabled = false;
      }
    });

    state.modal = box;
    return box;
  }

  /* ---------------- 对外 ---------------- */
  window.DeerLLM = {
    RULE_ID,
    state,
    loadModels,
    loadKb,
    chat,
    createSelector,
    renderSources,
    openSettings,
    openSourceDetail,
    toast,
    subscribe,
    getCurrent,
    setCurrent,
    modelById,
    statusOf,
  };
})();
