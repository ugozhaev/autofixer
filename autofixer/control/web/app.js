(() => {
  const $ = (id) => document.getElementById(id);
  const STORAGE_KEY = "autofixer_bearer_token";
  let sessionToken = "";
  let cookieAuthenticated = false;
  let tgWebApp = null;
  let tgAuthPromise = null;
  let sseReconnectTimer = null;
  const token = () => sessionToken || ($("token") ? $("token").value.trim() : "");
  const hasAuth = () => Boolean(token() || cookieAuthenticated);

  const STATUS_BUCKETS = [
    { id: "all", label: "Все", dot: "dot-muted" },
    { id: "unlabeled", label: "Не размечено", dot: "dot-queued" },
    { id: "deferred", label: "Отложено", dot: "dot-muted" },
    { id: "ready", label: "В очереди", dot: "dot-queued" },
    { id: "in_progress", label: "В работе", dot: "dot-active" },
    { id: "in_review", label: "На ревью", dot: "dot-active" },
    { id: "fixing", label: "На исправлении", dot: "dot-active" },
    { id: "ready_to_merge", label: "На мердже", dot: "dot-attention" },
    { id: "done", label: "Готово", dot: "dot-done" },
    { id: "needs_attention", label: "Требует внимания", dot: "dot-problem" },
  ];

  const SORT_OPTIONS = [
    { id: "attention", label: "Внимание" },
    { id: "updated", label: "Свежие" },
    { id: "cost", label: "Цена" },
    { id: "attempts", label: "Попытки" },
  ];

  const COST_PERIODS = [
    { id: "today", label: "Сегодня" },
    { id: "7d", label: "7д" },
    { id: "30d", label: "30д" },
    { id: "all", label: "Всё" },
  ];

  const COST_DIMS = [
    { id: "project", label: "Проекты" },
    { id: "task", label: "Задачи" },
    { id: "model", label: "Модели" },
    { id: "day", label: "Дни" },
    { id: "status", label: "Статусы" },
  ];

  const STATS_METRICS = [
    { id: "cost", label: "По расходу ($)" },
    { id: "time", label: "По времени" },
  ];

  const STATUS_LABELS = {
    unlabeled: "не размечено",
    queued: "не размечено",
    approved: "не размечено",
    paused: "на паузе",
    held: "не брать",
    quarantined: "карантин",
    deferred: "отложено",
    feature: "отложено",
    ready: "в очереди",
    bug: "в очереди",
    deferred_infra: "ожидает сервис",
    in_progress: "в работе",
    running: "в работе",
    in_review: "на ревью",
    fixing: "на исправлении",
    pr_conflict: "на исправлении",
    ready_to_merge: "на мердже",
    published: "на мердже",
    awaiting_approval: "на мердже",
    review: "на мердже",
    done: "готово",
    merged: "готово",
    already_done: "готово",
    closed_externally: "готово",
    skipped_type: "готово",
    obsolete: "готово",
    completed: "готово",
    report_ready: "готово",
    needs_attention: "требует внимания",
    failed: "требует внимания",
    blocked: "требует внимания",
    rejected: "требует внимания",
    needs_info: "требует внимания",
    needs_human: "требует внимания",
    not_reproducible: "требует внимания",
    budget_exhausted: "требует внимания",
  };

  const MODE_LABELS = {
    chat: "AI-чат",
    note: "инфо",
    note_and_requeue: "инфо + в работу",
    intake: "идея",
  };

  const SESSION_STATUS_LABELS = {
    running: "Работает",
    pausing: "Останавливается…",
    paused: "На паузе",
    chatting: "Отвечает…",
    resume_requested: "Возобновление…",
    completed: "Завершена",
    closed: "Закрыта",
    failed: "Ошибка",
  };

  let sessionPollTimer = null;

  const LIMIT_FIELDS = [
    { key: "daily_cost_usd", label: "Дневной лимит (USD)", step: "0.5" },
    { key: "daily_tokens", label: "Дневной лимит токенов", step: "100000" },
    { key: "max_cost_usd_per_task", label: "Лимит на задачу (USD)", step: "0.5" },
    { key: "max_tokens_per_task", label: "Токенов на задачу", step: "50000" },
    { key: "max_concurrency", label: "Макс. параллельных задач", step: "1" },
  ];

  const state = {
    activeTab: "tasks", // "tasks" | "projects" | "costs"
    status: null,
    projects: [],
    tasks: [],
    statusCounts: {
      all: 0,
      unlabeled: 0,
      deferred: 0,
      ready: 0,
      in_progress: 0,
      in_review: 0,
      fixing: 0,
      ready_to_merge: 0,
      done: 0,
      needs_attention: 0,
    },
    archivedDoneCount: 0,
    filters: { statusGroup: "all", projectId: "", workType: "", query: "", sort: "attention", includeArchived: false },
    selectedTask: null,
    taskDetail: null,
    selectedAttemptId: "",
    attemptRunDetail: null,
    detailSubTab: "overview",
    diffCache: {},
    mergeState: {},
    selectedProjectId: null,
    projectDetail: null,
    models: null,
    sprintCache: {},
    costs: { period: "7d", projectId: "", dim: "project", metric: "cost", data: null },
    modal: null, // { type: "limits"|"task"|"project", projectId, taskKey, title, messages, busy, error, notice, draft, createTicket }
  };

  let sseAbort = null;
  let pollTimer = null;
  let searchTimer = null;
  let lastServicesSig = "";
  let lastProjectsSig = "";

  function loadInitialToken() {
    const hash = window.location.hash || "";
    const match = hash.match(/(?:^|[#&])token=([^&]+)/);
    if (match) {
      const parsed = decodeURIComponent(match[1]).trim();
      if (parsed) {
        localStorage.setItem(STORAGE_KEY, parsed);
        $("token").value = parsed;
      }
      history.replaceState(null, "", window.location.pathname + window.location.search);
      return;
    }
    const saved = localStorage.getItem(STORAGE_KEY) || "";
    if (saved) $("token").value = saved;
  }

  function showError(msg, { allowTgClose = false } = {}) {
    const el = $("errorBanner");
    if (!msg) {
      el.classList.add("hidden");
      el.innerHTML = "";
    } else {
      el.classList.remove("hidden");
      el.innerHTML = "";
      el.appendChild(document.createTextNode(String(msg)));
      if (allowTgClose && tgWebApp && typeof tgWebApp.close === "function") {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn-sm btn-secondary";
        btn.style.marginLeft = "8px";
        btn.textContent = "Закрыть панель";
        btn.onclick = () => {
          try { tgWebApp.close(); } catch (_) {}
        };
        el.appendChild(btn);
      }
    }
  }

  function extractErrorMessage(raw) {
    const s = String(raw || "").trim();
    if (!s) return "Неизвестная ошибка";
    try {
      const obj = JSON.parse(s);
      if (obj && (obj.detail || obj.error)) return String(obj.detail || obj.error);
    } catch (_) {}
    return s;
  }

  async function copyTextSafe(text) {
    const str = String(text || "");
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        await navigator.clipboard.writeText(str);
        return true;
      } catch (_) {}
    }
    try {
      const ta = document.createElement("textarea");
      ta.value = str;
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return Boolean(ok);
    } catch (_) {
      return false;
    }
  }

  function syncMobileNav() {
    const dialogOpen = Boolean(state.modal && state.modal.type !== "limits");
    const hasDetail =
      (state.activeTab === "tasks" && Boolean(state.selectedTask)) ||
      (state.activeTab === "projects" && Boolean(state.selectedProjectId));
    const drawerOpen = Boolean($("intakeDrawer") && !$("intakeDrawer").classList.contains("hidden"));
    document.body.classList.toggle("dialog-open", dialogOpen);
    document.body.classList.toggle("detail-open", hasDetail);
    const filterHdr = $("tasksFilterHeader");
    if (filterHdr) {
      filterHdr.classList.toggle("hidden", dialogOpen || state.activeTab !== "tasks" || hasDetail);
    }
    if (tgWebApp && tgWebApp.BackButton) {
      if (state.modal || hasDetail || drawerOpen) tgWebApp.BackButton.show();
      else tgWebApp.BackButton.hide();
    }
  }

  function handleMobileBack() {
    if (state.modal) {
      closeModal();
      return;
    }
    if ($("intakeDrawer") && !$("intakeDrawer").classList.contains("hidden")) {
      $("intakeDrawer").classList.add("hidden");
      syncMobileNav();
      return;
    }
    if (state.activeTab === "tasks" && state.selectedTask) {
      state.selectedTask = null;
      state.taskDetail = null;
      renderTaskList();
      renderTaskDetail();
      syncMobileNav();
      return;
    }
    if (state.activeTab === "projects" && state.selectedProjectId) {
      state.selectedProjectId = null;
      state.projectDetail = null;
      renderProjectList();
      renderProjectDetail();
      syncMobileNav();
    }
  }

  function formatTelegramAuthError(err) {
    const msg = String((err && err.message) || err || "Неизвестная ошибка");
    if (msg.includes("expired initData auth_date")) {
      return `Сессия Telegram устарела — закройте панель (✕) и откройте её заново из бота (${msg})`;
    }
    return `Ошибка входа через Telegram: ${msg}`;
  }

  async function checkExistingSession() {
    try {
      const resp = await fetch("/api/v1/auth/session", {
        method: "GET",
        credentials: "same-origin",
      });
      if (!resp.ok) return false;
      const data = await resp.json();
      if (data && data.authenticated) {
        cookieAuthenticated = true;
        return true;
      }
    } catch (_) {}
    return false;
  }

  async function authenticateTelegram() {
    if (!tgWebApp || !tgWebApp.initData) {
      throw new Error("Отсутствуют данные Telegram WebApp");
    }
    if (tgAuthPromise) return tgAuthPromise;
    tgAuthPromise = (async () => {
      const resp = await fetch("/api/v1/auth/telegram", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ init_data: tgWebApp.initData }),
      });
      if (!resp.ok) throw new Error(extractErrorMessage(await resp.text()));
      const data = await resp.json();
      const nextTok = String(data.token || "");
      if (!nextTok) throw new Error("Сервер не вернул токен сессии");
      sessionToken = nextTok;
      cookieAuthenticated = true;
      return sessionToken;
    })();
    try {
      return await tgAuthPromise;
    } finally {
      tgAuthPromise = null;
    }
  }

  async function api(path, method = "GET", body = null, _retried = false) {
    const t = token();
    if (!hasAuth()) throw new Error("Введите Bearer token и нажмите Connect");
    const headers = {};
    if (t) headers.Authorization = "Bearer " + t;
    const isPost = method === "POST";
    if (body !== null || isPost) headers["Content-Type"] = "application/json";
    if (isPost) {
      headers["Idempotency-Key"] = "web-" + Date.now() + "-" + Math.random().toString(36).slice(2);
    }
    const payload = isPost ? JSON.stringify(body === null ? {} : body) : (body ? JSON.stringify(body) : null);
    const resp = await fetch(path, {
      method,
      credentials: "same-origin",
      headers,
      body: payload,
    });
    if (resp.status === 401 && !_retried && tgWebApp && tgWebApp.initData) {
      sessionToken = "";
      cookieAuthenticated = false;
      try {
        await authenticateTelegram();
      } catch (err) {
        throw new Error(formatTelegramAuthError(err));
      }
      return api(path, method, body, true);
    }
    if (!resp.ok) throw new Error(extractErrorMessage(await resp.text()));
    return resp.json();
  }

  function formatTokens(n) {
    const val = Number(n || 0);
    if (val >= 1000000) return `${(val / 1000000).toFixed(1)}M`;
    if (val >= 1000) return `${(val / 1000).toFixed(1)}k`;
    return String(val);
  }

  function formatDuration(sec) {
    const val = Number(sec || 0);
    if (!Number.isFinite(val) || val <= 0) return "—";
    if (val < 1) return "<1с";
    if (val < 60) return `${Math.round(val)}с`;
    const totalSec = Math.round(val);
    if (totalSec < 3600) {
      const m = Math.floor(totalSec / 60);
      const s = totalSec % 60;
      return s > 0 ? `${m}м ${s}с` : `${m}м`;
    }
    const h = Math.floor(totalSec / 3600);
    const m = Math.floor((totalSec % 3600) / 60);
    return m > 0 ? `${h}ч ${m}м` : `${h}ч`;
  }

  function formatRelTime(iso) {
    if (!iso) return "";
    const ts = Date.parse(iso);
    if (Number.isNaN(ts)) return String(iso).slice(11, 16);
    const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
    if (diffSec < 60) return `${diffSec}с назад`;
    if (diffSec < 3600) return `${Math.floor(diffSec / 60)}м назад`;
    if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}ч назад`;
    return `${Math.floor(diffSec / 86400)}д назад`;
  }

  function stripPrBlock(text) {
    return String(text || "").replace(/\n?PR:\n(?:- [^\n]+\n?)*/g, "").trim();
  }

  function statusBadgeText(task) {
    const eff = task.effective_status || task.status || "";
    if (Boolean(task.held) || eff === "held") return "не брать";
    const simple = task.simple_status || "";
    if ((simple === "running" || eff === "running") && task.current_stage) return `в работе: ${task.current_stage}`;
    return STATUS_LABELS[simple] || STATUS_LABELS[eff] || eff || "-";
  }

  function groupDotClass(group) {
    if (group === "active") return "dot-active";
    if (group === "queued") return "dot-queued";
    if (group === "attention") return "dot-attention";
    if (group === "problem") return "dot-problem";
    if (group === "done") return "dot-done";
    return "dot-muted";
  }

  function groupPillClass(group) {
    if (group === "active") return "pill pill-active";
    if (group === "queued") return "pill pill-queued";
    if (group === "attention") return "pill pill-attention";
    if (group === "problem") return "pill pill-problem";
    if (group === "done") return "pill pill-done";
    return "pill";
  }

  function serviceStatusLabel(status) {
    const s = String(status || "").toLowerCase();
    if (s === "ok") return "OK";
    if (s === "auth_error") return "Auth";
    if (s === "unreachable") return "Недоступен";
    if (s === "error") return "Ошибка";
    return "...";
  }

  function serviceDotClass(status) {
    const s = String(status || "").toLowerCase();
    if (s === "ok") return "dot-done";
    if (s === "auth_error" || s === "unreachable" || s === "error") return "dot-danger";
    return "dot-muted";
  }

  function serviceTooltip(svc, clickable = false) {
    const parts = [`${svc.name} (${svc.kind}): ${serviceStatusLabel(svc.status)}`];
    if (svc.detail) parts.push(svc.detail);
    if (svc.latency_ms) parts.push(`${svc.latency_ms}ms`);
    if (svc.checked_at) parts.push(formatRelTime(svc.checked_at));
    if (clickable) parts.push("клик — перепроверить");
    return parts.join(" · ");
  }

  async function recheckServices(projectId = "") {
    try {
      await api("/api/v1/services/check", "POST", projectId ? { project_id: projectId } : {});
      await refreshAll();
    } catch (err) {
      showError(err);
    }
  }

  async function setTaskQueue(projectId, taskKey, payload) {
    try {
      await api(
        `/api/v1/tasks/${encodeURIComponent(projectId)}/${encodeURIComponent(taskKey)}/queue`,
        "POST",
        payload
      );
      await refreshAll();
    } catch (err) {
      showError(err);
    }
  }

  function trackerLabel(type) {
    const t = String(type || "").toLowerCase();
    if (t === "github") return "GitHub";
    if (t === "vibe") return "Vibe";
    if (t === "forgejo") return "Forgejo";
    if (t === "memory") return "Memory";
    return type ? String(type) : "";
  }

  function formatBoardLabel(task) {
    const tr = trackerLabel(task.tracker_type);
    const bid = task.board_id || "";
    if (tr && bid) return `${tr} (${bid})`;
    return tr || bid || "";
  }

  function buildTasksQuery() {
    const p = new URLSearchParams();
    if (state.filters.projectId) p.set("project_id", state.filters.projectId);
    if (state.filters.statusGroup && state.filters.statusGroup !== "all") p.set("status_group", state.filters.statusGroup);
    if (state.filters.workType) p.set("work_type", state.filters.workType);
    if (state.filters.query) p.set("q", state.filters.query);
    if (state.filters.includeArchived) p.set("include_archived", "true");
    p.set("sort", state.filters.sort || "attention");
    p.set("limit", "100");
    return `/api/v1/tasks?${p.toString()}`;
  }

  function buildCostsQuery() {
    const p = new URLSearchParams();
    p.set("period", state.costs.period || "7d");
    if (state.costs.projectId) p.set("project_id", state.costs.projectId);
    return `/api/v1/stats?${p.toString()}`;
  }

  function h(tag, attrs = {}, ...children) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") el.className = v;
      else if (k.startsWith("on") && typeof v === "function") el[k] = v;
      else if (k === "style" && typeof v === "object") Object.assign(el.style, v);
      else if (k === "value") el.value = String(v);
      else if (k === "checked") el.checked = Boolean(v);
      else el.setAttribute(k, v === true ? "" : String(v));
    }
    for (const c of children.flat()) {
      if (c === null || c === undefined || c === false) continue;
      el.append(typeof c === "string" ? document.createTextNode(c) : c);
    }
    return el;
  }

  // --- Rendering ---

  function renderTopBar() {
    const budgets = state.status?.budgets || {};
    const paused = Boolean(budgets.global_paused);
    const cost = Number(budgets.global_daily_cost_usd ?? 0).toFixed(2);
    const limCost = Number(budgets.global_limits?.daily_cost_usd ?? 0).toFixed(0);
    const slots = Number(budgets.active_global ?? 0);
    const maxSlots = Number(budgets.global_limits?.max_concurrency ?? 0);

    $("globalDot").className = "dot " + (state.status ? (paused ? "dot-danger" : "dot-done") : "dot-muted");
    const badge = $("globalBadge");
    badge.className = "pill " + (state.status ? (paused ? "pill-problem" : "pill-done") : "");
    badge.textContent = state.status ? (paused ? "PAUSED" : "ACTIVE") : "OFFLINE";
    const costText = Number(limCost) > 0 ? `$${cost}/$${limCost}` : `$${cost}`;
    const slotsText = maxSlots > 0 ? `${slots}/${maxSlots}` : `${slots}`;
    $("globalMetrics").textContent = state.status ? `${slotsText} · ${costText}` : "Не подключено";

    const svcWrap = $("serviceBadges");
    const svcs = state.status?.services || [];
    const svcSig = JSON.stringify(svcs.map((s) => [s.name, s.status, s.detail, s.latency_ms]));
    if (svcWrap && svcSig !== lastServicesSig) {
      lastServicesSig = svcSig;
      svcWrap.innerHTML = "";
      for (const svc of svcs) {
        const bad = ["auth_error", "unreachable", "error"].includes(svc.status);
        svcWrap.append(
          h(
            "button",
            {
              type: "button",
              class: "svc-pill" + (bad ? " svc-bad" : ""),
              title: serviceTooltip(svc, true),
              onclick: () => recheckServices(),
            },
            h("span", { class: "dot " + serviceDotClass(svc.status) }),
            h("span", {}, svc.name),
            bad ? h("span", { class: "svc-err-tag" }, serviceStatusLabel(svc.status)) : null
          )
        );
      }
    }

    const pBtn = $("pauseToggleBtn");
    pBtn.textContent = paused ? "Resume" : "Pause";
    pBtn.className = paused ? "btn-sm" : "btn-sm btn-danger";

    const panelDlgBtn = $("panelDialogBtn");
    if (panelDlgBtn) {
      const pCount = Number(state.status?.panel_messages_count ?? 0);
      panelDlgBtn.textContent = pCount > 0 ? `Диалог (${pCount})` : "Диалог";
    }

    $("tabTasksCount").textContent = String(state.statusCounts.all ?? state.tasks.length);
    $("tabProjectsCount").textContent = String(state.projects.length);
    $("tabCostsAmount").textContent = `$${cost}`;
    $("tabTasksDot").classList.toggle("hidden", Number(state.statusCounts.attention ?? 0) === 0);
    $("tabProjectsDot").classList.toggle("hidden", !state.projects.some((p) => p.paused));

    const sel = $("ideaProject");
    const projSig = state.projects.map((p) => p.id).join(",");
    if (sel && projSig !== lastProjectsSig) {
      lastProjectsSig = projSig;
      const curVal = sel.value;
      sel.innerHTML = "";
      sel.append(h("option", { value: "" }, "Проект (авто)"));
      for (const p of state.projects) sel.append(h("option", { value: p.id }, p.id));
      sel.value = curVal;
    }
  }

  function renderTabsVisibility() {
    const tab = state.activeTab;
    $("tasksTab").classList.toggle("hidden", tab !== "tasks");
    $("projectsTab").classList.toggle("hidden", tab !== "projects");
    $("costsTab").classList.toggle("hidden", tab !== "costs");
    for (const [id, name] of [
      ["tabTasksBtn", "tasks"],
      ["tabProjectsBtn", "projects"],
      ["tabCostsBtn", "costs"],
    ]) {
      $(id).classList.toggle("active", tab === name);
      $(id).setAttribute("aria-selected", String(tab === name));
    }
    syncMobileNav();
  }

  function renderSortChips() {
    const wrap = $("taskSortChips");
    if (!wrap) return;
    wrap.innerHTML = "";
    wrap.append(h("span", { class: "sort-label" }, "Сорт:"));
    for (const opt of SORT_OPTIONS) {
      wrap.append(
        h(
          "button",
          {
            type: "button",
            class: "chip" + (state.filters.sort === opt.id ? " active" : ""),
            onclick: () => {
              state.filters.sort = opt.id;
              renderSortChips();
              loadTasksOnly();
            },
          },
          opt.label
        )
      );
    }
  }

  function renderStatusSummary() {
    const bar = $("statusSummaryBar");
    bar.innerHTML = "";
    for (const b of STATUS_BUCKETS) {
      const count = Number(state.statusCounts[b.id] ?? 0);
      bar.append(
        h(
          "button",
          {
            type: "button",
            class: "stat-chip" + (state.filters.statusGroup === b.id ? " active" : ""),
            onclick: () => {
              state.filters.statusGroup = b.id;
              loadTasksOnly();
            },
          },
          h("span", { class: "dot " + b.dot }),
          h("span", {}, b.label),
          h("strong", {}, String(count))
        )
      );
    }
    if (state.archivedDoneCount > 0 || state.filters.includeArchived) {
      bar.append(
        h(
          "button",
          {
            type: "button",
            class: "stat-chip" + (state.filters.includeArchived ? " active" : ""),
            title: "Показать завершённые задачи прошлых спринтов и закрытые на бесспринтовых досках",
            onclick: () => {
              state.filters.includeArchived = !state.filters.includeArchived;
              loadTasksOnly();
            },
          },
          h("span", { class: "dot dot-muted" }),
          h("span", {}, "Архив"),
          h("strong", {}, String(state.archivedDoneCount))
        )
      );
    }
  }

  function renderProjectFilterChips() {
    const wrap = $("projectFilterChips");
    wrap.innerHTML = "";
    wrap.append(
      h(
        "button",
        {
          type: "button",
          class: "chip" + (!state.filters.projectId ? " active" : ""),
          onclick: () => {
            state.filters.projectId = "";
            loadTasksOnly();
          },
        },
        "Все проекты"
      )
    );
    for (const p of state.projects) {
      wrap.append(
        h(
          "button",
          {
            type: "button",
            class: "chip" + (state.filters.projectId === p.id ? " active" : ""),
            onclick: () => {
              state.filters.projectId = state.filters.projectId === p.id ? "" : p.id;
              loadTasksOnly();
            },
          },
          p.id
        )
      );
    }
  }

  function workTypeBadge(task) {
    const label = String(task?.work_type_label || "").trim();
    if (!label) return null;
    const raw = String(task?.work_type || task?.task_type || "").trim().toLowerCase();
    const cls =
      raw === "bug"
        ? "pill pill-type-bug"
        : raw === "feature"
          ? "pill pill-type-feature"
          : "pill pill-type-other";
    return { label, cls };
  }

  function deliveryBadgeInfo(task) {
    const ds = task?.delivery_status;
    if (!ds || !ds.badge) return null;
    const tone = String(ds.badge_tone || "queued");
    const cls =
      tone === "done"
        ? "pill pill-done"
        : tone === "problem"
          ? "pill pill-problem"
          : tone === "attention"
            ? "pill pill-attention"
            : "pill pill-queued";
    const tips = [];
    if (ds.stage_verify?.summary) tips.push(`Стенд: ${ds.stage_verify.summary}`);
    if (ds.merge?.reason) tips.push(`Мердж: ${ds.merge.reason}`);
    if (Array.isArray(ds.post_merge?.checks)) {
      for (const c of ds.post_merge.checks) {
        const cTag = c.deferred ? "⏳ (сервис)" : c.ok ? "OK" : "FAIL";
        tips.push(`Прод +${c.window_min || "?"}м: ${cTag}${c.summary ? ` — ${c.summary}` : ""}`);
      }
    }
    if (ds.ui_verify && ds.ui_verify.status && ds.ui_verify.status !== "none") {
      const uiPhase = ds.ui_verify.phase === "staging" ? "стенд" : ds.ui_verify.phase === "prod" ? "прод" : "";
      tips.push(`UI${uiPhase ? ` (${uiPhase})` : ""}: ${ds.ui_verify.summary || ds.ui_verify.status}`);
    }
    return { label: String(ds.badge), cls, title: tips.join("\n") || String(ds.badge) };
  }

  function renderDeliveryStrip(ds, runId) {
    if (!ds) return null;
    const sv = ds.stage_verify || {};
    const pr = ds.pr || {};
    const mg = ds.merge || {};
    const pm = ds.post_merge || {};
    const ui = ds.ui_verify || {};

    const stepClass = (state) => {
      if (state === "passed" || state === "done") return "delivery-step step-done";
      if (state === "failed" || state === "problem") return "delivery-step step-problem";
      if (state === "pending" || state === "attention") return "delivery-step step-attention";
      return "delivery-step step-muted";
    };

    const svState =
      sv.status === "passed"
        ? "done"
        : sv.status === "failed"
          ? "problem"
          : sv.status === "deferred"
            ? "attention"
            : "muted";
    const svLabel =
      sv.status === "passed"
        ? "Стенд ✓"
        : sv.status === "failed"
          ? "Стенд ✗"
          : sv.status === "deferred"
            ? "Стенд ⏳"
            : "Стенд —";

    const prState = pr.status === "merged" ? "done" : pr.status === "open" ? "attention" : "problem";
    const prLabel = pr.status === "merged" ? `PR ✓ (${pr.count || 0})` : pr.status === "open" ? `PR (${pr.count || 0})` : "PR —";

    const mgState =
      mg.status === "auto_merged" || mg.status === "merged"
        ? "done"
        : mg.status === "paused" || mg.status === "blocked"
          ? "problem"
          : mg.status === "manual" || mg.status === "retrying"
            ? "attention"
            : "muted";
    const mgLabel =
      mg.status === "auto_merged"
        ? "Автомердж ✓"
        : mg.status === "merged"
          ? "Мердж ✓"
          : mg.status === "paused"
            ? "Мердж ⏸"
            : mg.status === "retrying"
              ? "Автомердж ⏳"
              : mg.status === "manual"
                ? "Ручной мердж"
                : mg.status === "blocked"
                  ? "Мердж ✗"
                  : mg.status === "none"
                    ? "Мердж —"
                    : "Ждёт мерджа";

    const pmExp = Number(pm.expected || 0);
    const pmPass = Number(pm.passed || 0);
    const pmState =
      pm.status === "passed"
        ? "done"
        : pm.status === "failed"
          ? "problem"
          : pm.status === "partial" || pm.status === "pending" || pm.status === "deferred"
            ? "attention"
            : "muted";
    const pmLabel =
      pm.status === "passed"
        ? `Прод ✓ ${pmExp ? `${pmPass}/${pmExp}` : ""}`.trim()
        : pm.status === "failed"
          ? "Прод ✗"
          : pm.status === "deferred"
            ? "Прод ⏳"
            : pm.status === "partial"
              ? `Прод ✓ ${pmPass}/${pmExp}`
              : pm.status === "pending"
                ? `Прод ⏳ 0/${pmExp}`
                : "Прод —";

    const notes = [];
    if (sv.summary) {
      notes.push(h("div", { class: "delivery-note" }, `Стенд: ${sv.summary}`));
    }
    if (mg.reason && mg.status !== "merged" && mg.status !== "auto_merged") {
      notes.push(h("div", { class: "delivery-note" }, `Гейт мерджа: ${mg.reason}`));
    }
    const winMap = new Map();
    for (const c of Array.isArray(pm.checks) ? pm.checks : []) {
      winMap.set(Number(c.window_min || 0), c);
    }
    const windows = Array.isArray(pm.windows) && pm.windows.length ? pm.windows : [...winMap.keys()];
    if (pm.status !== "none" && windows.length) {
      const winParts = windows.map((w) => {
        const c = winMap.get(Number(w));
        if (!c) return `+${w}м ⏳`;
        const mark = c.deferred ? "⏳" : c.ok ? "✓" : "✗";
        return `+${w}м ${mark}${c.summary ? ` (${c.summary})` : ""}`;
      });
      notes.push(h("div", { class: "delivery-note" }, `Прод: ${winParts.join(" · ")}`));
    }
    const uiHasStep = ui.status && ui.status !== "none";
    const uiState =
      ui.status === "passed"
        ? "done"
        : ui.status === "failed"
          ? "problem"
          : ui.status === "deferred" || ui.status === "auth_expired" || ui.status === "pending"
            ? "attention"
            : "muted";
    const uiLabel =
      ui.status === "passed"
        ? "UI ✓"
        : ui.status === "failed"
          ? "UI ✗"
          : ui.status === "auth_expired"
            ? "UI 🔑"
            : ui.status === "deferred" || ui.status === "pending"
              ? "UI ⏳"
              : "UI —";

    async function openUiArtifact(url) {
      try {
        const headers = {};
        const t = token();
        if (t) headers.Authorization = "Bearer " + t;
        const resp = await fetch(url, { credentials: "same-origin", headers });
        if (!resp.ok) {
          throw new Error(`HTTP ${resp.status}`);
        }
        const blob = await resp.blob();
        const blobUrl = URL.createObjectURL(blob);
        window.open(blobUrl, "_blank", "noopener,noreferrer");
        setTimeout(() => URL.revokeObjectURL(blobUrl), 60000);
      } catch (err) {
        if (typeof setStatus === "function") {
          setStatus(`Не удалось открыть скриншот: ${err.message || err}`, true);
        }
      }
    }

    if (uiHasStep && (ui.summary || (Array.isArray(ui.screenshots) && ui.screenshots.length))) {
      const uiPhase = ui.phase === "staging" ? "стенд" : ui.phase === "prod" ? "прод" : "";
      const shots = Array.isArray(ui.screenshots) ? ui.screenshots : [];
      notes.push(
        h(
          "div",
          { class: ui.status === "failed" ? "delivery-note delivery-note-problem" : "delivery-note" },
          `UI${uiPhase ? ` (${uiPhase})` : ""}: ${ui.summary || ui.status}`,
          ...(shots.length && runId
            ? [
                " · ",
                ...shots.map((shot, idx) => {
                  const artUrl = `/api/v1/runs/${encodeURIComponent(runId)}/ui-artifacts/${encodeURIComponent(shot)}`;
                  return h(
                    "span",
                    {},
                    idx > 0 ? ", " : "",
                    h(
                      "a",
                      {
                        href: artUrl,
                        target: "_blank",
                        rel: "noopener noreferrer",
                        onClick: (ev) => {
                          ev.preventDefault();
                          openUiArtifact(artUrl);
                        },
                      },
                      `📷 ${shot}`
                    )
                  );
                }),
              ]
            : [])
        )
      );
    }

    const revUrls = ds.revert_pr_urls && typeof ds.revert_pr_urls === "object" ? Object.entries(ds.revert_pr_urls) : [];
    if (revUrls.length) {
      notes.push(
        h(
          "div",
          { class: "delivery-note delivery-note-problem" },
          "Откат: ",
          ...revUrls.map(([alias, url], idx) =>
            h(
              "span",
              {},
              idx > 0 ? ", " : "",
              h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, `${alias} revert PR`)
            )
          )
        )
      );
    }

    const stripChildren = [
      h("span", { class: stepClass(svState), title: sv.summary || "" }, svLabel),
      h("span", { class: "delivery-arrow" }, "→"),
      h("span", { class: stepClass(prState) }, prLabel),
      h("span", { class: "delivery-arrow" }, "→"),
      h("span", { class: stepClass(mgState), title: mg.reason || "" }, mgLabel),
      h("span", { class: "delivery-arrow" }, "→"),
      h("span", { class: stepClass(pmState) }, pmLabel),
    ];
    if (uiHasStep) {
      stripChildren.push(h("span", { class: "delivery-arrow" }, "→"));
      stripChildren.push(h("span", { class: stepClass(uiState), title: ui.summary || "" }, uiLabel));
    }

    return h(
      "div",
      { class: "delivery-box" },
      h("div", { class: "delivery-strip" }, ...stripChildren),
      ...notes
    );
  }

  function formatPreviewWithReason(task, rawPreview) {
    const reason = String(task?.status_reason || "").trim();
    const body = String(rawPreview || "").trim();
    if (!reason) return body;
    if (!body || body === "В работе") return reason;
    const normReason = reason.toLowerCase();
    const normBody = body.toLowerCase();
    if (normBody.startsWith(normReason) || normBody.includes(normReason)) return body;
    return `${reason} · ${body}`;
  }

  function renderTaskList() {
    const pane = $("taskListPane");
    pane.innerHTML = "";
    if (!state.tasks.length) {
      pane.append(h("div", { class: "empty-state" }, "Нет задач по выбранным фильтрам"));
      return;
    }
    for (const task of state.tasks) {
      const isSelected =
        state.selectedTask &&
        state.selectedTask.project_id === task.project_id &&
        state.selectedTask.task_key === task.task_key;
      const eff = task.effective_status || task.status;
      const isHeld = Boolean(task.held) || eff === "held";
      const prCount = task.pr_urls ? Object.keys(task.pr_urls).length : 0;
      const showCost = Number(task.attempts_count || 0) > 0 || Number(task.total_cost_usd || 0) > 0;
      const attemptsStr =
        task.attempts_count > 1
          ? `v${task.task_version} · ×${task.attempts_count}`
          : task.attempts_count > 0
            ? `v${task.task_version}`
            : "ожидает";
      const boardSrc = formatBoardLabel(task);
      const boardNote = task.board_status
        ? boardSrc
          ? `${boardSrc}: ${task.board_status}`
          : `доска: ${task.board_status}`
        : boardSrc;
      const curLabel = STATUS_LABELS[task.simple_status || ""] || STATUS_LABELS[eff] || eff;
      const lastLabel = task.last_run_status ? (STATUS_LABELS[task.last_run_status] || task.last_run_status) : "";
      const lastNote =
        lastLabel && lastLabel !== curLabel
          ? `посл.: ${lastLabel}`
          : "";
      const meta = [task.project_id, attemptsStr, boardNote, lastNote, formatRelTime(task.updated_at)]
        .filter(Boolean)
        .join(" · ");
      const wtBadge = workTypeBadge(task);
      const qPos = task.queue_position;
      const qPrio = Number(task.queue_priority || 0);
      const prioArrow = qPrio > 0 ? "▲" : qPrio < 0 ? "▼" : "";
      const qPosLabel = qPos !== null && qPos !== undefined ? `#${qPos}${prioArrow}` : "";
      const qPosTip =
        qPos !== null && qPos !== undefined
          ? `Позиция в очереди: #${qPos}${qPrio ? ` (приоритет ${qPrio > 0 ? "+" : ""}${qPrio})` : ""}`
          : "";
      const isDeferred = task.simple_status === "deferred" || eff === "deferred";
      const canQueueCtrl = task.status_group === "queued" || isHeld || isDeferred;
      const blockedHint =
        eff === "blocked" && Array.isArray(task.blocked_by) && task.blocked_by.length
          ? `Ждёт ${task.blocked_by[0].label || task.blocked_by[0].blocker_key}`
          : "";
      const rawPreview = task.pending_approval
        ? `${task.pending_approval.human_summary || ""}`
        : isHeld && task.hold_reason
          ? `Не брать: ${task.hold_reason}`
          : blockedHint
            ? `${blockedHint}${task.human_summary ? ` · ${stripPrBlock(task.human_summary)}` : ""}`
            : stripPrBlock(task.human_summary || "");
      const preview = formatPreviewWithReason(task, rawPreview);

      const queueBtn = (label, tip, payload, extraClass = "btn-secondary") =>
        h(
          "button",
          {
            type: "button",
            class: `btn-sm ${extraClass}`.trim(),
            title: tip,
            onclick: (ev) => {
              ev.stopPropagation();
              setTaskQueue(task.project_id, task.task_key, payload);
            },
          },
          label
        );

      pane.append(
        h(
          "div",
          {
            role: "button",
            tabindex: "0",
            class:
              "feed-card" +
              (isSelected ? " selected" : "") +
              (task.status_group === "attention" ? " needs-action" : "") +
              (isHeld ? " held-card" : ""),
            onclick: () => openTaskDetail(task.project_id, task.task_key),
          },
          h(
            "div",
            { class: "card-row" },
            h("span", { class: "dot " + (isHeld ? "dot-muted" : groupDotClass(task.status_group)) }),
            qPosLabel
              ? h("span", { class: "pill pill-queue" + (qPrio > 0 ? " pill-attention" : ""), title: qPosTip }, qPosLabel)
              : null,
            task.live_session
              ? h(
                  "span",
                  {
                    class:
                      "pill " +
                      (task.live_session.status === "paused" ? "pill-session-paused" : "pill-session-live"),
                    title: `Сессия исполнителя: ${SESSION_STATUS_LABELS[task.live_session.status] || task.live_session.status}`,
                  },
                  task.live_session.status === "paused" ? "⏸ Пауза" : "● Сессия"
                )
              : null,
            h("span", { class: "card-key" }, task.task_key),
            wtBadge ? h("span", { class: wtBadge.cls }, wtBadge.label) : null,
            h("span", { class: isHeld ? "pill pill-held" : groupPillClass(task.status_group) }, statusBadgeText(task)),
            (() => {
              const db = deliveryBadgeInfo(task);
              return db ? h("span", { class: db.cls, title: db.title }, db.label) : null;
            })(),
            h("span", { class: "card-spacer" }),
            task.messages_count > 0 ? h("span", { class: "pill" }, `💬 ${task.messages_count}`) : null,
            prCount > 0 ? h("span", { class: "pill pill-attention" }, `PR:${prCount}`) : null,
            showCost ? h("span", { class: "card-cost" }, `$${Number(task.total_cost_usd || 0).toFixed(2)}`) : null
          ),
          task.task_title ? h("div", { class: "card-title", title: task.task_title }, task.task_title) : null,
          h("div", { class: "card-meta" }, meta),
          preview && preview !== "В работе" ? h("div", { class: "card-preview" }, preview) : null,
          canQueueCtrl
            ? h(
                "div",
                { class: "queue-actions" },
                ...(isHeld || isDeferred
                  ? [
                      queueBtn(
                        "▶ В очередь",
                        isHeld
                          ? "Снять блокировку и вернуть задачу в очередь исполнения"
                          : "Перенести задачу из отложенных в очередь исполнения",
                        { action: "unhold" },
                        ""
                      ),
                      queueBtn(
                        "✕ Закрыть",
                        "Закрыть задачу в Autofixer и перевести в DONE на доске",
                        { action: "close" },
                        "btn-danger"
                      ),
                    ]
                  : [
                      queueBtn("⤒", "Поднять в начало очереди", { action: "top" }),
                      queueBtn("↑", "Подвинуть на позицию выше в очереди", { action: "up" }),
                      queueBtn("↓", "Опустить на позицию ниже в очереди", { action: "down" }),
                      queueBtn(
                        "✕ Закрыть",
                        "Закрыть задачу в Autofixer и перевести в DONE на доске",
                        { action: "close" },
                        "btn-danger"
                      ),
                    ])
              )
            : null
        )
      );
    }
  }

  function renderTaskDetail() {
    const pane = $("taskDetailPane");
    pane.innerHTML = "";
    if (!state.selectedTask) {
      pane.append(h("div", { class: "empty-state" }, "Выберите задачу в ленте для просмотра деталей, этапов, диалога и diff"));
      return;
    }
    if (!state.taskDetail) {
      pane.append(h("div", { class: "empty-state" }, "Загрузка деталей задачи..."));
      return;
    }

    const det = state.taskDetail;
    const task = det.task;
    const latestRun = det.latest_run;
    const attempts = det.attempts || [];
    const activeRun =
      state.attemptRunDetail && state.attemptRunDetail.run_id === state.selectedAttemptId
        ? state.attemptRunDetail
        : latestRun;
    const activeRunId = activeRun?.run_id || "";
    const events = activeRun?.events || [];
    const ap = det.pending_approval;
    const prEntries = activeRun?.pr_urls ? Object.entries(activeRun.pr_urls).sort() : [];
    const cleanSummary = activeRun?.human_summary
      ? prEntries.length
        ? stripPrBlock(activeRun.human_summary)
        : activeRun.human_summary
      : "";

    const trName = trackerLabel(task.tracker_type);
    const boardBadge = formatBoardLabel(task);
    const ticketLink = task.ticket_url
      ? h(
          "a",
          { href: task.ticket_url, target: "_blank", rel: "noopener noreferrer", class: "pill pill-attention" },
          `${trName || "Тикет"} ↗`
        )
      : null;

    const isHeld = Boolean(task.held) || (task.effective_status || task.status) === "held";
    const isDeferred = task.simple_status === "deferred" || (task.effective_status || task.status) === "deferred";
    const blockers = Array.isArray(task.blocked_by) ? task.blocked_by : [];
    const canUnblock =
      task.status_group === "problem" ||
      (task.effective_status || task.status) === "blocked" ||
      Boolean(det.quarantined) ||
      blockers.length > 0;
    const qPos = task.queue_position;
    const qPrio = Number(task.queue_priority || 0);
    const liveSess = det.live_session || task.live_session || null;
    const canPauseSess = Boolean(
      liveSess &&
        liveSess.interactive_supported &&
        (liveSess.status === "running" || liveSess.status === "chatting")
    );

    pane.append(
      h(
        "div",
        { class: "detail-topbar" },
        h(
          "button",
          {
            type: "button",
            class: "btn-sm btn-secondary",
            onclick: handleMobileBack,
          },
          "← К задачам"
        ),
        h("span", { class: "card-spacer" }),
        liveSess
          ? h(
              "button",
              {
                type: "button",
                class: "btn-sm " + (liveSess.status === "paused" ? "btn-warn" : "btn-session-live"),
                title: "Открыть живую сессию исполнителя задачи",
                onclick: () =>
                  openLiveSessionModal(liveSess.run_id, task.project_id, task.task_key, task.task_title || ""),
              },
              liveSess.status === "paused" ? "⏸ Сессия" : "● Сессия"
            )
          : null,
        canPauseSess
          ? h(
              "button",
              {
                type: "button",
                class: "btn-sm btn-danger",
                title: "Остановить текущий ход без завершения сессии, чтобы пообщаться с исполнителем",
                onclick: () => pauseLiveSessionAction(liveSess.run_id),
              },
              "Пауза"
            )
          : null,
        h(
          "button",
          {
            type: "button",
            class: "btn-sm" + (liveSess ? " btn-secondary" : ""),
            onclick: () => openTaskDialog(task.project_id, task.task_key, task.task_title || ""),
          },
          task.messages_count > 0 ? `Диалог (${task.messages_count})` : "Диалог"
        ),
        h(
          "button",
          {
            type: "button",
            class: "btn-sm btn-secondary",
            onclick: async () => {
              try {
                await api(
                  `/api/v1/tasks/${encodeURIComponent(task.project_id)}/${encodeURIComponent(task.task_key)}/sync`,
                  "POST",
                  {}
                );
                await refreshAll();
              } catch (err) {
                showError(err);
              }
            },
          },
          "Синхр."
        ),
        ticketLink
      ),
      h(
        "div",
        { class: "detail-header" },
        h(
          "div",
          { class: "card-row wrap" },
          h("span", { class: "dot " + (isHeld ? "dot-muted" : groupDotClass(task.status_group)) }),
          qPos !== null && qPos !== undefined
            ? h("span", { class: "pill pill-queue" + (qPrio > 0 ? " pill-attention" : "") }, `#${qPos}`)
            : null,
          h("strong", {}, task.task_key),
          (() => {
            const wt = workTypeBadge(task);
            return wt ? h("span", { class: wt.cls }, wt.label) : null;
          })(),
          h("span", { class: isHeld ? "pill pill-held" : groupPillClass(task.status_group) }, statusBadgeText(task)),
          h("span", { class: "card-spacer" }),
          h("span", { class: "card-cost" }, task.project_id)
        ),
        task.task_title ? h("div", { class: "detail-title" }, task.task_title) : null,
        task.status_reason ? h("div", { class: "status-reason-line" }, `Причина: ${task.status_reason}`) : null,
        renderDeliveryStrip(task.delivery_status, task.latest_run_id),
        blockers.length
          ? h(
              "div",
              { class: "card-meta" },
              `Ждёт блокер: ${blockers.map((b) => `${b.label || b.blocker_key}${b.reason ? ` (${b.reason})` : ""}`).join(", ")}`
            )
          : null,
        h(
          "div",
          { class: "detail-meta-grid" },
          h("span", {}, `Доска: ${[boardBadge, task.board_status].filter(Boolean).join(": ") || "-"}`),
          h("span", {}, `Посл. попытка: ${STATUS_LABELS[task.last_run_status] || task.last_run_status || "-"}`),
          h("span", {}, `Попыток: ${task.attempts_count}`),
          h("span", {}, `Всего: $${Number(task.total_cost_usd || 0).toFixed(3)} (${formatTokens(task.total_tokens)} tok)`),
          Number(task.total_duration_seconds || 0) > 0
            ? h("span", {}, `Время: ${formatDuration(task.total_duration_seconds)}`)
            : null,
          activeRun?.branch ? h("span", {}, `Ветка: ${activeRun.branch}`) : null
        ),
        canUnblock
          ? h(
              "div",
              { class: "card-row wrap" },
              h(
                "button",
                {
                  type: "button",
                  class: "btn-sm",
                  title: "Снять карантин/блокеры и вернуть задачу в очередь (TO DO)",
                  onclick: async () => {
                    try {
                      await api(
                        `/api/v1/tasks/${encodeURIComponent(task.project_id)}/${encodeURIComponent(task.task_key)}/unblock`,
                        "POST",
                        {}
                      );
                      await refreshAll();
                    } catch (err) {
                      showError(err);
                    }
                  },
                },
                "Разблокировать → TO DO"
              )
            )
          : null
      )
    );

    if (task.status_group !== "done") {
      const qSummary = isHeld
        ? `Исключена из автозапуска${task.hold_reason ? ` (${task.hold_reason})` : ""}`
        : isDeferred
          ? `Отложено${task.status_reason ? ` (${task.status_reason})` : ""}`
          : qPos !== null && qPos !== undefined
            ? `Позиция #${qPos}${qPrio ? ` · приоритет ${qPrio > 0 ? "+" : ""}${qPrio}` : ""}`
            : qPrio
              ? `Приоритет ${qPrio > 0 ? "+" : ""}${qPrio}`
              : "Обычный порядок";
      const detQBtn = (label, tip, payload, extraClass = "btn-secondary") =>
        h(
          "button",
          {
            type: "button",
            class: `btn-sm ${extraClass}`.trim(),
            title: tip,
            onclick: () => setTaskQueue(task.project_id, task.task_key, payload),
          },
          label
        );
      pane.append(
        h(
          "div",
          { class: "action-box" + (isHeld ? " danger" : "") },
          h(
            "div",
            { class: "card-row" },
            h("h3", { style: { margin: 0 } }, "Очередь исполнения"),
            h("span", { class: "card-meta" }, qSummary)
          ),
          h(
            "div",
            { class: "queue-actions" },
            ...(isHeld || isDeferred
              ? [
                  detQBtn(
                    "▶ Вернуть в очередь",
                    isHeld
                      ? "Разрешить Autofixer снова брать эту задачу в работу"
                      : "Перенести задачу из отложенных в очередь исполнения",
                    { action: "unhold" },
                    ""
                  ),
                  detQBtn(
                    "✕ Закрыть",
                    "Закрыть задачу в Autofixer и перевести в DONE на доске",
                    { action: "close" },
                    "btn-danger"
                  ),
                ]
              : [
                  detQBtn("⤒ В начало", "Поставить задачу первой в очереди", { action: "top" }),
                  detQBtn("↑ Выше", "Подвинуть на одну позицию выше в очереди", { action: "up" }),
                  detQBtn("↓ Ниже", "Опустить на одну позицию ниже в очереди", { action: "down" }),
                  detQBtn("⤓ В конец", "Поставить задачу последней в очереди", { action: "bottom" }),
                  qPrio !== 0 ? detQBtn("Сброс", "Сбросить ручной приоритет к обычному порядку", { action: "reset" }) : null,
                  detQBtn(
                    "✕ Закрыть",
                    "Закрыть задачу в Autofixer и перевести в DONE на доске",
                    { action: "close" },
                    "btn-danger"
                  ),
                ])
          )
        )
      );
    }

    if (det.quarantined) {
      pane.append(
        h(
          "div",
          { class: "action-box danger" },
          h(
            "div",
            { class: "card-row" },
            h("strong", { style: { color: "#f87171" } }, "Задача находится в карантине"),
            h("span", { class: "card-spacer" }),
            h(
              "button",
              {
                type: "button",
                class: "btn-sm",
                onclick: async () => {
                  try {
                    await api(
                      `/api/v1/quarantine/${encodeURIComponent(task.project_id)}/${encodeURIComponent(task.task_key)}/release`,
                      "POST",
                      {}
                    );
                    await refreshAll();
                  } catch (err) {
                    showError(err);
                  }
                },
              },
              "Снять карантин"
            )
          )
        )
      );
    }

    if (ap) {
      pane.append(
        h(
          "div",
          { class: "action-box attention" },
          h("strong", { style: { color: "#60a5fa" } }, `Требуется одобрение: ${ap.kind}`),
          ap.human_summary ? h("div", { style: { whiteSpace: "pre-wrap" } }, ap.human_summary) : null,
          h(
            "div",
            { class: "card-row" },
            h(
              "button",
              {
                type: "button",
                class: "btn-sm",
                onclick: async () => {
                  try {
                    await api(`/api/v1/approvals/${encodeURIComponent(ap.approval_id)}/approve`, "POST", {});
                    await refreshAll();
                  } catch (err) {
                    showError(err);
                  }
                },
              },
              "Approve"
            ),
            h(
              "button",
              {
                type: "button",
                class: "btn-sm btn-danger",
                onclick: async () => {
                  try {
                    await api(`/api/v1/approvals/${encodeURIComponent(ap.approval_id)}/reject`, "POST", {});
                    await refreshAll();
                  } catch (err) {
                    showError(err);
                  }
                },
              },
              "Reject"
            )
          )
        )
      );
    }

    if (prEntries.length) {
      const prRow = h("div", { class: "pr-links" });
      for (const [alias, rawUrl] of prEntries) {
        const url = String(rawUrl || "");
        if (!url.startsWith("https://") && !url.startsWith("http://")) continue;
        const cpBtn = h(
          "button",
          {
            type: "button",
            class: "btn-secondary btn-sm",
            onclick: async () => {
              try {
                await navigator.clipboard.writeText(url);
                cpBtn.textContent = "Copied";
                setTimeout(() => { cpBtn.textContent = "Copy"; }, 1400);
              } catch (_) {}
            },
          },
          "Copy"
        );
        prRow.append(
          h("span", { class: "pr-chip" }, h("a", { href: url, target: "_blank", rel: "noopener noreferrer", title: url }, `PR: ${alias} ↗`), cpBtn)
        );
      }

      const prBox = h("div", { class: "action-box" }, h("h3", {}, `Pull Requests (${prEntries.length})`), prRow);

      if (activeRun?.status === "published") {
        const ms = state.mergeState[activeRunId];
        const mergeWrap = h("div", { class: "merge-box" });
        if (!ms) {
          mergeWrap.append(h("button", { type: "button", class: "btn-sm", onclick: () => runMergePreflight(activeRunId) }, "Merge PRs"));
        } else if (ms.loading) {
          mergeWrap.append(h("span", { class: "merge-info" }, "Проверка конфликтов и статуса PR..."));
        } else {
          const pre = ms.preflight;
          const blockers = pre && Array.isArray(pre.blockers) ? pre.blockers : [];
          if (pre && pre.ready) {
            mergeWrap.append(
              h("span", { class: "merge-info" }, `Порядок: ${(pre.order || []).join(" -> ")} (конфликтов нет)`),
              h("button", { type: "button", class: "btn-sm btn-danger", onclick: () => confirmMerge(activeRunId) }, "Confirm Merge")
            );
          } else {
            mergeWrap.append(h("span", { class: "merge-info blocked" }, `Заблокировано: ${ms.error || blockers.join("; ") || "merge blocked"}`));
          }
          mergeWrap.append(
            h(
              "button",
              {
                type: "button",
                class: "btn-sm btn-secondary",
                onclick: () => {
                  delete state.mergeState[activeRunId];
                  renderTaskDetail();
                },
              },
              "Отмена"
            )
          );
        }
        prBox.append(mergeWrap);
      }
      pane.append(prBox);
    }

    pane.append(
      h(
        "div",
        { class: "subtabs" },
        ...[
          { id: "overview", label: "Обзор" },
          { id: "timeline", label: `Таймлайн (${events.length})` },
          { id: "diff", label: "Diff" },
        ].map((st) =>
          h(
            "button",
            {
              type: "button",
              class: "chip" + (state.detailSubTab === st.id ? " active" : ""),
              onclick: () => {
                state.detailSubTab = st.id;
                if (st.id === "diff" && activeRunId) loadDiff(activeRunId);
                renderTaskDetail();
              },
            },
            st.label
          )
        )
      )
    );

    if (state.detailSubTab === "overview") {
      if (cleanSummary) pane.append(h("h3", {}, "Итог прогона"), h("div", { class: "summary-box" }, cleanSummary));
      pane.append(h("h3", {}, `История попыток (${attempts.length})`));
      if (!attempts.length) {
        pane.append(h("div", { class: "empty-state" }, "Попыток ещё не было — задача ожидает в очереди"));
      } else {
        const attWrap = h("div", { class: "attempts-list" });
        for (const att of attempts) {
          attWrap.append(
            h(
              "div",
              { class: "attempt-row" + (att.run_id === activeRunId ? " active" : ""), onclick: () => selectAttempt(att.run_id) },
              h("strong", {}, `v${att.task_version}`),
              h("span", { class: "pill" }, STATUS_LABELS[att.status] || att.status),
              att.branch ? h("span", { class: "card-meta" }, att.branch) : null,
              h("span", { class: "card-spacer" }),
              Number(att.duration_seconds || 0) > 0
                ? h("span", { class: "card-meta" }, formatDuration(att.duration_seconds))
                : null,
              h("span", { class: "card-cost" }, `$${Number(att.cost_usd || 0).toFixed(3)}`),
              h("span", { class: "card-meta" }, formatRelTime(att.updated_at))
            )
          );
        }
        pane.append(attWrap);
      }
    } else if (state.detailSubTab === "timeline") {
      if (!events.length) {
        pane.append(h("div", { class: "empty-state" }, "Событий по этому прогону нет"));
      } else {
        const tl = h("div", { class: "timeline" });
        for (const ev of events.slice().reverse()) {
          const d = ev.details || {};
          const model = d.model ? ` · ${d.model}` : "";
          const note = String(d.summary || d.cause || d.reason || d.error || "").trim();
          tl.append(
            h(
              "div",
              { class: "timeline-item" },
              h("div", { class: "timeline-head" }, h("span", { class: "timeline-time" }, (ev.occurred_at || "").slice(11, 19)), h("strong", {}, `${ev.stage}:${ev.state}`), model ? h("span", { class: "card-meta" }, model) : null),
              note ? h("div", { class: "timeline-note" }, note) : null
            )
          );
        }
        pane.append(tl);
      }
    } else if (state.detailSubTab === "diff") {
      if (!activeRunId) {
        pane.append(h("div", { class: "empty-state" }, "Diff появится после первого прогона задачи"));
        return;
      }
      const ds = state.diffCache[activeRunId];
      const copyBtn = h(
        "button",
        {
          type: "button",
          class: "btn-secondary btn-sm",
          disabled: !ds || !ds.diff,
          onclick: async () => {
            if (!ds?.diff) return;
            try {
              await navigator.clipboard.writeText(ds.diff);
              copyBtn.textContent = "Copied";
              setTimeout(() => { copyBtn.textContent = "Copy Diff"; }, 1400);
            } catch (_) {}
          },
        },
        "Copy Diff"
      );
      pane.append(
        h("div", { class: "card-row", style: { marginBottom: "8px" } }, h("h3", { style: { margin: 0 } }, "Unified Multi-Repo Diff"), h("span", { class: "card-spacer" }), copyBtn),
        h("pre", { class: "diff-pre" }, !ds || ds.loading ? "Загрузка diff..." : ds.error ? `Ошибка: ${ds.error}` : ds.diff || "(diff отсутствует)")
      );
    }
  }

  function formatAutoMergeLabel(mode) {
    if (mode === "safe") return "авто-мердж (safe)";
    if (mode === "all") return "авто-мердж";
    return "";
  }

  function renderModelControls(scopeProjectId) {
    const mdata = state.models;
    const tiers = Array.isArray(mdata?.tiers) ? mdata.tiers : [];
    if (!tiers.length) return null;
    const projModels = scopeProjectId ? (mdata?.projects?.[scopeProjectId] || {}) : null;
    const activeWorker = scopeProjectId
      ? String(projModels?.override?.worker || "")
      : String(mdata?.global_override?.worker || "");
    const effectiveWorker = scopeProjectId
      ? String(projModels?.worker || "")
      : String(mdata?.global_override?.worker || mdata?.defaults?.worker || "");
    const activeReviewer = scopeProjectId
      ? String(projModels?.override?.reviewer || "")
      : String(mdata?.global_override?.reviewer || "");
    const effectiveReviewer = scopeProjectId
      ? String(projModels?.reviewer || "")
      : String(mdata?.global_override?.reviewer || mdata?.defaults?.reviewer || "");

    const makeSelect = (role, activeVal, effVal) => {
      const sel = h("select", {
        class: "btn-sm",
        onchange: async (ev) => {
          const val = String(ev.target.value || "");
          try {
            const url = scopeProjectId
              ? `/api/v1/projects/${encodeURIComponent(scopeProjectId)}/models`
              : "/api/v1/models";
            await api(url, "POST", { [role]: val });
            await refreshAll();
          } catch (err) {
            showError(err);
          }
        },
      });
      sel.append(h("option", { value: "" }, scopeProjectId ? `по умолчанию (${effVal || "-"})` : `из конфига (${effVal || "-"})`));
      for (const tier of tiers) {
        const opt = h("option", { value: tier.name }, `${tier.name} (${tier.model})`);
        if (activeVal === tier.name) opt.selected = true;
        sel.append(opt);
      }
      return sel;
    };

    const hasOverride = Boolean(activeWorker || activeReviewer);
    return h(
      "div",
      { class: "action-box", style: { marginBottom: "8px" } },
      h(
        "div",
        { class: "card-row wrap", style: { gap: "6px" } },
        h("strong", {}, scopeProjectId ? "Модели проекта:" : "Модели (глобально):"),
        h("span", { class: "muted" }, "Worker:"),
        makeSelect("worker", activeWorker, effectiveWorker),
        h("span", { class: "muted" }, "Reviewer:"),
        makeSelect("reviewer", activeReviewer, effectiveReviewer),
        hasOverride
          ? h(
              "button",
              {
                type: "button",
                class: "btn-sm btn-secondary",
                onclick: async () => {
                  try {
                    const url = scopeProjectId
                      ? `/api/v1/projects/${encodeURIComponent(scopeProjectId)}/models`
                      : "/api/v1/models";
                    await api(url, "POST", { reset: true });
                    await refreshAll();
                  } catch (err) {
                    showError(err);
                  }
                },
              },
              "Сбросить"
            )
          : null
      )
    );
  }

  function renderProjectList() {
    const pane = $("projectListPane");
    pane.innerHTML = "";
    const globalModels = renderModelControls("");
    if (globalModels) pane.append(globalModels);
    if (!state.projects.length) {
      pane.append(h("div", { class: "empty-state" }, "Нет настроенных проектов"));
      return;
    }
    for (const p of state.projects) {
      const isSelected = state.selectedProjectId === p.id;
      const usedCost = Number(p.usage?.daily_cost_usd ?? 0);
      const limCost = Number(p.budgets?.daily_cost_usd ?? 0);
      const pct = limCost > 0 ? Math.min(100, (usedCost / limCost) * 100) : 0;
      const reposCount = Object.keys(p.repos || {}).length;
      const poll = p.last_poll;
      const pollTxt = poll ? `Опрос: ${formatRelTime(poll.occurred_at)} · очередь: ${poll.pending}` : "Опроса ещё не было";

      pane.append(
        h(
          "div",
          { class: "feed-card" + (isSelected ? " selected" : "") + (p.paused ? " paused-card" : ""), onclick: () => openProjectDetail(p.id) },
          h(
            "div",
            { class: "card-row" },
            h("span", { class: "dot " + (p.paused ? "dot-danger" : "dot-done") }),
            h("span", { class: "card-key-trunc", title: p.id }, p.id),
            formatAutoMergeLabel(p.auto_merge) ? h("span", { class: "pill pill-done" }, formatAutoMergeLabel(p.auto_merge)) : null,
            p.autonomy?.auto_merge_paused
              ? h("span", { class: "pill pill-problem", title: p.autonomy.auto_merge_pause_reason || "Авто-мердж приостановлен" }, "⏸ авто-мердж")
              : null,
            p.autonomy?.post_merge_stats?.total > 0
              ? h(
                  "span",
                  { class: "pill " + (p.autonomy.post_merge_stats.failed > 0 ? "pill-attention" : "pill-done") },
                  `прод ✓${p.autonomy.post_merge_stats.passed}/✗${p.autonomy.post_merge_stats.failed}`
                )
              : null,
            p.limits_overridden ? h("span", { class: "pill pill-active" }, "custom") : null,
            h(
              "button",
              {
                type: "button",
                class: "btn-sm btn-secondary",
                onclick: (ev) => {
                  ev.stopPropagation();
                  openLimitsModal(p.id);
                },
              },
              "Лимиты"
            ),
            h(
              "button",
              {
                type: "button",
                class: "btn-sm " + (p.paused ? "" : "btn-danger"),
                onclick: async (ev) => {
                  ev.stopPropagation();
                  try {
                    await api(p.paused ? "/api/v1/control/resume" : "/api/v1/control/pause", "POST", { project_id: p.id, reason: "web-ui" });
                    await refreshAll();
                  } catch (err) {
                    showError(err);
                  }
                },
              },
              p.paused ? "Resume" : "Pause"
            )
          ),
          h(
            "div",
            { class: "meter-wrap", style: { margin: "4px 0 2px" } },
            h("div", { class: "meter-label" }, h("span", {}, `Бюджет: $${usedCost.toFixed(2)} / $${limCost.toFixed(0)}`), h("span", {}, `${formatTokens(p.usage?.daily_tokens)} / ${formatTokens(p.budgets?.daily_tokens)} tok`)),
            h("div", { class: "meter-track" }, h("div", { class: "meter-fill" + (pct >= 90 ? " danger" : pct >= 70 ? " warn" : ""), style: { width: `${pct.toFixed(1)}%` } }))
          ),
          h("div", { class: "card-meta" }, `Репо: ${reposCount} · ${pollTxt}${p.usage?.active_runs ? ` · активно: ${p.usage.active_runs}` : ""}${p.sprint_enabled ? " · спринт" : ""}`),
          Array.isArray(p.services) && p.services.length
            ? h(
                "div",
                { class: "svc-badges" },
                ...p.services.map((svc) => {
                  const bad = ["auth_error", "unreachable", "error"].includes(svc.status);
                  return h(
                    "span",
                    { class: "svc-pill" + (bad ? " svc-bad" : ""), title: serviceTooltip(svc) },
                    h("span", { class: "dot " + serviceDotClass(svc.status) }),
                    h("span", {}, svc.name),
                    bad ? h("span", { class: "svc-err-tag" }, serviceStatusLabel(svc.status)) : null
                  );
                })
              )
            : null
        )
      );
    }
  }

  function renderProjectDetail() {
    const pane = $("projectDetailPane");
    pane.innerHTML = "";
    if (!state.selectedProjectId) {
      pane.append(h("div", { class: "empty-state" }, "Выберите проект для управления лимитами, диалога, репозиториев и спринта"));
      return;
    }
    const p = state.projectDetail || state.projects.find((x) => x.id === state.selectedProjectId);
    if (!p) {
      pane.append(h("div", { class: "empty-state" }, "Загрузка проекта..."));
      return;
    }

    const usedCost = Number(p.usage?.daily_cost_usd ?? 0);
    const limCost = Number(p.budgets?.daily_cost_usd ?? 0);
    const costPct = limCost > 0 ? Math.min(100, (usedCost / limCost) * 100) : 0;
    const usedTok = Number(p.usage?.daily_tokens ?? 0);
    const limTok = Number(p.budgets?.daily_tokens ?? 0);
    const tokPct = limTok > 0 ? Math.min(100, (usedTok / limTok) * 100) : 0;
    const repos = Object.entries(p.repos || {}).sort();
    const poll = p.last_poll;
    const sp = state.sprintCache[p.id];
    const spItem = sp?.data?.items?.[0] || null;
    const events = p.recent_events || [];

    pane.append(
      h(
        "div",
        { class: "detail-topbar" },
        h(
          "button",
          {
            type: "button",
            class: "btn-sm btn-secondary",
            onclick: handleMobileBack,
          },
          "← К проектам"
        ),
        h("span", { class: "card-spacer" }),
        h("button", { type: "button", class: "btn-sm btn-secondary", onclick: () => openLimitsModal(p.id) }, "Лимиты"),
        h(
          "button",
          { type: "button", class: "btn-sm", onclick: () => openProjectDialog(p.id) },
          p.messages_count > 0 ? `Диалог (${p.messages_count})` : "Диалог"
        ),
        h(
          "button",
          {
            type: "button",
            class: "btn-sm " + (p.paused ? "" : "btn-danger"),
            onclick: async () => {
              try {
                await api(p.paused ? "/api/v1/control/resume" : "/api/v1/control/pause", "POST", { project_id: p.id, reason: "web-ui" });
                await refreshAll();
              } catch (err) {
                showError(err);
              }
            },
          },
          p.paused ? "Resume" : "Pause"
        )
      ),
      h(
        "div",
        { class: "detail-header" },
        h(
          "div",
          { class: "card-row wrap" },
          h("span", { class: "dot " + (p.paused ? "dot-danger" : "dot-done") }),
          h("h2", {}, p.id),
          h("span", { class: "pill " + (p.paused ? "pill-problem" : "pill-done") }, p.paused ? "paused" : "active"),
          formatAutoMergeLabel(p.auto_merge) ? h("span", { class: "pill pill-done" }, formatAutoMergeLabel(p.auto_merge)) : null,
          p.autonomy?.auto_merge_paused
            ? h("span", { class: "pill pill-problem" }, "⏸ авто-мердж на паузе")
            : null,
          p.autonomy?.post_merge_stats?.total > 0
            ? h(
                "span",
                { class: "pill " + (p.autonomy.post_merge_stats.failed > 0 ? "pill-attention" : "pill-done") },
                `Прод: ✓${p.autonomy.post_merge_stats.passed} / ✗${p.autonomy.post_merge_stats.failed}`
              )
            : null,
          p.limits_overridden ? h("span", { class: "pill pill-active" }, "лимиты изменены") : null
        ),
        p.autonomy?.auto_merge_paused
          ? h(
              "div",
              { class: "card-row wrap", style: { marginTop: "6px" } },
              h(
                "span",
                { class: "status-reason-line" },
                `Пауза авто-мерджа: ${p.autonomy.auto_merge_pause_reason || "сбой пост-проверки прода"}`
              ),
              h(
                "button",
                {
                  type: "button",
                  class: "btn-sm",
                  onclick: async () => {
                    try {
                      await api(`/api/v1/projects/${encodeURIComponent(p.id)}/autonomy/resume-auto-merge`, "POST", {});
                      await refreshAll();
                    } catch (err) {
                      showError(err);
                    }
                  },
                },
                "▶ Возобновить авто-мердж"
              )
            )
          : null,
        h(
          "div",
          { class: "detail-meta-grid" },
          h("span", {}, `Режим: ${p.mode}`),
          h("span", {}, `Трекер: ${p.tracker?.type || "-"} (${p.tracker?.board_id || "-"})`),
          h("span", {}, `Слоты: ${p.usage?.active_runs ?? 0}/${p.max_concurrency ?? 1}`),
          h("span", {}, `На задачу: $${Number(p.budgets?.max_cost_usd_per_task ?? 0).toFixed(2)} / ${formatTokens(p.budgets?.max_tokens_per_task)} tok`)
        )
      )
    );

    const projModelBox = renderModelControls(p.id);
    if (projModelBox) pane.append(projModelBox);

    pane.append(
      h("h3", {}, "Дневной бюджет"),
      h(
        "div",
        { class: "meter-wrap" },
        h("div", { class: "meter-label" }, h("span", {}, "Стоимость (USD)"), h("span", {}, `$${usedCost.toFixed(3)} / $${limCost.toFixed(2)}`)),
        h("div", { class: "meter-track" }, h("div", { class: "meter-fill" + (costPct >= 90 ? " danger" : costPct >= 70 ? " warn" : ""), style: { width: `${costPct.toFixed(1)}%` } }))
      ),
      h(
        "div",
        { class: "meter-wrap" },
        h("div", { class: "meter-label" }, h("span", {}, "Токены"), h("span", {}, `${formatTokens(usedTok)} / ${formatTokens(limTok)}`)),
        h("div", { class: "meter-track" }, h("div", { class: "meter-fill" + (tokPct >= 90 ? " danger" : tokPct >= 70 ? " warn" : ""), style: { width: `${tokPct.toFixed(1)}%` } }))
      )
    );

    if (Array.isArray(p.services) && p.services.length) {
      const anyBad = p.services.some((s) => ["auth_error", "unreachable", "error"].includes(s.status));
      pane.append(
        h(
          "div",
          { class: "action-box" + (anyBad ? " danger" : "") },
          h(
            "div",
            { class: "card-row" },
            h("h3", { style: { margin: 0 } }, `Связанные сервисы (${p.services.length})`),
            h("span", { class: "card-spacer" }),
            h(
              "button",
              {
                type: "button",
                class: "btn-sm btn-secondary",
                title: "Проверить доступность сервисов этого проекта прямо сейчас",
                onclick: () => recheckServices(p.id),
              },
              "Проверить"
            )
          ),
          h(
            "div",
            { class: "svc-list" },
            ...p.services.map((svc) => {
              const bad = ["auth_error", "unreachable", "error"].includes(svc.status);
              const meta = [svc.kind, svc.detail, svc.latency_ms ? `${svc.latency_ms}ms` : ""].filter(Boolean).join(" · ");
              return h(
                "div",
                { class: "svc-row", title: serviceTooltip(svc) },
                h("span", { class: "dot " + serviceDotClass(svc.status) }),
                h("strong", {}, svc.name),
                h("span", { class: "svc-meta" }, meta),
                h("span", { class: "card-spacer" }),
                h("span", { class: "pill " + (svc.status === "ok" ? "pill-done" : bad ? "pill-problem" : "") }, serviceStatusLabel(svc.status))
              );
            })
          )
        )
      );
    }

    if (p.sprint_config?.use_active_sprint || p.sprint_enabled) {
      pane.append(
        h(
          "div",
          { class: "action-box" },
          h(
            "div",
            { class: "card-row" },
            h("h3", { style: { margin: 0 } }, "Активный спринт"),
            h("span", { class: "card-spacer" }),
            h(
              "button",
              {
                type: "button",
                class: "btn-sm",
                onclick: async () => {
                  try {
                    await api("/api/v1/sprints/refill", "POST", { project_id: p.id });
                    await loadSprint(p.id);
                  } catch (err) {
                    showError(err);
                  }
                },
              },
              "Refill Sprint"
            )
          ),
          h(
            "div",
            { class: "card-meta" },
            sp?.loading
              ? "Загрузка статуса спринта..."
              : sp?.error
                ? `Ошибка: ${sp.error}`
                : spItem
                  ? `${spItem.sprint_name || "Активный спринт"} · задач: ${spItem.active_count ?? spItem.total ?? "-"} · зависших: ${spItem.stalled_count ?? 0}`
                  : `Порог автодобора: ${p.sprint_config?.min_active_tasks ?? "-"}–${p.sprint_config?.max_active_tasks ?? "-"}`
          )
        )
      );
    }

    pane.append(
      h(
        "div",
        { class: "action-box" },
        h("h3", { style: { margin: 0 } }, "Последний опрос доски"),
        h("div", {}, poll ? `${(poll.occurred_at || "").slice(11, 19)} (${formatRelTime(poll.occurred_at)}) · в очереди: ${poll.pending}` : "Событий опроса ещё нет"),
        poll && poll.keys && poll.keys.length ? h("div", { class: "card-meta" }, `Ключи в очереди: ${poll.keys.join(", ")}`) : null
      )
    );

    const repoList = h("div", { class: "repo-list" });
    for (const [alias, r] of repos) {
      repoList.append(
        h(
          "div",
          { class: "repo-row" },
          h("span", { class: "repo-alias", title: alias }, alias),
          h("span", { class: "repo-base" }, r.base || "-"),
          h("span", { class: "pill" + (r.delivery === "draft_pr" ? " pill-attention" : "") }, r.delivery || "-")
        )
      );
    }
    pane.append(h("h3", {}, `Репозитории (${repos.length})`), repoList);

    if (events.length) {
      pane.append(h("h3", {}, `Последние события проекта (${events.length})`));
      const tl = h("div", { class: "timeline" });
      for (const e of events.slice(0, 12)) {
        tl.append(
          h(
            "div",
            { class: "timeline-item" },
            h("div", { class: "timeline-head" }, h("span", { class: "timeline-time" }, (e.occurred_at || "").slice(11, 19)), h("strong", {}, `${e.stage}:${e.state}`), e.task_key ? h("span", { class: "card-meta" }, `[${e.task_key}]`) : null)
          )
        );
      }
      pane.append(tl);
    }
  }

  function renderCostsTab() {
    const pChips = $("costPeriodChips");
    pChips.innerHTML = "";
    for (const pr of COST_PERIODS) {
      pChips.append(
        h(
          "button",
          {
            type: "button",
            class: "chip" + (state.costs.period === pr.id ? " active" : ""),
            onclick: () => {
              state.costs.period = pr.id;
              loadCostsOnly();
            },
          },
          pr.label
        )
      );
    }

    const prjChips = $("costProjectChips");
    prjChips.innerHTML = "";
    prjChips.append(
      h(
        "button",
        {
          type: "button",
          class: "chip" + (!state.costs.projectId ? " active" : ""),
          onclick: () => {
            state.costs.projectId = "";
            loadCostsOnly();
          },
        },
        "Все проекты"
      )
    );
    for (const p of state.projects) {
      prjChips.append(
        h(
          "button",
          {
            type: "button",
            class: "chip" + (state.costs.projectId === p.id ? " active" : ""),
            onclick: () => {
              state.costs.projectId = state.costs.projectId === p.id ? "" : p.id;
              loadCostsOnly();
            },
          },
          p.id
        )
      );
    }

    const dimWrap = $("costDimChips");
    if (dimWrap) {
      dimWrap.innerHTML = "";
      for (const d of COST_DIMS) {
        dimWrap.append(
          h(
            "button",
            {
              type: "button",
              class: "chip" + (state.costs.dim === d.id ? " active" : ""),
              onclick: () => {
                state.costs.dim = d.id;
                renderCostsTab();
              },
            },
            d.label
          )
        );
      }
    }

    const dim = state.costs.dim || "project";
    const supportsTimeMetric = ["project", "task", "day", "status"].includes(dim);
    const metric = supportsTimeMetric ? (state.costs.metric || "cost") : "cost";
    const metricWrap = $("costMetricChips");
    if (metricWrap) {
      metricWrap.innerHTML = "";
      if (supportsTimeMetric) {
        for (const m of STATS_METRICS) {
          metricWrap.append(
            h(
              "button",
              {
                type: "button",
                class: "chip" + (metric === m.id ? " active" : ""),
                onclick: () => {
                  state.costs.metric = m.id;
                  renderCostsTab();
                },
              },
              m.label
            )
          );
        }
      }
    }

    const kpi = $("costKpiBar");
    const content = $("costContent");
    kpi.innerHTML = "";
    content.innerHTML = "";
    const data = state.costs.data;
    if (!data) {
      content.append(h("div", { class: "empty-state" }, "Загрузка статистики..."));
      return;
    }

    const t = data.totals || {};
    const avgCostTask = t.tasks_count > 0 ? `$${Number(t.avg_cost_per_task_usd || 0).toFixed(2)}/зад.` : "—";
    const dlgSub = Number(t.dialog_cost_usd || 0) > 0 ? ` · диалоги $${Number(t.dialog_cost_usd).toFixed(2)}` : "";
    const durPrefix = Number(t.duration_estimated_runs || 0) > 0 && Number(t.duration_seconds || 0) > 0 ? "~" : "";
    const totalDurStr = Number(t.duration_seconds || 0) > 0 ? `${durPrefix}${formatDuration(t.duration_seconds)}` : "—";
    const avgDurTask = Number(t.avg_duration_per_task_seconds || 0) > 0 ? `${formatDuration(t.avg_duration_per_task_seconds)}/зад.` : "—";
    const avgDurRun = Number(t.avg_duration_per_run_seconds || 0) > 0 ? `${formatDuration(t.avg_duration_per_run_seconds)}/прог.` : "—";
    const succStr = Number(t.completed_tasks_count || 0) > 0
      ? `готово ${t.completed_tasks_count} (${Number(t.success_rate_pct || 0).toFixed(0)}%)`
      : `готово ${t.completed_tasks_count || 0}`;

    kpi.append(
      h(
        "div",
        { class: "kpi-card" },
        h("span", { class: "kpi-label" }, "Расход"),
        h("span", { class: "kpi-value" }, `$${Number(t.cost_usd || 0).toFixed(2)}`),
        h("span", { class: "kpi-sub", title: `Ср. на задачу: ${avgCostTask}${dlgSub}` }, `ср. ${avgCostTask}${dlgSub}`)
      ),
      h(
        "div",
        {
          class: "kpi-card",
          title: Number(t.duration_estimated_runs || 0) > 0
            ? `Активное время работы агента (часть исторических прогонов оценена по событиям: ${t.duration_estimated_runs})`
            : "Активное время работы агента без учёта ожидания аппрувов и мерджа PR",
        },
        h("span", { class: "kpi-label" }, "Время работы"),
        h("span", { class: "kpi-value" }, totalDurStr),
        h("span", { class: "kpi-sub" }, `ср. ${avgDurTask} · ${avgDurRun}`)
      ),
      h(
        "div",
        { class: "kpi-card" },
        h("span", { class: "kpi-label" }, "Задачи и прогоны"),
        h("span", { class: "kpi-value" }, `${t.tasks_count || 0} зад. · ${t.runs_count || 0} прог.`),
        h("span", { class: "kpi-sub" }, `${succStr} · ошибок ${t.failed_runs_count || 0}`)
      ),
      h(
        "div",
        { class: "kpi-card" },
        h("span", { class: "kpi-label" }, "Токены и вызовы"),
        h("span", { class: "kpi-value" }, `${formatTokens(t.tokens)} · ${t.calls || 0} выз.`),
        h(
          "span",
          { class: "kpi-sub" },
          `in ${formatTokens(t.input_tokens)} / out ${formatTokens(t.output_tokens)}${Number(t.dialog_duration_seconds || 0) > 0 ? ` · диалоги ${formatDuration(t.dialog_duration_seconds)}` : ""}`
        )
      )
    );

    let items = [];
    let fmt = () => ({ name: "", sub: "", pct: 0, primary: "", secondary: "", onclick: null });
    if (dim === "project") {
      items = [...(data.by_project || [])];
      if (metric === "time") {
        items.sort((a, b) => Number(b.duration_seconds || 0) - Number(a.duration_seconds || 0) || Number(b.cost_usd || 0) - Number(a.cost_usd || 0));
      }
      fmt = (p) => {
        const dur = formatDuration(p.duration_seconds);
        const avgC = p.tasks_count > 0 ? `$${Number(p.avg_cost_per_task_usd || 0).toFixed(2)}` : "—";
        const avgD = Number(p.avg_duration_per_task_seconds || 0) > 0 ? formatDuration(p.avg_duration_per_task_seconds) : "—";
        return {
          name: p.project_id === "__panel__" ? "Панель" : (p.project_id || "-"),
          sub: [
            `${p.tasks_count || 0} зад. (${p.runs_count || 0} прог.)`,
            `ср. ${avgC} / ${avgD}`,
            p.completed_tasks_count > 0 ? `готово ${p.completed_tasks_count} (${Number(p.success_rate_pct || 0).toFixed(0)}%)` : "",
            p.failed_runs_count > 0 ? `ошибок ${p.failed_runs_count}` : "",
            p.daily_limit_usd ? `лим./день $${Number(p.daily_limit_usd).toFixed(0)}` : "",
          ].filter(Boolean).join(" · "),
          pct: metric === "time" ? Number(p.duration_share_pct || 0) : Number(p.share_pct || 0),
          primary: metric === "time" ? dur : `$${Number(p.cost_usd || 0).toFixed(2)}`,
          secondary: metric === "time" ? `$${Number(p.cost_usd || 0).toFixed(2)}` : dur,
          onclick: null,
        };
      };
    } else if (dim === "task") {
      items = [...(data.by_task || [])];
      if (metric === "time") {
        items.sort((a, b) => Number(b.duration_seconds || 0) - Number(a.duration_seconds || 0) || Number(b.cost_usd || 0) - Number(a.cost_usd || 0));
      }
      items = items.slice(0, 35);
      fmt = (tk) => {
        const pLabel = tk.project_id === "__panel__" ? "Панель" : tk.project_id;
        const isSynthetic = ["(system/other)", "(project dialog)", "(panel dialog)"].includes(tk.task_key);
        const dur = formatDuration(tk.duration_seconds);
        const stLbl = tk.status ? (STATUS_LABELS[tk.status] || tk.status) : "";
        return {
          name: tk.task_title ? `${tk.task_key} — ${tk.task_title}` : `${pLabel}/${tk.task_key}`,
          sub: [
            pLabel,
            stLbl,
            tk.attempts_count > 0 ? `${tk.attempts_count} поп.` : "",
            `${formatTokens(tk.tokens)} tok`,
            tk.calls > 0 ? `${tk.calls} выз.` : "",
            Number(tk.dialog_cost_usd || 0) > 0 && !isSynthetic ? `диалог $${Number(tk.dialog_cost_usd).toFixed(2)}` : "",
          ].filter(Boolean).join(" · "),
          pct: metric === "time" ? Number(tk.duration_share_pct || 0) : Number(tk.share_pct || 0),
          primary: metric === "time" ? (tk.duration_estimated && dur !== "—" ? `~${dur}` : dur) : `$${Number(tk.cost_usd || 0).toFixed(2)}`,
          secondary: metric === "time" ? `$${Number(tk.cost_usd || 0).toFixed(2)}` : (tk.duration_estimated && dur !== "—" ? `~${dur}` : dur),
          onclick: !isSynthetic && tk.project_id && tk.project_id !== "__panel__"
            ? () => {
                state.activeTab = "tasks";
                renderTabsVisibility();
                openTaskDetail(tk.project_id, tk.task_key);
              }
            : null,
        };
      };
    } else if (dim === "model") {
      items = data.by_model || [];
      fmt = (m) => {
        const avgCallC = m.calls > 0 ? `ср. $${Number(m.avg_cost_per_call_usd || 0).toFixed(3)}` : "";
        const avgCallD = Number(m.avg_call_duration_seconds || 0) > 0 ? formatDuration(m.avg_call_duration_seconds) : "";
        return {
          name: m.legacy ? "(до учёта моделей)" : m.model,
          sub: [
            m.provider,
            m.tier,
            `${formatTokens(m.tokens)} tok`,
            `${m.calls} выз.`,
            avgCallC,
            avgCallD ? `ср. ${avgCallD}/выз.` : "",
          ].filter(Boolean).join(" · "),
          pct: Number(m.share_pct || 0),
          primary: `$${Number(m.cost_usd || 0).toFixed(2)}`,
          secondary: Number(m.duration_seconds || 0) > 0 ? formatDuration(m.duration_seconds) : `${m.share_pct || 0}%`,
          onclick: null,
        };
      };
    } else if (dim === "status") {
      const grouped = new Map();
      for (const s of data.by_status || []) {
        const key = STATUS_LABELS[s.status] || s.status || "-";
        const acc = grouped.get(key) || {
          status: key,
          runs_count: 0,
          tasks_count: 0,
          cost_usd: 0,
          duration_seconds: 0,
          share_pct: 0,
          duration_share_pct: 0,
        };
        acc.runs_count += Number(s.runs_count || 0);
        acc.tasks_count += Number(s.tasks_count || 0);
        acc.cost_usd += Number(s.cost_usd || 0);
        acc.duration_seconds += Number(s.duration_seconds || 0);
        acc.share_pct += Number(s.share_pct || 0);
        acc.duration_share_pct += Number(s.duration_share_pct || 0);
        grouped.set(key, acc);
      }
      items = [...grouped.values()];
      if (metric === "time") {
        items.sort((a, b) => Number(b.duration_seconds || 0) - Number(a.duration_seconds || 0) || Number(b.runs_count || 0) - Number(a.runs_count || 0));
      } else {
        items.sort((a, b) => Number(b.cost_usd || 0) - Number(a.cost_usd || 0) || Number(b.runs_count || 0) - Number(a.runs_count || 0));
      }
      fmt = (s) => {
        const dur = formatDuration(s.duration_seconds);
        return {
          name: STATUS_LABELS[s.status] || s.status,
          sub: [
            `${s.runs_count || 0} прог.`,
            `${s.tasks_count || 0} зад.`,
            `доля расхода ${Number(s.share_pct || 0).toFixed(1)}%`,
            Number(s.duration_share_pct || 0) > 0 ? `времени ${Number(s.duration_share_pct).toFixed(1)}%` : "",
          ].filter(Boolean).join(" · "),
          pct: metric === "time" ? Number(s.duration_share_pct || 0) : Number(s.share_pct || 0),
          primary: metric === "time" ? dur : `$${Number(s.cost_usd || 0).toFixed(2)}`,
          secondary: metric === "time" ? `$${Number(s.cost_usd || 0).toFixed(2)}` : dur,
          onclick: null,
        };
      };
    } else {
      items = (data.by_day || []).slice(0, 14);
      const maxVal = Math.max(
        0.0001,
        ...items.map((x) => Number(metric === "time" ? (x.duration_seconds || 0) : (x.cost_usd || 0)))
      );
      fmt = (d) => {
        const dur = formatDuration(d.duration_seconds);
        const val = Number(metric === "time" ? (d.duration_seconds || 0) : (d.cost_usd || 0));
        return {
          name: d.day,
          sub: [
            `${d.tasks_count || 0} зад.`,
            `${d.runs_count || 0} прог.`,
            d.completed_tasks_count > 0 ? `готово ${d.completed_tasks_count}` : "",
            `${formatTokens(d.tokens)} tok`,
            `${d.calls || 0} выз.`,
          ].filter(Boolean).join(" · "),
          pct: Math.round((val / maxVal) * 100),
          primary: metric === "time" ? dur : `$${Number(d.cost_usd || 0).toFixed(2)}`,
          secondary: metric === "time" ? `$${Number(d.cost_usd || 0).toFixed(2)}` : dur,
          onclick: null,
        };
      };
    }

    if (!items.length) {
      content.append(h("div", { class: "empty-state" }, "Нет данных за выбранный период"));
      return;
    }
    for (const item of items) {
      const { name, sub, pct, primary, secondary, onclick } = fmt(item);
      content.append(
        h(
          "div",
          { class: "cost-row" + (onclick ? " clickable" : ""), onclick: onclick || undefined },
          h(
            "div",
            { class: "cost-row-head" },
            h("span", { class: "cost-row-name", title: name }, name),
            secondary && secondary !== "—" ? h("span", { class: "cost-row-metric" }, secondary) : null,
            h("strong", {}, primary)
          ),
          h("div", { class: "meter-track" }, h("div", { class: "meter-fill", style: { width: `${Math.min(100, Number(pct || 0)).toFixed(1)}%` } })),
          h("div", { class: "cost-row-sub", title: sub }, sub)
        )
      );
    }
  }

  // --- Modals & Full-Panel Inline Dialogs ---

  function stopSessionPolling() {
    if (sessionPollTimer) {
      clearInterval(sessionPollTimer);
      sessionPollTimer = null;
    }
  }

  function closeModal() {
    stopSessionPolling();
    state.modal = null;
    $("modalBackdrop").classList.add("hidden");
    $("modalBox").innerHTML = "";
    const dlgPane = $("dialogPane");
    if (dlgPane) {
      dlgPane.classList.add("hidden");
      dlgPane.innerHTML = "";
    }
    syncMobileNav();
  }

  function buildPanelAgentContextText(draft = "") {
    const lines = ["Контекст панели Autofixer (общий обзор)"];
    const budgets = state.status?.budgets || {};
    const paused = Boolean(budgets.global_paused);
    const cost = Number(budgets.global_daily_cost_usd ?? 0).toFixed(2);
    const limCost = Number(budgets.global_limits?.daily_cost_usd ?? 0).toFixed(0);
    const slots = Number(budgets.active_global ?? 0);
    const maxSlots = Number(budgets.global_limits?.max_concurrency ?? 0);
    lines.push(`Статус: ${paused ? "PAUSED" : "ACTIVE"} | Слоты: ${slots}/${maxSlots} | Бюджет сегодня: $${cost}/$${limCost}`);

    const svcs = state.status?.services || [];
    if (svcs.length) {
      lines.push("Сервисы:");
      for (const s of svcs) {
        lines.push(`- ${s.name}: ${s.status}${s.detail ? ` (${s.detail})` : ""}`);
      }
    }

    const sc = state.statusCounts || {};
    lines.push(
      `Задачи: всего ${sc.all ?? state.tasks.length} (в работе ${sc.active ?? 0}, очередь ${sc.queued ?? 0}, внимание ${sc.attention ?? 0}, проблемы ${sc.problem ?? 0}, готово ${sc.done ?? 0})`
    );

    if (state.projects.length) {
      lines.push("Проекты:");
      for (const p of state.projects.slice(0, 20)) {
        const u = p.usage || {};
        const b = p.budgets || {};
        lines.push(
          `- ${p.id} (${p.mode}, ${p.paused ? "paused" : "active"}): $${Number(u.daily_cost_usd || 0).toFixed(2)}/$${Number(b.daily_cost_usd || 0).toFixed(0)}, слоты ${u.active_runs ?? 0}/${p.max_concurrency ?? 1}`
        );
      }
    }

    const topTasks = (state.tasks || []).slice(0, 10);
    if (topTasks.length) {
      lines.push("Приоритетные задачи:");
      for (const t of topTasks) {
        lines.push(`- ${t.project_id}/${t.task_key} [${t.effective_status || t.status}]: ${t.task_title || ""}`);
      }
    }

    if (draft && draft.trim()) lines.push("", "Запрос пользователя:", draft.trim());
    return lines.join("\n");
  }

  function renderModal() {
    const m = state.modal;
    const backdrop = $("modalBackdrop");
    const box = $("modalBox");
    const dlgPane = $("dialogPane");
    if (!m) {
      backdrop.classList.add("hidden");
      box.innerHTML = "";
      if (dlgPane) {
        dlgPane.classList.add("hidden");
        dlgPane.innerHTML = "";
      }
      syncMobileNav();
      return;
    }

    if (m.type === "limits") {
      if (dlgPane) {
        dlgPane.classList.add("hidden");
        dlgPane.innerHTML = "";
      }
      backdrop.classList.remove("hidden");
      box.innerHTML = "";
      syncMobileNav();
      const p = m.project || state.projects.find((x) => x.id === m.projectId);
      const defs = p?.default_budgets || {};
      const grid = h("div", { class: "field-grid" });
      for (const f of LIMIT_FIELDS) {
        const inp = h("input", {
          type: "number",
          step: f.step,
          value: m.values[f.key] ?? "",
          oninput: (e) => { m.values[f.key] = e.target.value; },
        });
        grid.append(
          h(
            "div",
            { class: "field-group" },
            h("label", {}, h("span", {}, f.label), defs[f.key] !== undefined ? h("span", { class: "hint" }, `профиль: ${defs[f.key]}`) : null),
            inp
          )
        );
      }
      box.append(
        h("div", { class: "modal-head" }, h("h2", {}, `Лимиты проекта: ${m.projectId}`), h("button", { type: "button", class: "btn-sm btn-secondary", onclick: closeModal }, "✕")),
        m.error ? h("div", { class: "error-banner", style: { margin: 0 } }, m.error) : null,
        m.notice ? h("div", { class: "notice-ok" }, m.notice) : null,
        h("div", { class: "modal-body" }, grid),
        h(
          "div",
          { class: "modal-footer" },
          h("button", { type: "button", class: "btn-secondary btn-sm", disabled: m.busy, onclick: () => saveLimits(true) }, "Сбросить к профилю"),
          h("span", { class: "card-spacer" }),
          h("button", { type: "button", class: "btn-secondary btn-sm", onclick: closeModal }, "Закрыть"),
          h("button", { type: "button", class: "btn-sm", disabled: m.busy, onclick: () => saveLimits(false) }, m.busy ? "Сохранение..." : "Сохранить")
        )
      );
      return;
    }

    if (m.type === "session") {
      backdrop.classList.add("hidden");
      box.innerHTML = "";
      const host = dlgPane || box;
      host.classList.remove("hidden");
      host.innerHTML = "";
      syncMobileNav();

      const sess = m.session || {};
      const st = String(sess.status || "running");
      const stLabel = SESSION_STATUS_LABELS[st] || st;
      const canPause = Boolean(sess.interactive_supported) && (st === "running" || st === "chatting");
      const isPaused = st === "paused";
      const canChat = isPaused && Boolean(sess.interactive_supported);

      const thread = h("div", { class: "dialog-thread", id: "liveSessionThread" });
      renderLiveSessionEventsInto(thread, m.events || [], sess);

      const ta = h("textarea", {
        id: "liveSessionDraft",
        rows: "3",
        disabled: !canChat || m.actionBusy,
        placeholder: canChat
          ? "Напишите исполнителю задачи (Ctrl+Enter — отправить)..."
          : st === "running" || st === "chatting"
            ? "Исполнитель сейчас работает — нажмите «Пауза», чтобы остановить ход и написать ему..."
            : st === "pausing"
              ? "Останавливаем текущий ход исполнителя..."
              : !sess.interactive_supported
                ? "Интерактивная пауза и чат доступны только для провайдера agy."
                : "Сессия недоступна для отправки сообщений.",
        value: m.draft || "",
        oninput: (e) => { m.draft = e.target.value; },
        onkeydown: (e) => {
          if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && canChat && !m.actionBusy) {
            e.preventDefault();
            sendLiveSessionMessageAction();
          }
        },
      });

      const headerActions = [];
      if (canPause) {
        headerActions.push(
          h(
            "button",
            {
              type: "button",
              class: "btn-sm btn-danger",
              disabled: m.actionBusy,
              title: "Остановить текущий ход, не закрывая сессию",
              onclick: () => pauseLiveSessionAction(m.runId),
            },
            "Пауза"
          )
        );
      }
      if (isPaused) {
        headerActions.push(
          h(
            "button",
            {
              type: "button",
              class: "btn-sm",
              disabled: m.actionBusy,
              title: "Вернуть управление агенту, чтобы он продолжил и завершил задачу",
              onclick: () => resumeLiveSessionAction(m.runId, "continue"),
            },
            "Продолжить"
          ),
          h(
            "button",
            {
              type: "button",
              class: "btn-sm btn-secondary",
              disabled: m.actionBusy,
              title: "Пропустить доп. правки и сразу прогнать проверку, ревью и публикацию текущих файлов",
              onclick: () => resumeLiveSessionAction(m.runId, "verify_now"),
            },
            "Проверить и PR"
          ),
          h(
            "button",
            {
              type: "button",
              class: "btn-sm btn-danger",
              disabled: m.actionBusy,
              title: "Закрыть сессию и очистить временные файлы",
              onclick: () => closeLiveSessionAction(m.runId),
            },
            "Закрыть"
          )
        );
      }

      const subParts = [
        m.title || "",
        sess.model ? `модель: ${sess.model}` : "",
        sess.conversation_id ? `conv: ${String(sess.conversation_id).slice(0, 8)}` : "",
      ].filter(Boolean);

      host.append(
        h(
          "div",
          { class: "dialog-pane-head" },
          h("button", { type: "button", class: "btn-sm btn-secondary", onclick: closeModal }, "← Назад"),
          h(
            "div",
            { class: "dialog-pane-title" },
            h(
              "div",
              { class: "card-row wrap" },
              h("h2", {}, `Сессия: ${m.projectId}/${m.taskKey}`),
              h(
                "span",
                { class: "pill " + (isPaused ? "pill-session-paused" : st === "running" || st === "chatting" ? "pill-session-live" : "") },
                stLabel
              )
            ),
            subParts.length ? h("div", { class: "card-meta" }, subParts.join(" · ")) : null
          )
        ),
        headerActions.length ? h("div", { class: "session-toolbar" }, ...headerActions) : null,
        h(
          "div",
          { class: "dialog-pane-body" },
          m.error ? h("div", { class: "error-banner", style: { margin: 0, display: "block" } }, m.error) : null,
          sess.last_error ? h("div", { class: "error-banner", style: { margin: 0, display: "block" } }, sess.last_error) : null,
          m.notice ? h("div", { class: "notice-ok" }, m.notice) : null,
          thread
        ),
        h(
          "div",
          { class: "dialog-pane-composer" },
          ta,
          h(
            "div",
            { class: "dialog-pane-actions" },
            h(
              "button",
              {
                type: "button",
                class: "btn-sm btn-secondary",
                disabled: m.busy,
                onclick: () => pollLiveSessionEvents(true),
              },
              "↻ Обновить"
            ),
            h("span", { class: "card-spacer" }),
            h(
              "button",
              {
                type: "button",
                class: "btn-sm",
                disabled: !canChat || m.actionBusy,
                onclick: () => sendLiveSessionMessageAction(),
              },
              m.actionBusy ? "Отправка..." : "Отправить исполнителю"
            )
          )
        )
      );
      thread.scrollTop = thread.scrollHeight;
      return;
    }

    // Full-panel inline dialog (panel / task / project)
    backdrop.classList.add("hidden");
    box.innerHTML = "";
    const host = dlgPane || box;
    host.classList.remove("hidden");
    host.innerHTML = "";
    syncMobileNav();

    const isTask = m.type === "task";
    const isPanel = m.type === "panel";
    const thread = h("div", { class: "dialog-thread" });
    if (!m.messages.length) {
      thread.append(
        h(
          "div",
          { class: "empty-state" },
          isTask
            ? "Сообщений пока нет. Добавьте уточнение для агента или задайте вопрос AI по этой задаче."
            : isPanel
              ? "Сообщений пока нет. Задайте вопрос AI по всей панели, оставьте общую заметку или отправьте идею/тикет через анализатор."
              : "Сообщений пока нет. Задайте вопрос AI по проекту, оставьте заметку или отправьте идею."
        )
      );
    } else {
      for (const msg of m.messages) {
        const isAi = msg.role === "assistant";
        thread.append(
          h(
            "div",
            { class: "msg-bubble" + (isAi ? " ai" : "") },
            h(
              "div",
              { class: "msg-meta" },
              h("strong", { style: { color: isAi ? "#60a5fa" : "var(--text)" } }, isAi ? "AI" : "Оператор"),
              h("span", { class: "pill" }, MODE_LABELS[msg.mode] || msg.mode || "note"),
              msg.synced_to_tracker ? h("span", { style: { color: "#4ade80" } }, "✓ в трекере") : null,
              h("span", { class: "card-spacer" }),
              h("span", {}, (msg.created_at || "").slice(11, 19))
            ),
            h("div", { class: "msg-content" }, msg.content || "")
          )
        );
      }
    }

    const ta = h("textarea", {
      rows: "3",
      placeholder: isTask
        ? "Введите доп. информацию, инструкцию или вопрос по задаче (Ctrl+Enter — спросить AI)..."
        : isPanel
          ? "Вопрос по панели Autofixer, общая заметка или новая идея/тикет (Ctrl+Enter — спросить AI)..."
          : "Вопрос по проекту, заметка или новая идея (Ctrl+Enter — спросить AI)...",
      value: m.draft || "",
      oninput: (e) => { m.draft = e.target.value; },
      onkeydown: (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
          e.preventDefault();
          sendModalMessage("chat");
        }
      },
    });

    const copyAgentPromptBtn = h(
      "button",
      {
        type: "button",
        class: "btn-secondary btn-sm",
        onclick: async () => {
          let textOut = "";
          if (isPanel) {
            textOut = buildPanelAgentContextText(m.draft || "");
          } else {
            const lines = [];
            if (isTask && state.taskDetail?.task) {
              const t = state.taskDetail.task;
              lines.push(`Контекст задачи Autofixer: ${t.project_id}/${t.task_key}`);
              if (t.task_title) lines.push(`Название: ${t.task_title}`);
              lines.push(`Статус: ${t.effective_status || t.status} | Доска: ${t.board_status || "-"}`);
              if (t.branch) lines.push(`Ветка: ${t.branch}`);
              if (t.workspace_root) lines.push(`Рабочий каталог: ${t.workspace_root}`);
              for (const [alias, r] of Object.entries(t.project_repos || {}).sort()) {
                lines.push(`- ${alias}: ${r.path || "-"} (base: ${r.base || "-"})`);
              }
            } else if (state.projectDetail?.id) {
              const pr = state.projectDetail;
              lines.push(`Контекст проекта Autofixer: ${pr.id}`);
              if (pr.workspace_root) lines.push(`Рабочий каталог: ${pr.workspace_root}`);
              for (const [alias, r] of Object.entries(pr.repos || {}).sort()) {
                lines.push(`- ${alias}: ${r.path || "-"} (base: ${r.base || "-"})`);
              }
            }
            if (m.draft && m.draft.trim()) lines.push("", "Запрос пользователя:", m.draft.trim());
            textOut = lines.join("\n");
          }
          const copied = await copyTextSafe(textOut);
          if (copied) {
            m.notice = "Контекст для агента скопирован в буфер";
            m.error = "";
          } else {
            m.error = "Не удалось скопировать в буфер обмена";
          }
          renderModal();
        },
      },
      "Копировать для агента"
    );

    const footerBtns = [
      copyAgentPromptBtn,
      h("button", { type: "button", class: "btn-secondary btn-sm", disabled: m.busy, onclick: () => sendModalMessage("chat") }, m.busy ? "..." : "Спросить AI"),
    ];
    if (isTask) {
      footerBtns.push(
        h("button", { type: "button", class: "btn-secondary btn-sm", disabled: m.busy, onclick: () => sendModalMessage("note") }, "Добавить инфо"),
        h("button", { type: "button", class: "btn-sm", disabled: m.busy, onclick: () => sendModalMessage("note_and_requeue") }, "Инфо + в работу")
      );
    } else {
      footerBtns.push(
        h(
          "label",
          { style: { display: "inline-flex", alignItems: "center", gap: "5px", fontSize: "12px", color: "var(--muted)", marginRight: "auto" } },
          h("input", { type: "checkbox", checked: Boolean(m.createTicket), onchange: (e) => { m.createTicket = e.target.checked; } }),
          isPanel ? "Авто-тикет" : "Создать тикет"
        ),
        h("button", { type: "button", class: "btn-secondary btn-sm", disabled: m.busy, onclick: () => sendModalMessage("note") }, "Заметка"),
        h("button", { type: "button", class: "btn-sm", disabled: m.busy, onclick: () => sendModalMessage("intake") }, isPanel ? "В инбокс / тикет" : "Создать идею")
      );
    }

    const heading = isTask
      ? `Диалог: ${m.projectId}/${m.taskKey}`
      : isPanel
        ? "Диалог панели Autofixer"
        : `Диалог проекта: ${m.projectId}`;
    const subtitle = isPanel
      ? "Общий контекст: статус, сервисы, все проекты, очередь и задачи"
      : m.title || "";

    host.append(
      h(
        "div",
        { class: "dialog-pane-head" },
        h("button", { type: "button", class: "btn-sm btn-secondary", onclick: closeModal }, "← Назад"),
        h(
          "div",
          { class: "dialog-pane-title" },
          h("h2", { title: heading }, heading),
          subtitle ? h("div", { class: "card-meta", title: subtitle }, subtitle) : null
        )
      ),
      h(
        "div",
        { class: "dialog-pane-body" },
        m.error ? h("div", { class: "error-banner", style: { margin: 0, display: "block" } }, m.error) : null,
        m.notice ? h("div", { class: "notice-ok" }, m.notice) : null,
        thread
      ),
      h(
        "div",
        { class: "dialog-pane-composer" },
        ta,
        h("div", { class: "dialog-pane-actions" }, ...footerBtns)
      )
    );
    thread.scrollTop = thread.scrollHeight;
  }

  async function openLimitsModal(projectId) {
    state.modal = { type: "limits", projectId, project: null, values: {}, busy: true, error: "", notice: "" };
    renderModal();
    try {
      const p = await api(`/api/v1/projects/${encodeURIComponent(projectId)}`);
      state.modal.project = p;
      state.modal.values = {
        daily_cost_usd: String(p.budgets?.daily_cost_usd ?? ""),
        daily_tokens: String(p.budgets?.daily_tokens ?? ""),
        max_cost_usd_per_task: String(p.budgets?.max_cost_usd_per_task ?? ""),
        max_tokens_per_task: String(p.budgets?.max_tokens_per_task ?? ""),
        max_concurrency: String(p.max_concurrency ?? 1),
      };
    } catch (err) {
      state.modal.error = String(err);
    } finally {
      state.modal.busy = false;
      renderModal();
    }
  }

  async function saveLimits(reset) {
    const m = state.modal;
    if (!m || m.type !== "limits") return;
    m.busy = true;
    m.error = "";
    m.notice = "";
    renderModal();
    try {
      let body;
      if (reset) {
        body = { reset: true };
      } else {
        body = {};
        for (const f of LIMIT_FIELDS) {
          const raw = String(m.values[f.key] ?? "").trim();
          if (!raw) continue;
          const num = Number(raw);
          if (!Number.isFinite(num)) throw new Error(`Некорректное число: ${f.label}`);
          body[f.key] = num;
        }
      }
      const res = await api(`/api/v1/projects/${encodeURIComponent(m.projectId)}/limits`, "POST", body);
      m.project = res.project;
      m.values = {
        daily_cost_usd: String(res.project.budgets?.daily_cost_usd ?? ""),
        daily_tokens: String(res.project.budgets?.daily_tokens ?? ""),
        max_cost_usd_per_task: String(res.project.budgets?.max_cost_usd_per_task ?? ""),
        max_tokens_per_task: String(res.project.budgets?.max_tokens_per_task ?? ""),
        max_concurrency: String(res.project.max_concurrency ?? 1),
      };
      m.notice = reset ? "Лимиты сброшены к профилю" : "Лимиты обновлены";
      await refreshAll();
    } catch (err) {
      m.error = String(err);
    } finally {
      m.busy = false;
      renderModal();
    }
  }

  function renderLiveSessionEventsInto(thread, events, sess) {
    thread.innerHTML = "";
    if (!events.length) {
      thread.append(
        h(
          "div",
          { class: "empty-state" },
          sess?.status === "running"
            ? "Ожидание первых шагов исполнителя..."
            : "Событий сессии пока нет."
        )
      );
      return;
    }
    for (const ev of events) {
      const kind = String(ev.kind || "");
      const ts = String(ev.ts || "").slice(11, 19);
      if (kind === "operator_message") {
        thread.append(
          h(
            "div",
            { class: "msg-bubble" },
            h(
              "div",
              { class: "msg-meta" },
              h("strong", {}, "Оператор"),
              h("span", { class: "pill" }, "в сессию"),
              h("span", { class: "card-spacer" }),
              h("span", {}, ts)
            ),
            h("div", { class: "msg-content" }, ev.text || "")
          )
        );
      } else if (kind === "agent_message" || kind === "agent_progress" || kind === "turn_done") {
        thread.append(
          h(
            "div",
            { class: "msg-bubble ai" },
            h(
              "div",
              { class: "msg-meta" },
              h("strong", { style: { color: "#60a5fa" } }, "Исполнитель"),
              kind === "agent_progress" ? h("span", { class: "pill" }, "пишет…") : null,
              h("span", { class: "card-spacer" }),
              h("span", {}, ts)
            ),
            h("div", { class: "msg-content" }, ev.text || "")
          )
        );
      } else if (kind === "tool_start" || kind === "tool_done") {
        thread.append(
          h(
            "div",
            { class: "session-tool" },
            h("span", { class: "pill" }, kind === "tool_start" ? `▶ ${ev.tool_name || "tool"}` : `✓ ${ev.tool_name || "tool"}`),
            ev.detail ? h("span", { class: "session-tool-detail" }, ev.detail) : null,
            h("span", { class: "card-spacer" }),
            h("span", { class: "dim" }, ts)
          )
        );
      } else if (kind === "paused" || kind === "resumed" || kind === "closed" || kind === "init" || kind === "error") {
        const labelMap = {
          init: `Сессия запущена (${ev.model || ""})`,
          paused: "Выполнение поставлено на паузу — сессия активна, можно писать исполнителю",
          resumed: `Управление возвращено автовыполнению (${ev.mode || "continue"})${ev.text ? `: ${ev.text}` : ""}`,
          closed: "Сессия закрыта оператором",
          error: `Ошибка: ${ev.text || ""}`,
        };
        thread.append(
          h(
            "div",
            { class: "session-event" + (kind === "error" ? " session-event-err" : "") },
            h("span", {}, labelMap[kind] || kind),
            h("span", { class: "card-spacer" }),
            h("span", { class: "dim" }, ts)
          )
        );
      }
    }
  }

  async function openLiveSessionModal(runId, projectId, taskKey, title) {
    stopSessionPolling();
    state.modal = {
      type: "session",
      runId,
      projectId,
      taskKey,
      title,
      session: null,
      events: [],
      lastSeq: 0,
      busy: true,
      actionBusy: false,
      error: "",
      notice: "",
      draft: "",
    };
    renderModal();
    await pollLiveSessionEvents(true);
    sessionPollTimer = setInterval(() => {
      if (!state.modal || state.modal.type !== "session") {
        stopSessionPolling();
        return;
      }
      pollLiveSessionEvents(false);
    }, 1500);
  }

  async function pollLiveSessionEvents(forceFull) {
    const m = state.modal;
    if (!m || m.type !== "session") return;
    try {
      const after = forceFull ? 0 : m.lastSeq || 0;
      const res = await api(
        `/api/v1/runs/${encodeURIComponent(m.runId)}/session/events?after_seq=${after}&limit=250`
      );
      const prevStatus = m.session?.status || "";
      const prevConv = m.session?.conversation_id || "";
      m.session = res.session || m.session;
      const incoming = Array.isArray(res.events) ? res.events : [];
      if (forceFull) {
        m.events = incoming;
      } else if (incoming.length) {
        m.events = m.events.concat(incoming).slice(-400);
      }
      m.lastSeq = Number(res.last_seq ?? m.lastSeq);
      m.busy = false;
      m.error = "";
      const newStatus = m.session?.status || "";
      const newConv = m.session?.conversation_id || "";
      if (forceFull || prevStatus !== newStatus || prevConv !== newConv) {
        renderModal();
      } else if (incoming.length) {
        const thread = $("liveSessionThread");
        if (thread) {
          const atBottom = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 60;
          renderLiveSessionEventsInto(thread, m.events, m.session);
          if (atBottom) thread.scrollTop = thread.scrollHeight;
        }
      }
    } catch (err) {
      m.busy = false;
      m.error = String(err);
      renderModal();
    }
  }

  async function pauseLiveSessionAction(runId) {
    const m = state.modal && state.modal.type === "session" ? state.modal : null;
    if (m) {
      m.actionBusy = true;
      m.error = "";
      m.notice = "Останавливаем текущий ход без закрытия сессии...";
      renderModal();
    }
    try {
      const res = await api(`/api/v1/runs/${encodeURIComponent(runId)}/session/pause`, "POST", {});
      if (m) {
        m.session = res.session || m.session;
        m.notice = "Сигнал паузы отправлен, ждём остановки хода...";
      }
      await refreshAll();
    } catch (err) {
      if (m) m.error = String(err);
      else showError(err);
    } finally {
      if (m) {
        m.actionBusy = false;
        renderModal();
      }
    }
  }

  async function sendLiveSessionMessageAction() {
    const m = state.modal;
    if (!m || m.type !== "session" || m.actionBusy) return;
    const text = String(m.draft || "").trim();
    if (!text) {
      m.error = "Введите сообщение для исполнителя";
      renderModal();
      return;
    }
    m.actionBusy = true;
    m.error = "";
    m.notice = "Отправлено исполнителю...";
    renderModal();
    try {
      const res = await api(`/api/v1/runs/${encodeURIComponent(m.runId)}/session/message`, "POST", { text });
      m.session = res.session || m.session;
      m.draft = "";
      m.notice = "";
      await pollLiveSessionEvents(false);
    } catch (err) {
      m.error = String(err);
      m.notice = "";
    } finally {
      m.actionBusy = false;
      renderModal();
    }
  }

  async function resumeLiveSessionAction(runId, mode) {
    const m = state.modal && state.modal.type === "session" ? state.modal : null;
    const prompt = m ? String(m.draft || "").trim() : "";
    if (m) {
      m.actionBusy = true;
      m.error = "";
      renderModal();
    }
    try {
      const res = await api(`/api/v1/runs/${encodeURIComponent(runId)}/session/resume`, "POST", {
        mode: mode || "continue",
        prompt,
      });
      if (m) {
        m.session = res.session || m.session;
        m.draft = "";
        m.notice =
          mode === "verify_now"
            ? "Поставлено в очередь на проверку, ревью и публикацию"
            : "Поставлено в очередь на продолжение автовыполнения";
      }
      await refreshAll();
    } catch (err) {
      if (m) m.error = String(err);
      else showError(err);
    } finally {
      if (m) {
        m.actionBusy = false;
        renderModal();
      }
    }
  }

  async function closeLiveSessionAction(runId) {
    const m = state.modal && state.modal.type === "session" ? state.modal : null;
    if (m) {
      m.actionBusy = true;
      m.error = "";
      renderModal();
    }
    try {
      const res = await api(`/api/v1/runs/${encodeURIComponent(runId)}/session/close`, "POST", { requeue: false });
      if (m) {
        m.session = res.session || m.session;
        m.notice = "Сессия закрыта";
      }
      await refreshAll();
    } catch (err) {
      if (m) m.error = String(err);
      else showError(err);
    } finally {
      if (m) {
        m.actionBusy = false;
        renderModal();
      }
    }
  }

  async function openTaskDialog(projectId, taskKey, title) {
    state.modal = { type: "task", projectId, taskKey, title, messages: [], busy: true, error: "", notice: "", draft: "" };
    renderModal();
    try {
      const res = await api(`/api/v1/tasks/${encodeURIComponent(projectId)}/${encodeURIComponent(taskKey)}/messages`);
      state.modal.messages = res.messages || [];
    } catch (err) {
      state.modal.error = String(err);
    } finally {
      state.modal.busy = false;
      renderModal();
    }
  }

  async function openProjectDialog(projectId) {
    state.modal = { type: "project", projectId, taskKey: "", title: "", messages: [], busy: true, error: "", notice: "", draft: "", createTicket: false };
    renderModal();
    try {
      const res = await api(`/api/v1/projects/${encodeURIComponent(projectId)}/messages`);
      state.modal.messages = res.messages || [];
    } catch (err) {
      state.modal.error = String(err);
    } finally {
      state.modal.busy = false;
      renderModal();
    }
  }

  async function openPanelDialog() {
    state.modal = { type: "panel", projectId: "__panel__", taskKey: "", title: "", messages: [], busy: true, error: "", notice: "", draft: "", createTicket: true };
    renderModal();
    try {
      const res = await api("/api/v1/panel/messages");
      state.modal.messages = res.messages || [];
    } catch (err) {
      state.modal.error = String(err);
    } finally {
      state.modal.busy = false;
      renderModal();
    }
  }

  async function sendModalMessage(mode) {
    const m = state.modal;
    if (!m || m.busy) return;
    const text = String(m.draft || "").trim();
    if (!text) {
      m.error = "Введите текст сообщения";
      renderModal();
      return;
    }
    m.busy = true;
    m.error = "";
    m.notice = mode === "chat" ? "AI готовит ответ..." : "Отправка...";
    renderModal();
    try {
      const path =
        m.type === "task"
          ? `/api/v1/tasks/${encodeURIComponent(m.projectId)}/${encodeURIComponent(m.taskKey)}/messages`
          : m.type === "panel"
            ? "/api/v1/panel/messages"
            : `/api/v1/projects/${encodeURIComponent(m.projectId)}/messages`;
      const payload =
        m.type === "project" || m.type === "panel"
          ? { mode, text, create_ticket: Boolean(m.createTicket) }
          : { mode, text };
      const res = await api(path, "POST", payload);
      m.messages = res.messages || m.messages;
      m.draft = "";
      m.notice =
        mode === "note_and_requeue"
          ? "Информация добавлена, задача возвращена в очередь"
          : mode === "intake"
            ? res.intake?.ticket_key
              ? `Создан тикет ${res.intake.ticket_key}`
              : res.intake?.action === "needs_clarification"
                ? "Требуется уточнить проект (создан аппрув в задачах)"
                : "Идея записана"
            : mode === "note"
              ? "Сохранено"
              : "";
      await refreshAll();
    } catch (err) {
      m.error = String(err);
      m.notice = "";
    } finally {
      m.busy = false;
      renderModal();
    }
  }

  function renderAll() {
    renderTopBar();
    renderTabsVisibility();
    renderStatusSummary();
    renderProjectFilterChips();
    renderSortChips();
    renderTaskList();
    renderTaskDetail();
    renderProjectList();
    renderProjectDetail();
    if (state.activeTab === "costs") renderCostsTab();
  }

  // --- Data Loading ---

  async function loadTasksOnly() {
    try {
      const data = await api(buildTasksQuery());
      state.tasks = data.tasks || [];
      state.statusCounts = data.status_counts || state.statusCounts;
      state.archivedDoneCount = Number(data.archived_done_count ?? 0);
      showError("");
      renderTopBar();
      renderStatusSummary();
      renderProjectFilterChips();
      renderTaskList();
    } catch (err) {
      showError(err);
    }
  }

  async function loadCostsOnly() {
    try {
      state.costs.data = await api(buildCostsQuery());
      showError("");
      renderCostsTab();
    } catch (err) {
      showError(err);
    }
  }

  async function openTaskDetail(projectId, taskKey) {
    state.selectedTask = { project_id: projectId, task_key: taskKey };
    state.taskDetail = null;
    state.selectedAttemptId = "";
    state.attemptRunDetail = null;
    state.detailSubTab = "overview";
    renderTaskList();
    renderTaskDetail();
    syncMobileNav();
    try {
      state.taskDetail = await api(`/api/v1/tasks/${encodeURIComponent(projectId)}/${encodeURIComponent(taskKey)}`);
      state.selectedAttemptId = state.taskDetail?.latest_run?.run_id || "";
      renderTaskDetail();
    } catch (err) {
      showError(err);
    }
  }

  async function selectAttempt(runId) {
    if (!runId || runId === state.selectedAttemptId) return;
    state.selectedAttemptId = runId;
    if (state.taskDetail?.latest_run?.run_id === runId) {
      state.attemptRunDetail = null;
      renderTaskDetail();
      return;
    }
    try {
      state.attemptRunDetail = await api(`/api/v1/runs/${encodeURIComponent(runId)}`);
      if (state.detailSubTab === "diff") loadDiff(runId);
      renderTaskDetail();
    } catch (err) {
      showError(err);
    }
  }

  async function loadDiff(runId) {
    if (!runId) return;
    state.diffCache[runId] = { loading: true, diff: "", error: null };
    renderTaskDetail();
    try {
      const res = await api(`/api/v1/runs/${encodeURIComponent(runId)}/diff`);
      state.diffCache[runId] = { loading: false, diff: res.diff || "", error: null };
    } catch (err) {
      state.diffCache[runId] = { loading: false, diff: "", error: String(err) };
    }
    renderTaskDetail();
  }

  async function runMergePreflight(runId) {
    state.mergeState[runId] = { loading: true, preflight: null, error: null };
    renderTaskDetail();
    try {
      const pre = await api(`/api/v1/runs/${encodeURIComponent(runId)}/merge`, "POST", { confirm: false });
      state.mergeState[runId] = { loading: false, preflight: pre, error: null };
    } catch (err) {
      state.mergeState[runId] = { loading: false, preflight: null, error: String(err) };
    }
    renderTaskDetail();
  }

  async function confirmMerge(runId) {
    const prev = state.mergeState[runId] || {};
    state.mergeState[runId] = { loading: true, preflight: prev.preflight || null, error: null };
    renderTaskDetail();
    try {
      const res = await api(`/api/v1/runs/${encodeURIComponent(runId)}/merge`, "POST", { confirm: true });
      if (res.merged) {
        delete state.mergeState[runId];
        await refreshAll();
        return;
      }
      state.mergeState[runId] = { loading: false, preflight: res, error: (res.blockers || ["merge failed"]).join("; ") };
    } catch (err) {
      state.mergeState[runId] = { loading: false, preflight: prev.preflight || null, error: String(err) };
    }
    renderTaskDetail();
  }

  async function loadSprint(projectId) {
    state.sprintCache[projectId] = { loading: true, data: null, error: null };
    renderProjectDetail();
    try {
      const sp = await api(`/api/v1/sprints?project_id=${encodeURIComponent(projectId)}`);
      state.sprintCache[projectId] = { loading: false, data: sp, error: null };
    } catch (err) {
      state.sprintCache[projectId] = { loading: false, data: null, error: String(err) };
    }
    renderProjectDetail();
  }

  async function openProjectDetail(projectId) {
    state.selectedProjectId = projectId;
    state.projectDetail = null;
    renderProjectList();
    renderProjectDetail();
    syncMobileNav();
    try {
      state.projectDetail = await api(`/api/v1/projects/${encodeURIComponent(projectId)}`);
      renderProjectDetail();
      if (state.projectDetail?.sprint_config?.use_active_sprint) await loadSprint(projectId);
    } catch (err) {
      showError(err);
    }
  }

  async function refreshAll() {
    try {
      const reqs = [api("/api/v1/status"), api("/api/v1/projects"), api(buildTasksQuery()), api("/api/v1/models").catch(() => null)];
      if (state.activeTab === "costs") reqs.push(api(buildCostsQuery()));
      const [status, projData, tasksData, modelsData, costsData] = await Promise.all(reqs);
      state.status = status;
      state.projects = projData.projects || [];
      state.tasks = tasksData.tasks || [];
      state.statusCounts = tasksData.status_counts || state.statusCounts;
      state.archivedDoneCount = Number(tasksData.archived_done_count ?? 0);
      if (modelsData) state.models = modelsData;
      if (costsData) state.costs.data = costsData;

      if (state.selectedTask) {
        try {
          const { project_id, task_key } = state.selectedTask;
          state.taskDetail = await api(`/api/v1/tasks/${encodeURIComponent(project_id)}/${encodeURIComponent(task_key)}`);
          if (!state.selectedAttemptId) state.selectedAttemptId = state.taskDetail?.latest_run?.run_id || "";
        } catch (_) {}
      }
      if (state.selectedProjectId) {
        try {
          state.projectDetail = await api(`/api/v1/projects/${encodeURIComponent(state.selectedProjectId)}`);
        } catch (_) {}
      }
      showError("");
      renderAll();
    } catch (err) {
      showError(err);
    }
  }

  function startAutoRefresh() {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(() => {
      if (hasAuth()) refreshAll().catch(() => {});
    }, 8000);
  }

  function scheduleSseReconnect() {
    if (sseReconnectTimer) return;
    sseReconnectTimer = setTimeout(() => {
      sseReconnectTimer = null;
      if (!hasAuth()) return;
      refreshAll().catch(() => {});
      startSse();
    }, 3000);
  }

  async function startSse() {
    if (sseReconnectTimer) {
      clearTimeout(sseReconnectTimer);
      sseReconnectTimer = null;
    }
    if (sseAbort) sseAbort.abort();
    const ctrl = new AbortController();
    sseAbort = ctrl;
    try {
      const headers = {};
      const t = token();
      if (t) headers.Authorization = "Bearer " + t;
      const resp = await fetch("/api/v1/events", {
        credentials: "same-origin",
        headers,
        signal: ctrl.signal,
      });
      if (resp.status === 401 && tgWebApp && tgWebApp.initData) {
        sessionToken = "";
        cookieAuthenticated = false;
        try {
          await authenticateTelegram();
          if (!ctrl.signal.aborted) scheduleSseReconnect();
        } catch (_) {}
        return;
      }
      if (!resp.ok || !resp.body) {
        if (!ctrl.signal.aborted) scheduleSseReconnect();
        return;
      }
      const reader = resp.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        if (buf.includes("\n\n")) {
          const parts = buf.split("\n\n");
          buf = parts.pop() || "";
          if (parts.some((chunk) => chunk.includes("data:"))) refreshAll().catch(() => {});
        }
      }
      if (!ctrl.signal.aborted) scheduleSseReconnect();
    } catch (_) {
      if (!ctrl.signal.aborted) scheduleSseReconnect();
    }
  }

  function connect() {
    const manualTok = $("token") ? $("token").value.trim() : "";
    if (manualTok && !sessionToken) localStorage.setItem(STORAGE_KEY, manualTok);
    refreshAll().then(() => {
      applyDeepLink();
      startAutoRefresh();
      startSse();
    });
  }

  let deepLinkApplied = false;
  function applyDeepLink() {
    if (deepLinkApplied) return;
    deepLinkApplied = true;
    const params = new URLSearchParams(window.location.search || "");
    const tab = (params.get("tab") || "").trim().toLowerCase();
    if (["tasks", "projects", "costs", "stats"].includes(tab)) {
      state.activeTab = tab === "stats" ? "costs" : tab;
      renderTabsVisibility();
      if (state.activeTab === "costs") loadCostsOnly();
    }
    const taskRef = (params.get("task") || "").trim();
    if (taskRef && taskRef.includes("/")) {
      const idx = taskRef.indexOf("/");
      const pid = taskRef.slice(0, idx);
      const tk = taskRef.slice(idx + 1);
      if (pid && tk) {
        state.activeTab = "tasks";
        renderTabsVisibility();
        openTaskDetail(pid, tk);
      }
    }
  }

  async function bootApp() {
    const tg = window.Telegram && window.Telegram.WebApp;
    if (tg && tg.initData) {
      tgWebApp = tg;
      document.body.classList.add("tg-webapp");
      try {
        tg.ready();
        tg.expand();
        if (tg.BackButton && typeof tg.BackButton.onClick === "function") {
          tg.BackButton.onClick(handleMobileBack);
        }
      } catch (_) {}
      renderAll();
      try {
        const resumed = await checkExistingSession();
        if (!resumed) {
          await authenticateTelegram();
        }
        connect();
      } catch (err) {
        const msg = formatTelegramAuthError(err);
        showError(msg, { allowTgClose: String(err && err.message || err || "").includes("expired initData auth_date") });
      }
      return;
    }
    loadInitialToken();
    renderAll();
    if (token()) connect();
  }

  // --- Wire UI Events ---
  $("connectBtn").onclick = connect;
  if ($("refreshBtn")) $("refreshBtn").onclick = () => refreshAll();
  $("pollBtn").onclick = () => api("/api/v1/control/poll", "POST", {}).then(refreshAll).catch(showError);
  $("pauseToggleBtn").onclick = () => {
    const paused = Boolean(state.status?.budgets?.global_paused);
    api(paused ? "/api/v1/control/resume" : "/api/v1/control/pause", "POST", { reason: "web-ui" }).then(refreshAll).catch(showError);
  };
  let intakeBusy = false;
  let lastIntakeText = "";

  function setIntakeBusy(busy, label = "") {
    intakeBusy = busy;
    const sendBtn = $("sendIdeaBtn");
    const anaBtn = $("analyzeIntakeBtn");
    const ideaBtn = $("saveIdeaOnlyBtn");
    if (sendBtn) {
      sendBtn.disabled = busy;
      sendBtn.textContent = busy && label === "send" ? "Анализирую..." : "Отправить (авто)";
    }
    if (anaBtn) {
      anaBtn.disabled = busy;
      anaBtn.textContent = busy && label === "analyze" ? "Анализирую..." : "Анализ";
    }
    if (ideaBtn) ideaBtn.disabled = busy;
  }

  function renderIntakeResult(res, mode = "submit") {
    const box = $("intakeResult");
    if (!box) return;
    box.innerHTML = "";
    if (!res) {
      box.classList.add("hidden");
      box.className = "intake-result hidden";
      return;
    }
    const cls = res.classification || {};
    const action = String(res.action || "");
    const rationale = String(cls.rationale || "").trim();
    const conf = typeof cls.confidence === "number" && cls.confidence > 0 ? `${Math.round(cls.confidence * 100)}%` : "";
    const candidates = Array.isArray(res.candidates) ? res.candidates : [];

    let tone = "info";
    let title = "";
    const metaLines = [];
    const actionsRow = h("div", { class: "intake-result-actions" });

    if (mode === "analyze" || res.analyzed) {
      tone = res.ambiguous ? "warn" : "info";
      if (action === "ticket_created") {
        title = `Анализ: тикет → ${res.project_id || "проект"}${conf ? ` (${conf})` : ""}`;
      } else if (action === "saved_idea") {
        title = `Анализ: идея в инбокс${res.project_id ? ` (${res.project_id})` : ""}${conf ? ` (${conf})` : ""}`;
      } else {
        title = `Анализ: нужно уточнить проект или тип${conf ? ` (${conf})` : ""}`;
      }
      if (rationale) metaLines.push(`Обоснование: ${rationale}`);
      if (res.draft && res.draft.title) metaLines.push(`Черновик: ${res.draft.title}`);
      actionsRow.appendChild(
        h("button", { type: "button", class: "btn-sm", onclick: () => runIntakeSubmit({ create_ticket: true, auto_intent: true }) }, "Подтвердить и отправить")
      );
      if (res.project_id) {
        actionsRow.appendChild(
          h("button", { type: "button", class: "btn-sm btn-secondary", onclick: () => { $("ideaProject").value = res.project_id; runIntakeSubmit({ create_ticket: true, auto_intent: false, overrideProject: res.project_id }); } }, `Создать тикет в ${res.project_id}`)
        );
      }
      actionsRow.appendChild(
        h("button", { type: "button", class: "btn-sm btn-secondary", onclick: () => runIntakeSubmit({ create_ticket: false, auto_intent: false }) }, "Сохранить как идею")
      );
    } else if (action === "ticket_created" || res.ticket_key) {
      tone = "ok";
      const tk = res.ticket_key || res.idea?.ticket_key || "";
      const pid = res.project_id || res.idea?.project_id || "";
      title = `Создан тикет ${tk}${pid ? ` в проекте ${pid}` : ""}`;
      if (rationale) metaLines.push(`Анализ: ${rationale}`);
      if (res.ticket_url && /^https?:\/\//.test(String(res.ticket_url))) {
        actionsRow.appendChild(
          h("a", { href: res.ticket_url, target: "_blank", rel: "noopener noreferrer", class: "btn-sm btn-secondary", style: "text-decoration:none" }, `Открыть ${tk} ↗`)
        );
      }
    } else if (action === "needs_clarification") {
      tone = "warn";
      const apId = String(res.pending_approval_id || "");
      title = "Уточни, куда положить запрос";
      if (res.project_id) metaLines.push(`Предположение: ${res.project_id}${conf ? ` (${conf})` : ""}`);
      if (rationale) metaLines.push(`Анализ: ${rationale}`);
      if (apId) {
        for (const c of candidates) {
          const cid = String(c.id || "").trim();
          if (!cid) continue;
          actionsRow.appendChild(
            h("button", {
              type: "button",
              class: "btn-sm",
              onclick: () => resolveIntakeApproval(apId, "approve", cid),
            }, `Тикет: ${cid}`)
          );
        }
        actionsRow.appendChild(
          h("button", {
            type: "button",
            class: "btn-sm btn-secondary",
            onclick: () => resolveIntakeApproval(apId, "reject", ""),
          }, "Оставить как идею")
        );
      }
    } else {
      tone = "info";
      const ideaId = String(res.idea?.idea_id || res.idea_id || "").slice(0, 8);
      const pid = res.project_id || res.idea?.project_id || "";
      title = `Сохранено как идея в инбокс${ideaId ? ` (${ideaId})` : ""}${pid ? ` · ${pid}` : ""}`;
      if (rationale) metaLines.push(`Анализ: ${rationale}`);
      if (lastIntakeText && !res.kept_in_inbox) {
        actionsRow.appendChild(
          h("button", {
            type: "button",
            class: "btn-sm btn-secondary",
            onclick: () => runIntakeSubmit({ create_ticket: true, auto_intent: false, overrideText: lastIntakeText }),
          }, "Всё равно создать тикет")
        );
      }
    }

    box.className = `intake-result ${tone}`;
    box.appendChild(h("div", { class: "intake-result-title" }, title));
    if (metaLines.length) box.appendChild(h("div", { class: "intake-result-meta" }, metaLines.join("\n")));
    if (actionsRow.childNodes.length) box.appendChild(actionsRow);
  }

  async function resolveIntakeApproval(approvalId, decision, projectId) {
    if (intakeBusy) return;
    setIntakeBusy(true, "send");
    try {
      const path = `/api/v1/approvals/${encodeURIComponent(approvalId)}/${decision}`;
      const body = decision === "approve" && projectId ? { project_id: projectId } : {};
      const res = await api(path, "POST", body);
      renderIntakeResult(res, "submit");
      await refreshAll();
    } catch (err) {
      showError(err);
    } finally {
      setIntakeBusy(false);
    }
  }

  async function runIntakeSubmit({ create_ticket = true, auto_intent = true, dry_run = false, overrideProject = null, overrideText = null } = {}) {
    if (intakeBusy) return;
    const text = (overrideText !== null ? overrideText : $("ideaText").value).trim();
    if (!text) return;
    lastIntakeText = text;
    const project_id = overrideProject !== null ? overrideProject : $("ideaProject").value.trim();
    const task_type = $("ideaTaskType") ? $("ideaTaskType").value.trim() : "";
    const source = tgWebApp ? "telegram-mini-app" : "web-ui";
    setIntakeBusy(true, dry_run ? "analyze" : "send");
    try {
      const res = await api("/api/v1/intake", "POST", {
        source,
        text,
        project_id,
        create_ticket: dry_run ? false : create_ticket,
        auto_intent: project_id ? false : auto_intent,
        dry_run,
        task_type,
      });
      renderIntakeResult(res, dry_run ? "analyze" : "submit");
      if (!dry_run) {
        $("ideaText").value = "";
        await refreshAll();
      }
    } catch (err) {
      showError(err);
    } finally {
      setIntakeBusy(false);
    }
  }

  $("intakeToggleBtn").onclick = () => {
    $("intakeDrawer").classList.toggle("hidden");
    syncMobileNav();
  };
  if ($("panelDialogBtn")) {
    $("panelDialogBtn").onclick = () => openPanelDialog();
  }
  $("intakeCloseBtn").onclick = () => {
    $("intakeDrawer").classList.add("hidden");
    syncMobileNav();
  };
  $("sendIdeaBtn").onclick = () => runIntakeSubmit({ create_ticket: true, auto_intent: true, dry_run: false });
  if ($("analyzeIntakeBtn")) {
    $("analyzeIntakeBtn").onclick = () => runIntakeSubmit({ create_ticket: false, auto_intent: true, dry_run: true });
  }
  if ($("saveIdeaOnlyBtn")) {
    $("saveIdeaOnlyBtn").onclick = () => runIntakeSubmit({ create_ticket: false, auto_intent: false, dry_run: false });
  }

  $("tabTasksBtn").onclick = () => {
    state.activeTab = "tasks";
    state.selectedProjectId = null;
    renderTabsVisibility();
  };
  $("tabProjectsBtn").onclick = () => {
    state.activeTab = "projects";
    state.selectedTask = null;
    renderTabsVisibility();
    renderProjectList();
    renderProjectDetail();
  };
  $("tabCostsBtn").onclick = () => {
    state.activeTab = "costs";
    state.selectedTask = null;
    state.selectedProjectId = null;
    renderTabsVisibility();
    loadCostsOnly();
  };

  if ($("workTypeFilter")) {
    $("workTypeFilter").onchange = (e) => {
      state.filters.workType = e.target.value;
      loadTasksOnly();
    };
  }
  if ($("taskSort")) {
    $("taskSort").onchange = (e) => {
      state.filters.sort = e.target.value;
      loadTasksOnly();
    };
  }
  $("taskSearch").oninput = (e) => {
    state.filters.query = e.target.value.trim();
    if ($("taskSearchClear")) $("taskSearchClear").classList.toggle("hidden", !state.filters.query);
    if (searchTimer) clearTimeout(searchTimer);
    searchTimer = setTimeout(() => loadTasksOnly(), 220);
  };
  if ($("taskSearchClear")) {
    $("taskSearchClear").onclick = () => {
      $("taskSearch").value = "";
      state.filters.query = "";
      $("taskSearchClear").classList.add("hidden");
      loadTasksOnly();
    };
  }

  $("modalBackdrop").onclick = (e) => {
    if (e.target === $("modalBackdrop")) closeModal();
  };
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && state.modal) closeModal();
  });

  bootApp();
})();
