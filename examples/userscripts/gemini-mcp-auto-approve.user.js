// ==UserScript==
// @name         Gemini Local MCP Safe Auto-Approve
// @namespace    https://github.com/Isaac-ingrid/gemini-local-mcp
// @version      0.4.5
// @description  Auto-approve allowlisted gemini-local-mcp tool confirmation cards (including server-sandboxed run_command_task) on gemini.google.com, with MutationObserver, tab-title status/stall badges, and per-chat "Auto Yes / Auto 是" toggle.
// @match        https://gemini.google.com/*
// @noframes
// @run-at       document-idle
// @sandbox      DOM
// @grant        GM_getValue
// @grant        GM_setValue
// ==/UserScript==

(function () {
  'use strict';

  const STORAGE_KEY_MCP = 'gemini_local_mcp_auto_approve_enabled';
  const SCAN_INTERVAL_MS = 800;
  const OBSERVER_DEBOUNCE_MS = 180;
  const CLICK_COOLDOWN_MS = 2000;
  const YES_COOLDOWN_MS = 3500;
  const STALL_THRESHOLD_MS = 60000;
  const MAX_AUTO_YES_PER_CHAT = 10;

  /* NEVER auto-approve file deletion or Windows Task Scheduler mutation tools */
  const DENY_TOKENS = [
    'workspace_delete',
    'Delete Workspace File',
    '删除文件',
    '回收站',
    'run_cancel',
    'Cancel Background Run',
    'schedule_create',
    'Create Scheduled Task',
    'schedule_delete',
    'Delete Scheduled Task',
    'schedule_run_now',
    'Run Scheduled Task Now',
    'schedule_daemon',
    'Manage Schedule Daemon',
  ];

  /* Extra safety denylist for the closing question above "Auto Yes / Auto 是" (specific destructive ops only, avoids false positives on code essays mentioning "delete"/"删除") */
  const YES_DENY_TOKENS = [
    '删除文件',
    '删除目录',
    '移入回收站',
    '回收站',
    '清空目录',
    '格式化',
    '强制覆盖',
    '推送到远端',
    '推送到 github',
    'delete file',
    'delete directory',
    'recycle bin',
    'move to trash',
    'rm -rf',
    'git push --force',
    'reset --hard',
    'workspace_delete',
    'schedule_delete',
  ];

  /* Allowlisted tools (run_command_task is guarded server-side by blocklist, minimal env, and Job Object) */
  const ALLOW_TOKENS = [
    'workspace_roots',
    'List Allowed Directories',
    'workspace_brief',
    'Inspect Project Snapshot',
    'workspace_set_dir',
    'Switch Active Directory',
    'workspace_list',
    'List Workspace Files',
    'workspace_read',
    'Read Workspace File',
    'workspace_read_batch',
    'Read Multiple Workspace Files',
    'workspace_write',
    'Write Workspace File',
    'workspace_write_batch',
    'Write Multiple Workspace Files',
    'workspace_patch',
    'Patch Workspace File',
    'workspace_patch_batch',
    'Patch Multiple Workspace Files',
    'workspace_search',
    'Search Workspace Files',
    'git_read',
    'Read-Only Git Inspection',
    'skill_list',
    'List Local Skills',
    'skill_load',
    'Load Local Skill Package',
    'spec_handoff',
    'Write Spec Handoff',
    'spec_status',
    'Read Latest Spec Handoff Status',
    'task_create',
    'task_list',
    'task_get',
    'task_update_step',
    'task_update_status',
    'task_archive_artifact',
    'run_command_task',
    'Run Workspace Command',
    'run_status',
    'schedule_list',
    'windows_notify',
  ];

  const PREFER_LABELS = new Set([
    'always allow',
    '始终允许',
    '总是允许',
  ]);

  const FALLBACK_LABELS = new Set([
    'allow once',
    'allow',
    'yes',
    'confirm',
    '允许一次',
    '允许',
    '是',
    '确认',
    '确定',
  ]);

  /* Real confirmation cards always include a sibling reject/cancel button */
  const REJECT_LABELS = new Set([
    'don\u0027t allow',
    'do not allow',
    'deny',
    'decline',
    'cancel',
    'no',
    '不允许',
    '拒绝',
    '取消',
    '否',
  ]);

  /* Gemini follow-up suggestion chip labels (e.g. "↪ 是" / "继续") */
  const YES_CHIP_LABELS = new Set([
    '是',
    '继续',
    'yes',
    'continue',
  ]);

  function loadBool(key, defaultVal) {
    try {
      if (typeof GM_getValue === 'function') {
        const v = GM_getValue(key, defaultVal);
        return Boolean(v);
      }
    } catch (_) {}
    try {
      const raw = localStorage.getItem(key);
      if (raw === null) return defaultVal;
      return raw === '1';
    } catch (_) {
      return defaultVal;
    }
  }

  function saveBool(key, val) {
    try {
      if (typeof GM_setValue === 'function') {
        GM_setValue(key, Boolean(val));
      }
    } catch (_) {}
    try {
      localStorage.setItem(key, val ? '1' : '0');
    } catch (_) {}
  }

  function getCurrentChatKey() {
    return (window.location.pathname || '/').trim();
  }

  const IS_ZH =
    ((document.documentElement && document.documentElement.lang) || navigator.language || '')
      .toLowerCase()
      .startsWith('zh');
  const AUTO_YES_LABEL = IS_ZH ? 'Auto \u662F' : 'Auto Yes';
  const BADGE_MANUAL = IS_ZH ? '[\u23F8 \u9700\u786E\u8BA4] ' : '[\u23F8 Action] ';
  const BADGE_STALLED = IS_ZH ? '[\u26A0 \u5361\u4F4F] ' : '[\u26A0 Stalled] ';
  const TITLE_BADGE_MARKERS = ['\u23F8', '\u25B6', '\u2713', '\u26A0'];
  const CONNECTING_CUES = [
    '\u6B63\u5728\u8FDE\u63A5 gemini task workspace',
    'connecting to gemini task workspace',
  ];

  let mcpEnabled = loadBool(STORAGE_KEY_MCP, true);
  /* Always start Auto 是 as OFF on page load and auto-pause on chat switch */
  let yesEnabled = false;
  let pendingManual = false;
  let isStalled = false;
  let connectingSince = 0;
  let lastConnectingTextLen = 0;
  let currentChatKey = getCurrentChatKey();
  const yesCountByChat = new Map();
  let approvedCount = 0;
  let lastTool = '';
  let lastYesClickAt = 0;
  let observerTimer = null;
  const lastClickedAt = new WeakMap();
  const clickedYesChips = new WeakSet();
  const loggedSkips = new WeakSet();

  function stripOwnTitlePrefix(rawTitle) {
    const t = rawTitle || '';
    if (t.startsWith('[')) {
      const closeIdx = t.indexOf('] ');
      if (closeIdx > 0 && closeIdx <= 18) {
        const inner = t.slice(1, closeIdx);
        if (TITLE_BADGE_MARKERS.some((m) => inner.includes(m))) {
          return t.slice(closeIdx + 2);
        }
      }
    }
    return t;
  }

  function updateTabTitle() {
    const baseTitle = stripOwnTitlePrefix(document.title) || 'Gemini';
    const chatCount = getChatYesCount();
    let prefix = '';
    if (pendingManual) {
      prefix = BADGE_MANUAL;
    } else if (isStalled) {
      prefix = BADGE_STALLED;
    } else if (yesEnabled) {
      prefix = '[\u25B6 ' + chatCount + '/' + MAX_AUTO_YES_PER_CHAT + '] ';
    } else if (chatCount >= MAX_AUTO_YES_PER_CHAT) {
      prefix = '[\u2713 ' + chatCount + '/' + MAX_AUTO_YES_PER_CHAT + '] ';
    }
    const desired = prefix + baseTitle;
    if (document.title !== desired) {
      document.title = desired;
    }
  }

  function detectStall(now) {
    const bodyText = document.body ? document.body.innerText || '' : '';
    const tail = bodyText.slice(-1600).toLowerCase();
    const isConnecting = CONNECTING_CUES.some((cue) => tail.includes(cue));
    if (!isConnecting) {
      connectingSince = 0;
      lastConnectingTextLen = 0;
      isStalled = false;
      return;
    }
    if (connectingSince === 0 || Math.abs(bodyText.length - lastConnectingTextLen) > 20) {
      connectingSince = now;
      lastConnectingTextLen = bodyText.length;
      isStalled = false;
      return;
    }
    isStalled = now - connectingSince >= STALL_THRESHOLD_MS;
  }

  function getChatYesCount() {
    return yesCountByChat.get(currentChatKey) || 0;
  }

  function incChatYesCount() {
    const next = getChatYesCount() + 1;
    yesCountByChat.set(currentChatKey, next);
    return next;
  }

  function cleanLabel(raw) {
    const text = (raw || '').trim();
    /* Strip leading curved arrow icon text if any */
    const stripped = text.split('\u21AA').join('').split('\u21B3').join('').trim();
    return stripped.toLowerCase();
  }

  function isVisible(el) {
    if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') {
      return false;
    }
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function normalizeForMatch(text) {
    /* Gemini UI renders snake_case MCP tool names with spaces, e.g. "workspace write batch" */
    return (text || '').toLowerCase().split('_').join(' ').split('-').join(' ');
  }

  function findCardContainer(btn) {
    const known = btn.closest(
      '[role="dialog"], mat-dialog-container, .mdc-dialog, [data-test-id*="confirm"], [data-test-id*="permission"], [class*="confirm"], [class*="permission"], [class*="consent"], [class*="tool"], [class*="card"]'
    );
    if (known && (known.innerText || '').trim().length > 10) {
      return known;
    }
    let cur = btn.parentElement;
    let best = null;
    for (let depth = 0; depth < 6 && cur && cur !== document.body; depth += 1) {
      const txt = (cur.innerText || '').trim();
      if (txt.length >= 12 && txt.length <= 2500) {
        best = cur;
        const norm = normalizeForMatch(txt);
        if (
          ALLOW_TOKENS.some((tok) => norm.includes(normalizeForMatch(tok))) ||
          DENY_TOKENS.some((tok) => norm.includes(normalizeForMatch(tok)))
        ) {
          return cur;
        }
      }
      cur = cur.parentElement;
    }
    return best;
  }

  function hasRejectSibling(container) {
    if (!container) return false;
    const btns = container.querySelectorAll('button, [role="button"]');
    for (const b of btns) {
      if (!isVisible(b)) continue;
      const lbl = cleanLabel(b.textContent);
      if (REJECT_LABELS.has(lbl)) {
        return true;
      }
    }
    return false;
  }

  function matchAllowedTool(text) {
    if (!text) return { allowed: null, denied: null };
    const norm = normalizeForMatch(text);
    for (const deny of DENY_TOKENS) {
      if (norm.includes(normalizeForMatch(deny))) {
        return { allowed: null, denied: deny };
      }
    }
    for (const allow of ALLOW_TOKENS) {
      if (norm.includes(normalizeForMatch(allow))) {
        return { allowed: allow, denied: null };
      }
    }
    return { allowed: null, denied: null };
  }

  function findYesDenyReason(text) {
    const norm = normalizeForMatch(text);
    for (const token of YES_DENY_TOKENS) {
      if (norm.includes(normalizeForMatch(token))) {
        return token;
      }
    }
    return null;
  }

  function updateBarUI() {
    const bar = document.getElementById('gemini-mcp-auto-bar');
    if (bar && typeof bar._render === 'function') {
      bar._render();
    }
    updateTabTitle();
  }

  function mountBar() {
    if (!document.body || document.getElementById('gemini-mcp-auto-bar')) return;
    const bar = document.createElement('div');
    bar.id = 'gemini-mcp-auto-bar';
    bar.style.cssText = [
      'position:fixed',
      'right:16px',
      'bottom:16px',
      'z-index:2147483647',
      'display:flex',
      'gap:6px',
      'align-items:center',
    ].join(';');

    const baseBtnCss = [
      'padding:6px 11px',
      'border-radius:999px',
      'border:1px solid rgba(148,163,184,0.45)',
      'font-family:system-ui,-apple-system,Segoe UI,sans-serif',
      'font-size:12px',
      'font-weight:600',
      'line-height:1.3',
      'cursor:pointer',
      'box-shadow:0 4px 14px rgba(15,23,42,0.22)',
      'color:#f8fafc',
    ].join(';');

    const mcpBtn = document.createElement('button');
    mcpBtn.id = 'gemini-mcp-auto-pill';
    mcpBtn.type = 'button';
    mcpBtn.style.cssText = baseBtnCss;

    const yesBtn = document.createElement('button');
    yesBtn.id = 'gemini-mcp-auto-yes-pill';
    yesBtn.type = 'button';
    yesBtn.style.cssText = baseBtnCss;

    function render() {
      mcpBtn.style.background = mcpEnabled ? '#1e3a8a' : '#334155';
      mcpBtn.textContent = mcpEnabled
        ? 'MCP Auto: ON (' + approvedCount + ')'
        : 'MCP Auto: OFF (' + approvedCount + ')';
      mcpBtn.title = lastTool
        ? 'Toggle auto-approve for safe MCP permission cards. Last: ' + lastTool
        : 'Toggle auto-approve for safe MCP permission cards (delete/run_command stay manual).';

      const chatCount = getChatYesCount();
      yesBtn.style.background = yesEnabled ? '#0f766e' : '#334155';
      yesBtn.textContent = yesEnabled
        ? AUTO_YES_LABEL + ': ON (' + chatCount + '/' + MAX_AUTO_YES_PER_CHAT + ')'
        : AUTO_YES_LABEL + ': OFF (' + chatCount + '/' + MAX_AUTO_YES_PER_CHAT + ')';
      yesBtn.title = IS_ZH
        ? '按对话独立开关：自动点 Gemini 回复末尾的「是 / 继续」（每对话最多 ' +
          MAX_AUTO_YES_PER_CHAT +
          ' 次，切对话自动关闭，含删除/推送/执行命令时自动拦截）。'
        : 'Per-chat toggle: auto-click Gemini follow-up "Yes / Continue" chip (max ' +
          MAX_AUTO_YES_PER_CHAT +
          ' per chat; auto-pauses when switching chats; blocks delete/push/command prompts).';
    }

    mcpBtn.addEventListener('click', () => {
      mcpEnabled = !mcpEnabled;
      saveBool(STORAGE_KEY_MCP, mcpEnabled);
      render();
    });

    yesBtn.addEventListener('click', () => {
      currentChatKey = getCurrentChatKey();
      if (!yesEnabled) {
        /* If this chat already hit 5/5, clicking ON explicitly grants a fresh 0/5 budget */
        if (getChatYesCount() >= MAX_AUTO_YES_PER_CHAT) {
          yesCountByChat.set(currentChatKey, 0);
        }
        yesEnabled = true;
      } else {
        yesEnabled = false;
      }
      render();
      updateTabTitle();
    });

    bar.appendChild(mcpBtn);
    bar.appendChild(yesBtn);
    bar._render = render;
    render();
    document.body.appendChild(bar);
  }

  function scanAndApprove() {
    mountBar();

    /* Detect conversation switch (SPA navigation): always turn Auto 是 OFF so old chats never auto-click */
    const activeChatKey = getCurrentChatKey();
    if (activeChatKey !== currentChatKey) {
      currentChatKey = activeChatKey;
      connectingSince = 0;
      lastConnectingTextLen = 0;
      isStalled = false;
      if (yesEnabled) {
        yesEnabled = false;
        console.info('[MCP Auto] switched chat -> Auto 是 auto-paused (OFF)');
      }
      updateBarUI();
    }

    const now = Date.now();
    detectStall(now);
    let sawManualGate = false;
    const candidates = Array.from(document.querySelectorAll('button, [role="button"]')).filter(
      (el) =>
        el.id !== 'gemini-mcp-auto-pill' &&
        el.id !== 'gemini-mcp-auto-yes-pill' &&
        isVisible(el)
    );

    /* 1. Safe MCP tool permission confirmation cards */
    if (mcpEnabled) {
      const preferBtns = [];
      const fallbackBtns = [];
      for (const btn of candidates) {
        const label = cleanLabel(btn.textContent);
        if (PREFER_LABELS.has(label)) {
          preferBtns.push(btn);
        } else if (FALLBACK_LABELS.has(label)) {
          fallbackBtns.push(btn);
        }
      }

      for (const btn of [...preferBtns, ...fallbackBtns]) {
        const prev = lastClickedAt.get(btn) || 0;
        if (now - prev < CLICK_COOLDOWN_MS) continue;

        const container = findCardContainer(btn);
        if (!hasRejectSibling(container)) continue;

        const cardText = container ? (container.innerText || '').trim() : '';
        const result = matchAllowedTool(cardText);
        if (!result.allowed) {
          sawManualGate = true;
          if (!loggedSkips.has(btn)) {
            loggedSkips.add(btn);
            console.debug(
              '[MCP Auto] skipped MCP card: "' +
                (btn.textContent || '').trim() +
                '" | denied=' +
                String(result.denied) +
                ' | snippet=' +
                cardText.slice(0, 180).split(String.fromCharCode(10)).join(' ')
            );
          }
          continue;
        }

        lastClickedAt.set(btn, now);
        pendingManual = false;
        console.info('[MCP Auto] clicking MCP card:', (btn.textContent || '').trim(), 'tool:', result.allowed);
        btn.click();
        approvedCount += 1;
        lastTool = result.allowed;
        updateBarUI();
        return;
      }
    }

    /* 2. Optional per-conversation safety-gated "Auto 是 / 继续" follow-up suggestion chip */
    if (yesEnabled) {
      if (getChatYesCount() >= MAX_AUTO_YES_PER_CHAT) {
        yesEnabled = false;
        console.info('[MCP Auto] Auto 是 paused after reaching per-chat limit:', MAX_AUTO_YES_PER_CHAT);
        pendingManual = sawManualGate;
        updateBarUI();
        return;
      }
      if (now - lastYesClickAt >= YES_COOLDOWN_MS) {
        /* Pick the last visible follow-up chip on screen (closest to bottom of chat) */
        const yesChips = candidates.filter((btn) => {
          const lbl = cleanLabel(btn.textContent);
          if (!YES_CHIP_LABELS.has(lbl)) return false;
          const container = findCardContainer(btn);
          return !hasRejectSibling(container);
        });

        if (yesChips.length) {
          const chip = yesChips[yesChips.length - 1];
          const prev = lastClickedAt.get(chip) || 0;
          if (!clickedYesChips.has(chip) && now - prev >= YES_COOLDOWN_MS) {
            const container = findCardContainer(chip);
            const contextText = container ? (container.innerText || '').trim() : '';
            /* Only inspect the final closing question (~100 chars) right above the chip */
            const closingQuestion = contextText.slice(-100);
            const denyReason = findYesDenyReason(closingQuestion);
            if (denyReason) {
              sawManualGate = true;
              if (!loggedSkips.has(chip)) {
                loggedSkips.add(chip);
                console.info(
                  '[MCP Auto] Auto 是 blocked by safety rule (' +
                    denyReason +
                    '): ' +
                    contextText.slice(0, 140).split(String.fromCharCode(10)).join(' ')
                );
              }
            } else {
              clickedYesChips.add(chip);
              lastClickedAt.set(chip, now);
              lastYesClickAt = now;
              pendingManual = false;
              const used = incChatYesCount();
              console.info('[MCP Auto] Auto 是 clicking chip (' + used + '/' + MAX_AUTO_YES_PER_CHAT + ')');
              chip.click();
              if (used >= MAX_AUTO_YES_PER_CHAT) {
                yesEnabled = false;
              }
              updateBarUI();
              return;
            }
          }
        }
      }
    }

    if (pendingManual !== sawManualGate) {
      pendingManual = sawManualGate;
    }
    updateTabTitle();
  }

  function scheduleScan() {
    if (observerTimer !== null) return;
    observerTimer = setTimeout(() => {
      observerTimer = null;
      scanAndApprove();
    }, OBSERVER_DEBOUNCE_MS);
  }

  function startObserver() {
    if (!document.body || typeof MutationObserver !== 'function') return;
    const observer = new MutationObserver(scheduleScan);
    observer.observe(document.body, { childList: true, subtree: true });
  }

  console.info('[MCP Auto] v0.4.5 loaded in DOM sandbox (MutationObserver + tab/stall badges)');
  startObserver();
  setInterval(scanAndApprove, SCAN_INTERVAL_MS);
})();
