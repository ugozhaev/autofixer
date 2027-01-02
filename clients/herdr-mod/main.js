// Native Herdr Desktop (gpui-kit) three-tab panel & modal dialogs consuming Autofixer Control API (/api/v1/*).
import { View, div } from "gpui-kit";
import { h_flex, v_flex, InputState, Input, TextareaState, Textarea } from "gpui-base";
import { agents, checking, closeOverlay, exec, hc, knownAgents, layout, openOverlay, props, run, setShared, shared, spaces, terminals, theme } from "herdr";

const SPIN = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"];

const DEFAULT_URL = "http://127.0.0.1:8420";
const PANEL_SCOPE_ID = "__panel__";
const INLINE_DIALOG_NODE_ID = "af-panel-inline-dialog";
const INLINE_ORIG_SHARED_KEY = "autofixer.inline_panel_orig";
const VIEW_STATE_SHARED_KEY = "autofixer.view_state";
const SHIPPED_LAYOUTS = new Set(["main", "terminals", "win98"]);

const STATUS_BUCKETS = [
  { id: "all", label: "Все" },
  { id: "unlabeled", label: "Не размечено" },
  { id: "deferred", label: "Отложено" },
  { id: "ready", label: "В очереди" },
  { id: "in_progress", label: "В работе" },
  { id: "in_review", label: "На ревью" },
  { id: "fixing", label: "На исправлении" },
  { id: "ready_to_merge", label: "На мердже" },
  { id: "done", label: "Готово" },
  { id: "needs_attention", label: "Требует внимания" },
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
  { id: "cost", label: "Расход ($)" },
  { id: "time", label: "Время" },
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

const LIMIT_FIELDS = [
  { key: "daily_cost_usd", label: "Дневной лимит (USD)", placeholder: "20" },
  { key: "daily_tokens", label: "Дневной лимит токенов", placeholder: "10000000" },
  { key: "max_cost_usd_per_task", label: "Лимит на задачу (USD)", placeholder: "5" },
  { key: "max_tokens_per_task", label: "Лимит токенов на задачу", placeholder: "1500000" },
  { key: "max_concurrency", label: "Макс. параллельных задач", placeholder: "1" },
];

export default class AutofixerPanel extends View {
  constructor() {
    super();
    this.dialogMode = ""; // "" | "limits" | "task" | "project"
    this.activeTab = "tasks"; // "tasks" | "projects" | "costs"
    this.status = null;
    this.projects = [];
    this.tasks = [];
    this.statusCounts = {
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
    };
    this.archivedDoneCount = 0;

    // Task feed filters & sorting
    this.filterStatusGroup = "all";
    this.filterProject = "";
    this.filterQuery = "";
    this.searchInput = null;
    this._searchSeq = 0;
    this.includeArchived = false;
    this.sortBy = "attention";

    // Task detail state
    this.selectedTaskRef = null; // { project_id, task_key }
    this.taskDetail = null;
    this.selectedAttemptId = "";
    this.attemptRunDetail = null;
    this.diffState = null;

    // Project detail state
    this.selectedProjectId = null;
    this.projectDetail = null;
    this.modelsData = null;
    this.sprintState = null;

    // Statistics tab state
    this.costPeriod = "7d";
    this.costProject = "";
    this.costDim = "project"; // "project" | "task" | "model" | "day" | "status"
    this.costMetric = "cost"; // "cost" | "time"
    this.costsData = null;

    // Inline analyzer-first ticket/idea intake view state
    this.intakeOpen = false;
    this.intakeInput = null;
    this.intakeText = "";
    this.intakeProject = "";
    this.intakeTaskType = "";
    this.intakeBusy = false;
    this.intakeResult = null;
    this.intakeLastText = "";

    // Inline live worker session state
    this.liveSessionView = null;
    this.liveSessionInput = null;
    this.liveSessionDraft = "";
    this._liveSessionLoop = null;

    // Modal state (created in init() when dialogMode != "")
    this.handle = null;
    this.limitInputs = {};
    this.limitValues = {};
    this.limitProject = null;
    this.msgInput = null;
    this.msgText = "";
    this.dialogMessages = [];
    this.dialogContext = null;
    this.installedAgents = [];
    this.selectedAgentKey = "";
    this.sessionStats = null;
    this.dialogBusy = false;
    this.dialogNotice = "";

    this.detailLoading = false;
    this.error = null;
    this._bgRefreshFails = 0;
    this._lastRefreshSig = "";
    this._lastNotifyAt = 0;
    this.visibleTasksLimit = 25;
    this.loading = false;
    this._copiedKey = "";
    this._mergeState = {};
    this._loopTask = null;
    this._actionTask = null;
  }

  baseUrl() {
    return (props()?.url || DEFAULT_URL).replace(/\/$/, "");
  }

  init(_p, cx) {
    const p = props() || {};
    this.dialogMode = String(p.dialog || "");

    if (this.dialogMode === "limits") {
      this.handle = cx.focus_handle();
      for (const f of LIMIT_FIELDS) {
        const inp = InputState.new({ value: "", placeholder: f.placeholder });
        inp.on("change", (_ev, c) => {
          this.limitValues[f.key] = inp.value();
          c.notify();
        });
        this.limitInputs[f.key] = inp;
        this.limitValues[f.key] = "";
      }
      if (checking()) return;
      this._actionTask = cx.spawn(async (taskCx) => {
        await this.loadLimitsModal(taskCx, String(p.project_id || ""));
      });
      return;
    }

    if (this.dialogMode === "term-header") {
      this.handle = cx.focus_handle();
      this.selectedAgentKey = String(p.agent_key || "");
      const cached = shared("new-menu.agents")?.[""] || [];
      this.installedAgents = cached.filter((a) => a && a.installed);
      if (checking()) return;
      const sid = String(p.session_id || "");
      this._actionTask = cx.spawn(async (taskCx) => {
        try {
          const allAgents = await knownAgents({});
          this.installedAgents = (allAgents || []).filter((a) => a && a.installed);
          taskCx.notify();
        } catch (_) {}
      });
      if (sid) {
        this._loopTask = cx.spawn(async (taskCx) => {
          while (true) {
            try {
              const res = await this.api(`/api/v1/dialog-sessions/${encodeURIComponent(sid)}/sync`, "POST", {});
              if (res && res.session) {
                this.sessionStats = res.session;
                taskCx.notify();
              }
            } catch (_) {}
            await taskCx.sleep(15000);
          }
        });
      }
      return;
    }

    if (this.dialogMode === "notes" || this.dialogMode === "task" || this.dialogMode === "project" || this.dialogMode === "panel") {
      this.handle = cx.focus_handle();
      const scopeType = String(p.scope_type || (this.dialogMode === "panel" ? "panel" : this.dialogMode === "project" ? "project" : "task"));
      const ph =
        scopeType === "task"
          ? "Уточнение для задачи или вопрос AI (Enter — перенос строки)..."
          : scopeType === "panel"
            ? "Вопрос по всей панели, общая заметка или идея/тикет (Enter — перенос строки)..."
            : "Заметка, идея для проекта или вопрос AI (Enter — перенос строки)...";
      this.msgInput = TextareaState.new({ value: "", placeholder: ph, rows: 3 });
      this.msgInput.set_auto_grow(2, 6);
      this.msgInput.set_soft_wrap(true);
      this.msgInput.on("change", (_ev, c) => {
        this.msgText = this.msgInput.value();
        c.notify();
      });
      this.msgInput.focus();
      if (checking()) return;
      cx.timer.after(180, () => {
        if (this.msgInput) this.msgInput.focus();
      });
      this._actionTask = cx.spawn(async (taskCx) => {
        await this.loadDialogMessages(taskCx);
      });
      return;
    }

    if (!checking()) {
      const savedView = shared(VIEW_STATE_SHARED_KEY);
      if (savedView && typeof savedView === "object") {
        if (savedView.activeTab) this.activeTab = String(savedView.activeTab);
        if (savedView.filterStatusGroup) this.filterStatusGroup = String(savedView.filterStatusGroup);
        if (savedView.filterProject !== undefined) this.filterProject = String(savedView.filterProject || "");
        if (savedView.filterQuery !== undefined) this.filterQuery = String(savedView.filterQuery || "");
        if (savedView.includeArchived !== undefined) this.includeArchived = Boolean(savedView.includeArchived);
        if (savedView.sortBy) this.sortBy = String(savedView.sortBy);
        if (savedView.selectedTaskRef && savedView.selectedTaskRef.project_id && savedView.selectedTaskRef.task_key) {
          this.selectedTaskRef = {
            project_id: String(savedView.selectedTaskRef.project_id),
            task_key: String(savedView.selectedTaskRef.task_key),
          };
          this.detailLoading = true;
        }
        if (savedView.selectedProjectId) {
          this.selectedProjectId = String(savedView.selectedProjectId);
        }
        setShared(VIEW_STATE_SHARED_KEY, null);
      }
    }

    this.searchInput = InputState.new({ value: this.filterQuery || "", placeholder: "Поиск по ключу, названию, итогу..." });
    this.searchInput.on("change", (_ev, c) => {
      this.filterQuery = String(this.searchInput.value() || "");
      const seq = ++this._searchSeq;
      c.notify();
      if (checking()) return;
      c.timer.after(220, () => {
        if (seq === this._searchSeq) this.reloadTasks(c);
      });
    });

    this.intakeInput = TextareaState.new({
      value: "",
      placeholder: "Опишите баг, задачу или идею — анализатор сам определит проект и тип...",
      rows: 3,
    });
    this.intakeInput.set_auto_grow(2, 6);
    this.intakeInput.set_soft_wrap(true);
    this.intakeInput.on("change", (_ev, c) => {
      this.intakeText = String(this.intakeInput.value() || "");
      c.notify();
    });

    this.liveSessionInput = TextareaState.new({
      value: "",
      placeholder: "Напишите исполнителю задачи (когда сессия на паузе)...",
      rows: 2,
    });
    this.liveSessionInput.set_auto_grow(2, 6);
    this.liveSessionInput.set_soft_wrap(true);
    this.liveSessionInput.on("change", (_ev, c) => {
      this.liveSessionDraft = String(this.liveSessionInput.value() || "");
      c.notify();
    });

    if (checking()) return;
    this._loopTask = cx.spawn(async (taskCx) => {
      while (true) {
        await this.refresh(taskCx, { background: true });
        await taskCx.sleep(10000);
      }
    });
  }

  async api(path, method = "GET", body = null, timeoutMs = 12000) {
    const url = `${this.baseUrl()}${path}`;
    const bodyJson = body !== null ? JSON.stringify(body) : "";
    const curlSec = Math.max(8, Math.floor((timeoutMs - 2000) / 1000));
    const script =
      'set -e; ' +
      'if [ -f "$HOME/.config/autofixer/control.env" ]; then . "$HOME/.config/autofixer/control.env"; fi; ' +
      'TOK="${AUTOFIXER_CONTROL_TOKEN:-${AUTOFIXER_READ_TOKEN:-}}"; ' +
      'METHOD="$1"; URL="$2"; BODY="$3"; MAXT="$4"; ' +
      'if [ "$METHOD" = "POST" ]; then ' +
      '  IDEM="herdr-$(date +%s%N)"; ' +
      '  exec curl -fsS --max-time "$MAXT" -X POST -H "Authorization: Bearer $TOK" -H "Content-Type: application/json" -H "Idempotency-Key: $IDEM" --data "$BODY" "$URL"; ' +
      'else ' +
      '  exec curl -fsS --max-time "$MAXT" -H "Authorization: Bearer $TOK" "$URL"; ' +
      'fi';
    const res = await exec("sh", ["-c", script, "autofixer-herdr", method, url, bodyJson, String(curlSec)], {
      timeout: timeoutMs,
    });
    if (res.code !== 0) {
      throw new Error((res.stderr || res.stdout || `exit ${res.code}`).trim().slice(0, 180));
    }
    return JSON.parse(res.stdout);
  }

  buildTasksQuery() {
    const params = [];
    if (this.filterProject) params.push(`project_id=${encodeURIComponent(this.filterProject)}`);
    if (this.filterStatusGroup && this.filterStatusGroup !== "all") {
      params.push(`status_group=${encodeURIComponent(this.filterStatusGroup)}`);
    }
    const q = String(this.filterQuery || "").trim();
    if (q) params.push(`q=${encodeURIComponent(q)}`);
    if (this.includeArchived) params.push("include_archived=true");
    if (this.sortBy) params.push(`sort=${encodeURIComponent(this.sortBy)}`);
    params.push("limit=100");
    return `/api/v1/tasks?${params.join("&")}`;
  }

  trackerLabel(type) {
    const t = String(type || "").toLowerCase();
    if (t === "github") return "GitHub";
    if (t === "vibe") return "Vibe";
    if (t === "forgejo") return "Forgejo";
    if (t === "memory") return "Memory";
    return type ? String(type) : "";
  }

  formatBoardLabel(task) {
    const tr = this.trackerLabel(task?.tracker_type);
    const bid = task?.board_id || "";
    if (tr && bid) return `${tr} (${bid})`;
    return tr || bid || "";
  }

  buildCostsQuery() {
    const params = [`period=${encodeURIComponent(this.costPeriod || "7d")}`];
    if (this.costProject) params.push(`project_id=${encodeURIComponent(this.costProject)}`);
    return `/api/v1/stats?${params.join("&")}`;
  }

  async refresh(cx, { background = false } = {}) {
    if (!background) {
      this.loading = true;
      cx.notify();
    }
    let shouldNotify = !background;
    try {
      const reqs = [
        this.api("/api/v1/status"),
        this.api("/api/v1/projects"),
        this.api(this.buildTasksQuery()),
        this.api("/api/v1/models").catch(() => null),
      ];
      if (this.activeTab === "costs") reqs.push(this.api(this.buildCostsQuery()));
      const [status, projData, tasksData, modelsData, costsData] = await Promise.all(reqs);
      this.status = status;
      this.projects = projData.projects || [];
      this.tasks = tasksData.tasks || [];
      this.statusCounts = tasksData.status_counts || this.statusCounts;
      this.archivedDoneCount = Number(tasksData.archived_done_count ?? 0);
      if (modelsData) this.modelsData = modelsData;
      if (costsData) this.costsData = costsData;

      if (this.activeTab === "tasks" && this.selectedTaskRef) {
        const { project_id, task_key } = this.selectedTaskRef;
        try {
          this.taskDetail = await this.api(
            `/api/v1/tasks/${encodeURIComponent(project_id)}/${encodeURIComponent(task_key)}`
          );
        } catch (_) {}
      } else if (this.activeTab === "projects" && this.selectedProjectId) {
        try {
          this.projectDetail = await this.api(`/api/v1/projects/${encodeURIComponent(this.selectedProjectId)}`);
        } catch (_) {}
      }
      const hadError = Boolean(this.error);
      this._bgRefreshFails = 0;
      this.error = null;
      const sig = JSON.stringify([
        status?.budgets?.global_paused,
        status?.budgets?.active_global,
        status?.budgets?.global_daily_cost_usd,
        status?.panel_messages_count,
        status?.services,
        this.statusCounts,
        this.archivedDoneCount,
        this.tasks.slice(0, this.visibleTasksLimit || 25).map((x) => [
          x.project_id,
          x.task_key,
          x.effective_status,
          x.status,
          x.updated_at,
          x.total_cost_usd,
          x.live_session?.status || "",
          x.queue_position,
          x.held,
        ]),
        this.taskDetail?.latest_run?.updated_at || "",
        this.projectDetail?.project?.paused ?? "",
      ]);
      const now = Date.now();
      if (hadError || sig !== this._lastRefreshSig || now - (this._lastNotifyAt || 0) >= 60000) {
        this._lastRefreshSig = sig;
        this._lastNotifyAt = now;
        shouldNotify = true;
      }
    } catch (err) {
      if (background && this.status !== null) {
        this._bgRefreshFails = (this._bgRefreshFails || 0) + 1;
        if (this._bgRefreshFails >= 2) {
          this.error = String(err);
          shouldNotify = true;
        }
      } else {
        this.error = String(err);
        shouldNotify = true;
      }
    } finally {
      this.loading = false;
      if (shouldNotify) cx.notify();
    }
  }

  reloadTasks(cx) {
    this.visibleTasksLimit = 25;
    this._actionTask = cx.spawn(async (taskCx) => {
      this.loading = true;
      taskCx.notify();
      try {
        const tasksData = await this.api(this.buildTasksQuery());
        this.tasks = tasksData.tasks || [];
        this.statusCounts = tasksData.status_counts || this.statusCounts;
        this.archivedDoneCount = Number(tasksData.archived_done_count ?? 0);
        this.error = null;
      } catch (err) {
        this.error = String(err);
      } finally {
        this.loading = false;
        taskCx.notify();
      }
    });
  }

  reloadCosts(cx) {
    this._actionTask = cx.spawn(async (taskCx) => {
      this.loading = true;
      taskCx.notify();
      try {
        this.costsData = await this.api(this.buildCostsQuery());
        this.error = null;
      } catch (err) {
        this.error = String(err);
      } finally {
        this.loading = false;
        taskCx.notify();
      }
    });
  }

  openTaskDetail(cx, projectId, taskKey) {
    this.selectedTaskRef = { project_id: projectId, task_key: taskKey };
    this.taskDetail = null;
    this.selectedAttemptId = "";
    this.attemptRunDetail = null;
    this.diffState = null;
    this.detailLoading = true;
    cx.notify();
    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        this.taskDetail = await this.api(
          `/api/v1/tasks/${encodeURIComponent(projectId)}/${encodeURIComponent(taskKey)}`
        );
        this.selectedAttemptId = this.taskDetail?.latest_run?.run_id || "";
        this.error = null;
      } catch (err) {
        this.error = String(err);
      } finally {
        this.detailLoading = false;
        taskCx.notify();
      }
    });
  }

  selectAttempt(cx, runId) {
    if (!runId || runId === this.selectedAttemptId) return;
    this.selectedAttemptId = runId;
    this.diffState = null;
    if (this.taskDetail?.latest_run?.run_id === runId) {
      this.attemptRunDetail = null;
      cx.notify();
      return;
    }
    this.attemptRunDetail = null;
    this.detailLoading = true;
    cx.notify();
    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        this.attemptRunDetail = await this.api(`/api/v1/runs/${encodeURIComponent(runId)}`);
      } catch (err) {
        this.error = String(err);
      } finally {
        this.detailLoading = false;
        taskCx.notify();
      }
    });
  }

  toggleDiff(cx, runId) {
    if (!runId) return;
    if (this.diffState && this.diffState.runId === runId && !this.diffState.loading) {
      this.diffState = null;
      cx.notify();
      return;
    }
    this.diffState = { runId, loading: true, diff: "", error: null };
    cx.notify();
    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        const res = await this.api(`/api/v1/runs/${encodeURIComponent(runId)}/diff`);
        this.diffState = { runId, loading: false, diff: res.diff || "", error: null };
      } catch (err) {
        this.diffState = { runId, loading: false, diff: "", error: String(err) };
      }
      taskCx.notify();
    });
  }

  openProjectDetail(cx, projectId) {
    this.selectedProjectId = projectId;
    this.projectDetail = null;
    this.sprintState = null;
    this.detailLoading = true;
    cx.notify();
    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        this.projectDetail = await this.api(`/api/v1/projects/${encodeURIComponent(projectId)}`);
        this.error = null;
        if (this.projectDetail?.sprint_config?.use_active_sprint) {
          this.sprintState = { projectId, loading: true, data: null, error: null };
          taskCx.notify();
          try {
            const sp = await this.api(`/api/v1/sprints?project_id=${encodeURIComponent(projectId)}`);
            this.sprintState = { projectId, loading: false, data: sp, error: null };
          } catch (spErr) {
            this.sprintState = { projectId, loading: false, data: null, error: String(spErr) };
          }
        }
      } catch (err) {
        this.error = String(err);
      } finally {
        this.detailLoading = false;
        taskCx.notify();
      }
    });
  }

  triggerAction(cx, path, body = {}) {
    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        await this.api(path, "POST", body);
        await this.refresh(taskCx);
        if (this.activeTab === "projects" && this.selectedProjectId && path.startsWith("/api/v1/sprints/refill")) {
          const pid = this.selectedProjectId;
          try {
            const sp = await this.api(`/api/v1/sprints?project_id=${encodeURIComponent(pid)}`);
            this.sprintState = { projectId: pid, loading: false, data: sp, error: null };
            taskCx.notify();
          } catch (_) {}
        }
      } catch (err) {
        this.error = String(err);
        taskCx.notify();
      }
    });
  }

  setTaskQueue(cx, projectId, taskKey, payload) {
    this.triggerAction(
      cx,
      `/api/v1/tasks/${encodeURIComponent(projectId)}/${encodeURIComponent(taskKey)}/queue`,
      payload
    );
  }

  requestMergePreflight(cx, runId) {
    this._mergeState[runId] = { loading: true, preflight: null, error: null };
    cx.notify();
    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        const res = await this.api(`/api/v1/runs/${encodeURIComponent(runId)}/merge`, "POST", { confirm: false });
        this._mergeState[runId] = { loading: false, preflight: res, error: null };
      } catch (err) {
        this._mergeState[runId] = { loading: false, preflight: null, error: String(err) };
      }
      taskCx.notify();
    });
  }

  confirmMerge(cx, runId) {
    const prev = this._mergeState[runId] || {};
    this._mergeState[runId] = { loading: true, preflight: prev.preflight || null, error: null };
    cx.notify();
    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        const res = await this.api(`/api/v1/runs/${encodeURIComponent(runId)}/merge`, "POST", { confirm: true });
        if (res.merged) {
          delete this._mergeState[runId];
          await this.refresh(taskCx);
          return;
        }
        const msg = (res.blockers || []).join("; ") || "Merge blocked";
        this._mergeState[runId] = { loading: false, preflight: res, error: msg };
      } catch (err) {
        this._mergeState[runId] = { loading: false, preflight: prev.preflight || null, error: String(err) };
      }
      taskCx.notify();
    });
  }

  // --- Modal Helpers ---

  openLimitsModal(projectId) {
    openOverlay({
      mod: "autofixer-panel",
      kind: "dialog",
      modal: true,
      width: 430,
      height: 470,
      props: { dialog: "limits", project_id: projectId, url: this.baseUrl() },
    });
  }

  dialogScopeKey(scopeType, projectId, taskKey = "") {
    if (scopeType === "panel") return "panel";
    return scopeType === "task" ? `task:${projectId}/${taskKey}` : `project:${projectId}`;
  }

  dialogWinKey(scopeKey) {
    return `af-dlg-${String(scopeKey).replace(/[^a-zA-Z0-9_-]/g, "_")}`;
  }

  findLayoutSlot(node) {
    if (!node || !Array.isArray(node.children)) return null;
    for (let i = 0; i < node.children.length; i++) {
      const child = node.children[i];
      if (!child) continue;
      if (
        child.id === INLINE_DIALOG_NODE_ID ||
        (child.type === "block" && child.content && child.content.mod === "autofixer-panel")
      ) {
        return { parent: node, index: i, node: child };
      }
      const nested = this.findLayoutSlot(child);
      if (nested) return nested;
    }
    return null;
  }

  canUseInlinePanelLayout() {
    if (checking()) return false;
    const layName = String(shared("layout") || "");
    if (!layName || SHIPPED_LAYOUTS.has(layName)) return false;
    const tree = layout();
    return Boolean(tree && this.findLayoutSlot(tree));
  }

  savePanelViewState() {
    if (this.dialogMode) return;
    setShared(VIEW_STATE_SHARED_KEY, {
      activeTab: this.activeTab,
      filterStatusGroup: this.filterStatusGroup,
      filterProject: this.filterProject,
      filterQuery: this.filterQuery,
      includeArchived: this.includeArchived,
      sortBy: this.sortBy,
      selectedTaskRef: this.selectedTaskRef,
      selectedProjectId: this.selectedProjectId,
    });
  }

  openDialogInline({ scopeType, projectId, taskKey = "", title = "", scopeKey, winKey, viewMode = "terminal", terminal = "", agentKey = "", folder = "", sessionId = "" }) {
    if (!this.canUseInlinePanelLayout()) return false;
    const current = layout();
    if (!current) return false;
    const next = JSON.parse(JSON.stringify(current));
    const slot = this.findLayoutSlot(next);
    if (!slot) return false;

    const { parent, index, node } = slot;
    if (node.id !== INLINE_DIALOG_NODE_ID) {
      setShared(INLINE_ORIG_SHARED_KEY, {
        id: node.id || "autofixer-panel",
        props: node.content?.props || undefined,
        min: node.min,
        max: node.max,
      });
      this.savePanelViewState();
    }

    const showNotes = viewMode === "notes" || !terminal;
    const bodyBlock = showNotes
      ? {
          id: "af-panel-dlg-body",
          type: "block",
          content: {
            mod: "autofixer-panel",
            props: {
              dialog: "notes",
              inline: true,
              scope_type: scopeType,
              project_id: projectId,
              task_key: taskKey,
              title,
              url: this.baseUrl(),
              win_key: winKey,
              scope_key: scopeKey,
            },
          },
        }
      : {
          id: "af-panel-dlg-body",
          type: "block",
          content: { terminal },
        };

    const replacement = {
      id: INLINE_DIALOG_NODE_ID,
      type: "column",
      divider: { width: 1, color: "border" },
      resizable: false,
      children: [
        {
          id: "af-panel-dlg-head",
          type: "block",
          size: { px: 96 },
          content: {
            mod: "autofixer-panel",
            props: {
              dialog: "term-header",
              inline: true,
              scope_type: scopeType,
              project_id: projectId,
              task_key: taskKey,
              title,
              url: this.baseUrl(),
              win_key: winKey,
              scope_key: scopeKey,
              view_mode: showNotes ? "notes" : "terminal",
              terminal,
              agent_key: agentKey,
              folder,
              session_id: sessionId,
            },
          },
        },
        bodyBlock,
      ],
    };
    if (node.size !== undefined) replacement.size = node.size;
    if (node.min !== undefined) replacement.min = node.min;
    if (node.max !== undefined) replacement.max = node.max;
    parent.children[index] = replacement;
    run("layout.set", { layout: next });
    if (!showNotes && terminal) {
      run("pane.focus", { terminal });
    }
    return true;
  }

  closeInlineDialog() {
    const current = layout();
    if (!current) return false;
    const next = JSON.parse(JSON.stringify(current));
    const slot = this.findLayoutSlot(next);
    if (!slot || slot.node.id !== INLINE_DIALOG_NODE_ID) return false;

    const orig = shared(INLINE_ORIG_SHARED_KEY) || {};
    const restoredContent = orig.props
      ? { mod: "autofixer-panel", props: orig.props }
      : { mod: "autofixer-panel" };
    const restored = {
      id: orig.id || "autofixer-panel",
      type: "block",
      content: restoredContent,
    };
    if (slot.node.size !== undefined) restored.size = slot.node.size;
    else restored.size = { px: 320 };
    if (orig.min !== undefined) restored.min = orig.min;
    else if (slot.node.min !== undefined) restored.min = slot.node.min;
    if (orig.max !== undefined) restored.max = orig.max;
    else if (slot.node.max !== undefined) restored.max = slot.node.max;

    slot.parent.children[slot.index] = restored;
    setShared(INLINE_ORIG_SHARED_KEY, null);
    run("layout.set", { layout: next });
    return true;
  }

  closeDialogView(p) {
    if (p && p.inline) {
      if (this.closeInlineDialog()) return;
    }
    if (p && p.overlay) {
      closeOverlay(p.overlay);
    }
  }

  findDialogTerminal(scopeKey, agentKey = "") {
    const live = (terminals() || []).filter(
      (term) => term && term.state === "live" && term.labels?.["autofixer.dialog"] === scopeKey
    );
    if (agentKey) {
      return live.find((term) => term.labels?.["autofixer.agent"] === agentKey) || null;
    }
    return live[0] || null;
  }

  buildAgentPrompt(scopeType, projectId, taskKey, ctx, messages = [], isSystemPrompt = false, marker = "", afRoot = "") {
    const lines = [];
    if (marker) lines.push(marker);

    if (scopeType === "panel") {
      lines.push("Контекст панели Autofixer (общий обзор, без привязки к частному проекту или задаче)");
      const status = ctx?.status || {};
      const budgets = status.budgets || {};
      const paused = Boolean(budgets.global_paused);
      const cost = Number(budgets.global_daily_cost_usd ?? 0).toFixed(2);
      const limCost = Number(budgets.global_limits?.daily_cost_usd ?? 0).toFixed(0);
      const slots = Number(budgets.active_global ?? 0);
      const maxSlots = Number(budgets.global_limits?.max_concurrency ?? 0);
      lines.push(`Глобальный статус: ${paused ? "PAUSED" : "ACTIVE"} | Слоты: ${slots}/${maxSlots} | Бюджет сегодня: $${cost}/$${limCost}`);
      if (afRoot) lines.push(`Рабочий каталог панели (Autofixer): ${afRoot}`);

      const svcs = Array.isArray(status.services) ? status.services : [];
      if (svcs.length) {
        lines.push("Сервисы:");
        for (const s of svcs.slice(0, 15)) {
          lines.push(`- ${s.name}: ${s.status}${s.detail ? ` (${s.detail})` : ""}`);
        }
      }

      const sc = ctx?.status_counts || {};
      lines.push(
        `Сводка задач: всего ${sc.all ?? 0} (в работе ${sc.active ?? 0}, очередь ${sc.queued ?? 0}, внимание ${sc.attention ?? 0}, проблемы ${sc.problem ?? 0}, готово ${sc.done ?? 0})`
      );

      const projs = Array.isArray(ctx?.projects) ? ctx.projects : [];
      if (projs.length) {
        lines.push("Проекты:");
        for (const pr of projs.slice(0, 20)) {
          const u = pr.usage || {};
          const b = pr.budgets || {};
          const lp = pr.last_poll ? `, очередь=${pr.last_poll.pending ?? 0}` : "";
          lines.push(
            `- ${pr.id} (${pr.mode}, ${pr.paused ? "paused" : "active"}): $${Number(u.daily_cost_usd || 0).toFixed(2)}/$${Number(b.daily_cost_usd || 0).toFixed(0)}, слоты=${u.active_runs ?? 0}/${pr.max_concurrency ?? 1}${lp}`
          );
        }
      }

      const tasks = Array.isArray(ctx?.tasks) ? ctx.tasks : [];
      if (tasks.length) {
        lines.push("Приоритетные задачи (внимание/проблемы/в работе):");
        for (const tk of tasks.slice(0, 12)) {
          lines.push(`- ${tk.project_id}/${tk.task_key} [${tk.effective_status || tk.status}]: ${tk.task_title || ""}`);
        }
      }

      const aps = Array.isArray(ctx?.approvals) ? ctx.approvals : [];
      if (aps.length) {
        lines.push("Ожидающие аппрувы:");
        for (const ap of aps.slice(0, 8)) {
          lines.push(`- ${ap.project_id}/${ap.task_key || "-"} (${ap.kind}): ${ap.human_summary || ""}`);
        }
      }
    } else if (scopeType === "task" && ctx?.task) {
      const t = ctx.task;
      lines.push(`Контекст задачи Autofixer: ${t.project_id}/${t.task_key}`);
      if (t.task_title) lines.push(`Название: ${t.task_title}`);
      lines.push(
        `Статус: ${t.effective_status || t.status} | Доска: ${t.board_status || "-"} | Посл. попытка: ${t.last_run_status || "-"} (попыток: ${t.attempts_count || 1})`
      );
      if (t.branch) lines.push(`Ветка: ${t.branch}`);
      const prs = t.pr_urls ? Object.entries(t.pr_urls) : [];
      if (prs.length) lines.push(`PR: ${prs.map(([a, u]) => `${a}=${u}`).join(", ")}`);
      if (t.workspace_root) lines.push(`Рабочий каталог: ${t.workspace_root}`);
      const repos = t.project_repos ? Object.entries(t.project_repos).sort() : [];
      if (repos.length) {
        lines.push("Репозитории проекта:");
        for (const [alias, r] of repos) {
          const v = Array.isArray(r.verify_commands) && r.verify_commands.length ? ` | verify: ${r.verify_commands.join("; ")}` : "";
          lines.push(`- ${alias}: ${r.path || "-"} (base: ${r.base || "-"}${v})`);
        }
      }
      if (t.human_summary) {
        lines.push("", "Итог последней попытки:", t.human_summary);
      }
    } else if (ctx && ctx.id) {
      lines.push(`Контекст проекта Autofixer: ${ctx.id}`);
      lines.push(`Режим: ${ctx.mode} | Трекер: ${ctx.tracker?.type || "-"} (${ctx.tracker?.board_id || "-"}) | Пауза: ${ctx.paused ? "да" : "нет"}`);
      if (ctx.workspace_root) lines.push(`Рабочий каталог: ${ctx.workspace_root}`);
      lines.push(
        `Бюджет сегодня: $${Number(ctx.usage?.daily_cost_usd || 0).toFixed(2)} / $${Number(ctx.budgets?.daily_cost_usd || 0).toFixed(0)} | Токены: ${this.formatTokens(ctx.usage?.daily_tokens)} / ${this.formatTokens(ctx.budgets?.daily_tokens)}`
      );
      const repos = ctx.repos ? Object.entries(ctx.repos).sort() : [];
      if (repos.length) {
        lines.push("Репозитории проекта:");
        for (const [alias, r] of repos) {
          const v = Array.isArray(r.verify_commands) && r.verify_commands.length ? ` | verify: ${r.verify_commands.join("; ")}` : "";
          lines.push(`- ${alias}: ${r.path || "-"} (base: ${r.base || "-"}, delivery: ${r.delivery || "-"}${v})`);
        }
      }
    } else {
      lines.push(scopeType === "task" ? `Контекст задачи Autofixer: ${projectId}/${taskKey}` : `Контекст проекта Autofixer: ${projectId}`);
    }

    if (Array.isArray(messages) && messages.length > 0) {
      const recent = messages.slice(-6);
      lines.push("", "Последние заметки / переписка в Autofixer:");
      for (const m of recent) {
        const who = m.role === "assistant" ? "AI" : "Оператор";
        lines.push(`- [${who} / ${m.mode || "note"}]: ${String(m.content || "").trim()}`);
      }
    }

    if (scopeType === "panel") {
      lines.push(
        "",
        "Работа с Autofixer Control API и трекерами проектов (AUTOFIXER_URL выставлен; AUTOFIXER_PROJECT_ID и AUTOFIXER_TASK_KEY пусты намеренно):",
        "- Статус/проекты/задачи/статистика/сервисы доступны через Control API ($AUTOFIXER_URL/api/v1/status, /api/v1/projects, /api/v1/tasks, /api/v1/stats, /api/v1/services)",
        "- Для работы с трекером конкретного проекта передавай --project <project_id> (и --task <task_key>): python3 -m autofixer.cli dialog-tracker list --project <id>"
      );
    } else {
      lines.push(
        "",
        "Работа с трекером проекта (Vibe / доска) через Autofixer (переменные AUTOFIXER_* уже выставлены в окружении):",
        "- Показать тикет и комментарии: python3 -m autofixer.cli dialog-tracker show",
        "- Добавить комментарий / найденную инфу: python3 -m autofixer.cli dialog-tracker comment --text \"...\"",
        "- Дополнить описание / вернуть в очередь: python3 -m autofixer.cli dialog-tracker update --append-description \"...\" --requeue",
        "- Список задач / создать задачу: python3 -m autofixer.cli dialog-tracker list | python3 -m autofixer.cli dialog-tracker create --title \"...\" --description \"...\""
      );
    }

    if (!isSystemPrompt) {
      lines.push(
        "",
        "Прими этот контекст для дальнейшей работы в сессии. Пока ничего не меняй и не запускай — кратко подтверди готовность (1–2 строки) и жди мой запрос."
      );
    }
    return lines.join("\n");
  }

  buildAgentArgv(agent, contextPrompt, sessionId = "") {
    if (!agent || agent.key === "shell") return null;
    const runCmd = Array.isArray(agent.run) ? agent.run : [];
    if (!runCmd.length) return null;
    const bin = String(runCmd[0] || "").split("/").pop();
    if (bin === "claude" || agent.key === "claude") {
      const extra = sessionId ? ["--session-id", sessionId] : [];
      return [...runCmd, ...extra, "--append-system-prompt", contextPrompt];
    }
    if (bin === "agy" || agent.key === "antigravity") {
      return [...runCmd, "-i", contextPrompt];
    }
    if (bin === "opencode" || agent.key === "opencode") {
      return [...runCmd, "--prompt", contextPrompt];
    }
    return [...runCmd, contextPrompt];
  }

  async fetchDialogContext(scopeType, projectId, taskKey = "") {
    if (scopeType === "panel") {
      const [statusRes, projRes, tasksRes, apRes, msgRes] = await Promise.all([
        this.api("/api/v1/status").catch(() => null),
        this.api("/api/v1/projects").catch(() => ({ projects: [] })),
        this.api("/api/v1/tasks?limit=15&sort=attention").catch(() => ({ tasks: [], status_counts: {} })),
        this.api("/api/v1/approvals?status=pending").catch(() => ({ approvals: [] })),
        this.api("/api/v1/panel/messages").catch(() => ({ messages: [] })),
      ]);
      return {
        ctx: {
          status: statusRes || {},
          projects: projRes?.projects || [],
          tasks: tasksRes?.tasks || [],
          status_counts: tasksRes?.status_counts || {},
          approvals: apRes?.approvals || [],
        },
        messages: msgRes?.messages || [],
      };
    }
    const ctxPath =
      scopeType === "task"
        ? `/api/v1/tasks/${encodeURIComponent(projectId)}/${encodeURIComponent(taskKey)}`
        : `/api/v1/projects/${encodeURIComponent(projectId)}`;
    const msgPath =
      scopeType === "task"
        ? `/api/v1/tasks/${encodeURIComponent(projectId)}/${encodeURIComponent(taskKey)}/messages`
        : `/api/v1/projects/${encodeURIComponent(projectId)}/messages`;
    const [ctxRes, msgRes] = await Promise.all([
      this.api(ctxPath).catch(() => null),
      this.api(msgPath).catch(() => ({ messages: [] })),
    ]);
    return { ctx: ctxRes, messages: msgRes?.messages || [] };
  }

  async spawnDialogTerminal({ scopeType, projectId, taskKey, scopeKey, agent }) {
    const agentKey = agent?.key || "shell";
    const isPanel = scopeType === "panel";
    const [{ ctx, messages }, reg] = await Promise.all([
      this.fetchDialogContext(scopeType, projectId, taskKey),
      this.api("/api/v1/dialog-sessions", "POST", {
        scope: scopeType,
        project_id: isPanel ? PANEL_SCOPE_ID : projectId,
        task_key: scopeType === "task" ? taskKey : "",
        agent_key: agentKey,
      }).catch(() => null),
    ]);
    const sessionId = String(reg?.session?.session_id || "");
    const marker = String(reg?.marker || (sessionId ? `[autofixer-session:${sessionId}]` : ""));
    const afRoot = String(reg?.autofixer_root || "");
    const folder = isPanel
      ? afRoot || String(reg?.session?.workspace_root || "")
      : scopeType === "task"
        ? ctx?.task?.workspace_root || ""
        : ctx?.workspace_root || "";
    const isSystemPrompt = agentKey === "claude" || String(agent?.run?.[0] || "").split("/").pop() === "claude";
    const promptText = this.buildAgentPrompt(scopeType, projectId, taskKey, ctx, messages, isSystemPrompt, marker, afRoot);
    const agentArgv = this.buildAgentArgv(agent, promptText, sessionId);
    const hcArgs = [
      "run",
      "--bg",
      "--no-parent",
      "--outlive-parent",
      "--label",
      `autofixer.dialog=${scopeKey}`,
      "--label",
      `autofixer.agent=${agentKey}`,
    ];
    if (sessionId) hcArgs.push("--label", `autofixer.session=${sessionId}`);
    hcArgs.push("--json");
    if (folder) hcArgs.push("--cwd", folder);

    const envPrefix = [
      "env",
      `AUTOFIXER_URL=${this.baseUrl()}`,
      `AUTOFIXER_PROJECT_ID=${isPanel ? "" : projectId}`,
      `AUTOFIXER_TASK_KEY=${scopeType === "task" ? taskKey : ""}`,
      `AUTOFIXER_SESSION_ID=${sessionId}`,
    ];
    if (agentArgv && agentArgv.length) {
      hcArgs.push(
        "--",
        ...envPrefix,
        "/bin/sh",
        "-c",
        'AF_ROOT="$1"; shift; if [ -n "$AF_ROOT" ]; then export PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}$AF_ROOT"; fi; SH="${SHELL:-/bin/sh}"; exec "$SH" -ic "\\"\\$@\\"; exec \\"\\$0\\" -i" "$SH" "$@"',
        "autofixer-agent",
        afRoot,
        ...agentArgv
      );
    } else {
      hcArgs.push(
        "--",
        ...envPrefix,
        "/bin/sh",
        "-c",
        'AF_ROOT="$1"; if [ -n "$AF_ROOT" ]; then export PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}$AF_ROOT"; fi; SH="${SHELL:-/bin/sh}"; exec "$SH" -i',
        "autofixer-shell",
        afRoot
      );
    }
    const res = await hc(hcArgs);
    if (res.code !== 0) {
      throw new Error((res.stderr || res.stdout || `hc exit ${res.code}`).trim().slice(0, 180));
    }
    const parsed = JSON.parse(res.stdout);
    const address = String(parsed.address || "");
    if (sessionId && address) {
      this.api(`/api/v1/dialog-sessions/${encodeURIComponent(sessionId)}/sync`, "POST", { terminal_id: address }).catch(() => {});
    }
    return { address, folder, agentKey, sessionId };
  }

  openDialogWindow(opts) {
    if (this.openDialogInline(opts)) return;

    const { scopeType, projectId, taskKey = "", title = "", scopeKey, winKey, viewMode = "terminal", terminal = "", agentKey = "", folder = "", sessionId = "" } = opts;
    const showNotes = viewMode === "notes" || !terminal;
    const bodyBlock = showNotes
      ? {
          id: "af-win-body",
          type: "block",
          content: {
            mod: "autofixer-panel",
            props: {
              dialog: "notes",
              scope_type: scopeType,
              project_id: projectId,
              task_key: taskKey,
              title,
              url: this.baseUrl(),
              win_key: winKey,
              scope_key: scopeKey,
            },
          },
        }
      : {
          id: "af-win-body",
          type: "block",
          content: { terminal },
        };

    openOverlay({
      kind: "window",
      key: winKey,
      width: 860,
      height: 620,
      layout: {
        id: "af-win-root",
        type: "column",
        divider: { width: 1, color: "border" },
        resizable: false,
        children: [
          {
            id: "af-win-head",
            type: "block",
            size: { px: 76 },
            content: {
              mod: "autofixer-panel",
              props: {
                dialog: "term-header",
                scope_type: scopeType,
                project_id: projectId,
                task_key: taskKey,
                title,
                url: this.baseUrl(),
                win_key: winKey,
                scope_key: scopeKey,
                view_mode: showNotes ? "notes" : "terminal",
                terminal,
                agent_key: agentKey,
                folder,
                session_id: sessionId,
              },
            },
          },
          bodyBlock,
        ],
      },
    });
    if (!showNotes && terminal) {
      run("pane.focus", { terminal });
    }
  }

  openEmbeddedDialog(cx, { scopeType, projectId, taskKey = "", title = "" }) {
    const scopeKey = this.dialogScopeKey(scopeType, projectId, taskKey);
    const winKey = this.dialogWinKey(scopeKey);
    const existing = this.findDialogTerminal(scopeKey);
    if (existing) {
      this.openDialogWindow({
        scopeType,
        projectId,
        taskKey,
        title,
        scopeKey,
        winKey,
        viewMode: "terminal",
        terminal: existing.address,
        agentKey: String(existing.labels?.["autofixer.agent"] || ""),
        folder: existing.cwd || "",
        sessionId: String(existing.labels?.["autofixer.session"] || ""),
      });
      return;
    }

    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        let installed = [];
        try {
          const allAgents = await knownAgents({});
          installed = (allAgents || []).filter((a) => a && a.installed);
        } catch (_) {
          const cached = shared("new-menu.agents")?.[""] || [];
          installed = cached.filter((a) => a && a.installed);
        }
        const pref = String(shared("autofixer.preferred_agent") || "");
        const chosen =
          pref === "shell"
            ? { key: "shell", name: "Shell" }
            : installed.find((a) => a.key === pref) || installed[0] || { key: "shell", name: "Shell" };
        const spawned = await this.spawnDialogTerminal({
          scopeType,
          projectId,
          taskKey,
          scopeKey,
          agent: chosen,
        });
        this.openDialogWindow({
          scopeType,
          projectId,
          taskKey,
          title,
          scopeKey,
          winKey,
          viewMode: "terminal",
          terminal: spawned.address,
          agentKey: spawned.agentKey,
          folder: spawned.folder,
          sessionId: spawned.sessionId,
        });
      } catch (err) {
        this.error = String(err);
        taskCx.notify();
      }
    });
  }

  openTaskDialogModal(cx, projectId, taskKey, title = "") {
    this.openEmbeddedDialog(cx, { scopeType: "task", projectId, taskKey, title });
  }

  openProjectDialogModal(cx, projectId) {
    this.openEmbeddedDialog(cx, { scopeType: "project", projectId, taskKey: "", title: "" });
  }

  openPanelDialogModal(cx) {
    this.openEmbeddedDialog(cx, { scopeType: "panel", projectId: PANEL_SCOPE_ID, taskKey: "", title: "" });
  }

  switchDialogAgent(cx, agentObj, forceRestart = false) {
    const p = props() || {};
    const scopeType = String(p.scope_type || "project");
    const projectId = String(p.project_id || "");
    const taskKey = String(p.task_key || "");
    const title = String(p.title || "");
    const scopeKey = String(p.scope_key || this.dialogScopeKey(scopeType, projectId, taskKey));
    const winKey = String(p.win_key || this.dialogWinKey(scopeKey));
    const agentKey = agentObj?.key || "shell";

    setShared("autofixer.preferred_agent", agentKey);
    this.selectedAgentKey = agentKey;

    if (!forceRestart) {
      const existing = this.findDialogTerminal(scopeKey, agentKey);
      if (existing) {
        this.openDialogWindow({
          scopeType,
          projectId,
          taskKey,
          title,
          scopeKey,
          winKey,
          viewMode: "terminal",
          terminal: existing.address,
          agentKey,
          folder: existing.cwd || p.folder || "",
          sessionId: String(existing.labels?.["autofixer.session"] || ""),
        });
        return;
      }
    } else if (p.terminal) {
      if (p.session_id) {
        this.api(`/api/v1/dialog-sessions/${encodeURIComponent(String(p.session_id))}/close`, "POST", {}).catch(() => {});
      }
      run("terminal.kill", { terminal: p.terminal });
    }

    this.dialogBusy = true;
    this.error = null;
    cx.notify();
    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        const spawned = await this.spawnDialogTerminal({
          scopeType,
          projectId,
          taskKey,
          scopeKey,
          agent: agentObj,
        });
        this.dialogBusy = false;
        this.openDialogWindow({
          scopeType,
          projectId,
          taskKey,
          title,
          scopeKey,
          winKey,
          viewMode: "terminal",
          terminal: spawned.address,
          agentKey: spawned.agentKey,
          folder: spawned.folder || p.folder || "",
          sessionId: spawned.sessionId,
        });
      } catch (err) {
        this.dialogBusy = false;
        this.error = String(err);
        taskCx.notify();
      }
    });
  }

  switchDialogViewMode(viewMode) {
    const p = props() || {};
    const scopeType = String(p.scope_type || "project");
    const projectId = String(p.project_id || "");
    const taskKey = String(p.task_key || "");
    const title = String(p.title || "");
    const scopeKey = String(p.scope_key || this.dialogScopeKey(scopeType, projectId, taskKey));
    const winKey = String(p.win_key || this.dialogWinKey(scopeKey));
    const curTerm = String(p.terminal || "");
    const liveObj = curTerm
      ? (terminals() || []).find((t) => t.address === curTerm && t.state === "live")
      : this.findDialogTerminal(scopeKey);
    const liveTerm = liveObj?.address || "";
    const sid = String(p.session_id || liveObj?.labels?.["autofixer.session"] || "");
    this.openDialogWindow({
      scopeType,
      projectId,
      taskKey,
      title,
      scopeKey,
      winKey,
      viewMode,
      terminal: liveTerm,
      agentKey: String(p.agent_key || this.selectedAgentKey || ""),
      folder: String(p.folder || ""),
      sessionId: sid,
    });
  }

  async loadLimitsModal(cx, projectId) {
    this.dialogBusy = true;
    cx.notify();
    try {
      const p = await this.api(`/api/v1/projects/${encodeURIComponent(projectId)}`);
      this.limitProject = p;
      const b = p.budgets || {};
      const initial = {
        daily_cost_usd: String(b.daily_cost_usd ?? ""),
        daily_tokens: String(b.daily_tokens ?? ""),
        max_cost_usd_per_task: String(b.max_cost_usd_per_task ?? ""),
        max_tokens_per_task: String(b.max_tokens_per_task ?? ""),
        max_concurrency: String(p.max_concurrency ?? 1),
      };
      for (const f of LIMIT_FIELDS) {
        const val = initial[f.key] || "";
        this.limitValues[f.key] = val;
        if (this.limitInputs[f.key]) this.limitInputs[f.key].set_value(val);
      }
      this.error = null;
    } catch (err) {
      this.error = String(err);
    } finally {
      this.dialogBusy = false;
      cx.notify();
    }
  }

  saveLimitsModal(cx, reset = false) {
    const p = props() || {};
    const projectId = String(p.project_id || "");
    this.dialogBusy = true;
    this.error = null;
    this.dialogNotice = "";
    cx.notify();
    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        let body;
        if (reset) {
          body = { reset: true };
        } else {
          body = {};
          for (const f of LIMIT_FIELDS) {
            const raw = String(this.limitValues[f.key] ?? "").trim();
            if (!raw) continue;
            const num = Number(raw);
            if (!Number.isFinite(num)) throw new Error(`Некорректное число: ${f.label}`);
            body[f.key] = num;
          }
        }
        const res = await this.api(`/api/v1/projects/${encodeURIComponent(projectId)}/limits`, "POST", body);
        this.limitProject = res.project || this.limitProject;
        this.dialogNotice = reset ? "Лимиты сброшены к профилю" : "Лимиты сохранены";
        if (reset && this.limitProject) {
          await this.loadLimitsModal(taskCx, projectId);
          this.dialogNotice = "Лимиты сброшены к профилю";
        }
      } catch (err) {
        this.error = String(err);
      } finally {
        this.dialogBusy = false;
        taskCx.notify();
      }
    });
  }

  async loadDialogMessages(cx) {
    const p = props() || {};
    const scopeType = String(p.scope_type || (this.dialogMode === "panel" ? "panel" : this.dialogMode === "project" ? "project" : "task"));
    const pid = String(p.project_id || "");
    const tk = String(p.task_key || "");
    const msgPath =
      scopeType === "task"
        ? `/api/v1/tasks/${encodeURIComponent(pid)}/${encodeURIComponent(tk)}/messages`
        : scopeType === "panel"
          ? "/api/v1/panel/messages"
          : `/api/v1/projects/${encodeURIComponent(pid)}/messages`;
    const ctxPath =
      scopeType === "task"
        ? `/api/v1/tasks/${encodeURIComponent(pid)}/${encodeURIComponent(tk)}`
        : scopeType === "panel"
          ? "/api/v1/status"
          : `/api/v1/projects/${encodeURIComponent(pid)}`;
    this.dialogBusy = true;
    cx.notify();
    try {
      const [msgRes, ctxRes] = await Promise.all([this.api(msgPath), this.api(ctxPath)]);
      this.dialogMessages = msgRes.messages || [];
      this.dialogContext = ctxRes;
      this.error = null;
    } catch (err) {
      this.error = String(err);
    } finally {
      this.dialogBusy = false;
      cx.notify();
    }
  }

  sendDialogMessage(cx, mode) {
    const p = props() || {};
    const scopeType = String(p.scope_type || (this.dialogMode === "panel" ? "panel" : this.dialogMode === "project" ? "project" : "task"));
    const pid = String(p.project_id || "");
    const tk = String(p.task_key || "");
    const text = String(this.msgText || "").trim();
    if (!text || this.dialogBusy) return;
    const path =
      scopeType === "task"
        ? `/api/v1/tasks/${encodeURIComponent(pid)}/${encodeURIComponent(tk)}/messages`
        : scopeType === "panel"
          ? "/api/v1/panel/messages"
          : `/api/v1/projects/${encodeURIComponent(pid)}/messages`;
    const payload = scopeType === "panel" && mode === "intake" ? { mode, text, create_ticket: true } : { mode, text };
    const timeoutMs = mode === "chat" ? 55000 : 15000;
    this.dialogBusy = true;
    this.error = null;
    this.dialogNotice = mode === "chat" ? "AI готовит ответ..." : "Отправка...";
    cx.notify();
    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        const res = await this.api(path, "POST", payload, timeoutMs);
        this.dialogMessages = res.messages || this.dialogMessages;
        this.msgText = "";
        if (this.msgInput) this.msgInput.set_value("");
        this.dialogNotice =
          mode === "note_and_requeue"
            ? "Информация добавлена, задача возвращена в очередь"
            : mode === "intake"
              ? res.intake?.ticket_key
                ? `Создан тикет ${res.intake.ticket_key}`
                : res.intake?.action === "needs_clarification"
                  ? "Создан аппрув для уточнения проекта"
                  : scopeType === "panel"
                    ? "Идея записана в инбокс"
                    : "Идея записана в проект"
              : mode === "note"
                ? "Сохранено"
                : "";
      } catch (err) {
        this.error = String(err);
        this.dialogNotice = "";
      } finally {
        this.dialogBusy = false;
        taskCx.notify();
      }
    });
  }

  // --- Formatters ---

  stripPrBlock(text) {
    return String(text || "")
      .replace(/\n?PR:\n(?:- [^\n]+\n?)*/g, "")
      .trim();
  }

  formatTokens(n) {
    const val = Number(n || 0);
    if (val >= 1000000) return `${(val / 1000000).toFixed(1)}M`;
    if (val >= 1000) return `${(val / 1000).toFixed(1)}k`;
    return String(val);
  }

  formatDuration(sec) {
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

  formatRelTime(iso) {
    if (!iso) return "";
    const ts = Date.parse(iso);
    if (Number.isNaN(ts)) return String(iso).slice(11, 16);
    const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
    if (diffSec < 60) return `${diffSec}с`;
    if (diffSec < 3600) return `${Math.floor(diffSec / 60)}м`;
    if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}ч`;
    return `${Math.floor(diffSec / 86400)}д`;
  }

  bucketColor(t, bucket) {
    if (["active", "in_progress", "in_review", "fixing"].includes(bucket)) return t.working;
    if (["queued", "unlabeled", "deferred", "ready", "feature", "bug"].includes(bucket)) return t.muted;
    if (["attention", "ready_to_merge"].includes(bucket)) return t.accent || t.working;
    if (["problem", "needs_attention"].includes(bucket)) return t.blocked;
    if (bucket === "done") return t.done;
    return t.foreground;
  }

  statusColor(t, status, group = "") {
    const s = String(status || "").toLowerCase();
    if (s === "held") return t.dim;
    if (["fixing", "pr_conflict", "ready_to_merge", "published", "awaiting_approval"].includes(s)) return t.accent || t.working;
    if (["running", "working", "in_progress", "in_review"].includes(s)) return t.working;
    if (["unlabeled", "deferred", "ready", "feature", "bug", "queued", "pending"].includes(s)) return t.muted;
    if (["needs_attention", "failed", "error", "rejected", "cancelled", "timed_out", "blocked", "budget_exhausted", "needs_info", "needs_human", "paused"].includes(s)) {
      return t.blocked;
    }
    if (["completed", "succeeded", "done", "merged", "approved", "already_done", "closed_externally", "ok", "confirmed"].includes(s)) return t.done;
    if (group) return this.bucketColor(t, group);
    return t.muted;
  }

  statusBadgeText(task) {
    const eff = task.effective_status || task.status || "";
    if (Boolean(task.held) || eff === "held") return "не брать";
    const simple = task.simple_status || "";
    return STATUS_LABELS[simple] || STATUS_LABELS[eff] || eff || "-";
  }

  serviceColor(t, status) {
    const s = String(status || "").toLowerCase();
    if (s === "ok") return t.done;
    if (s === "auth_error" || s === "unreachable" || s === "error") return t.blocked;
    return t.dim;
  }

  serviceStatusLabel(status) {
    const s = String(status || "").toLowerCase();
    if (s === "ok") return "OK";
    if (s === "auth_error") return "Auth";
    if (s === "unreachable") return "Недоступен";
    if (s === "error") return "Ошибка";
    return "...";
  }

  serviceTooltip(svc) {
    const lbl = this.serviceStatusLabel(svc.status);
    const parts = [`${svc.name} (${svc.kind}): ${lbl}`];
    if (svc.detail) parts.push(svc.detail);
    if (svc.latency_ms) parts.push(`${svc.latency_ms}ms`);
    if (svc.checked_at) parts.push(`${this.formatRelTime(svc.checked_at)} назад`);
    return parts.join(" · ");
  }

  renderServicePill(t, id, svc, onClick = null) {
    const col = this.serviceColor(t, svc.status);
    const bad = ["auth_error", "unreachable", "error"].includes(String(svc.status || ""));
    const tip = `${this.serviceTooltip(svc)}${onClick ? "\nКлик — перепроверить" : ""}`;
    const el = h_flex()
      .id(id)
      .flex_none()
      .items_center()
      .gap(4)
      .px(6)
      .py(1)
      .rounded(4)
      .bg(t.raised)
      .border_1()
      .border_color(bad ? t.blocked : t.border)
      .text_size(9.5)
      .font_medium()
      .text_color(bad ? t.blocked : t.muted)
      .tooltip(tip)
      .child(div().size(6).rounded_full().flex_none().bg(col))
      .child(svc.name)
      .when(bad, (b) => b.child(div().text_size(9).text_color(t.blocked).child(`(${this.serviceStatusLabel(svc.status)})`)));
    if (onClick) {
      return el
        .hover((s) => s.bg(t.hover).text_color(t.foreground))
        .cursor_pointer()
        .on_mouse_down("left", (_ev, downCx) => downCx.stop_propagation())
        .on_click((ev, clickCx) => {
          clickCx.stop_propagation();
          onClick(ev, clickCx);
        });
    }
    return el;
  }

  renderBtn(t, id, label, onClick, opts = {}) {
    const danger = Boolean(opts.danger);
    const active = Boolean(opts.active);
    const compact = Boolean(opts.compact);
    const btn = div()
      .id(id)
      .flex_none()
      .px(compact ? 7 : 9)
      .py(compact ? 2 : 4)
      .rounded(compact ? 5 : 6)
      .bg(danger ? t.blocked : active ? t.selected : t.raised)
      .border_1()
      .border_color(danger ? t.blocked : active ? t.accent || t.foreground : t.border)
      .text_size(compact ? 10.5 : 11.5)
      .font_medium()
      .text_color(opts.dimText ? t.dim : t.foreground)
      .hover((s) => s.bg(danger ? t.blocked : t.hover))
      .cursor_pointer()
      .on_mouse_down("left", (_ev, downCx) => {
        if (opts.stopProp) downCx.stop_propagation();
      })
      .on_click((ev, clickCx) => {
        if (opts.stopProp) clickCx.stop_propagation();
        onClick(ev, clickCx);
      })
      .child(label);
    return opts.tooltip ? btn.tooltip(opts.tooltip) : btn;
  }

  renderChip(t, id, label, active, onClick, accentColor = null, opts = {}) {
    const chip = div()
      .id(id)
      .flex_none()
      .px(7)
      .py(2)
      .rounded(5)
      .bg(active ? t.selected : t.raised)
      .border_1()
      .border_color(active ? accentColor || t.accent || t.foreground : t.border)
      .text_size(10.5)
      .font_medium()
      .text_color(active ? accentColor || t.foreground : accentColor || t.muted)
      .hover((s) => s.bg(t.hover).text_color(t.foreground))
      .cursor_pointer()
      .on_mouse_down("left", (_ev, downCx) => {
        if (opts.stopProp) downCx.stop_propagation();
      })
      .on_click((ev, clickCx) => {
        if (opts.stopProp) clickCx.stop_propagation();
        onClick(ev, clickCx);
      })
      .child(label);
    return opts.tooltip ? chip.tooltip(opts.tooltip) : chip;
  }

  // --- Modal Renderers ---

  renderLimitsModal(t) {
    const p = props() || {};
    const pid = String(p.project_id || "");
    const defs = this.limitProject?.default_budgets || {};
    return v_flex()
      .id("af-limits-modal")
      .track_focus(this.handle)
      .on_key_down((e, cx) => {
        if (e.key === "escape") {
          closeOverlay(p.overlay);
          cx.stop_propagation();
        }
      })
      .size_full()
      .min_h(0)
      .p(16)
      .gap(10)
      .bg(t.popover || t.background)
      .text_color(t.foreground)
      .child(
        h_flex()
          .w_full()
          .items_center()
          .gap(8)
          .child(div().flex_1().text_size(14).font_semibold().truncate().child(`Лимиты: ${pid}`))
          .child(div().text_size(10.5).text_color(t.dim).child("Esc"))
      )
      .when(Boolean(this.error), (el) =>
        el.child(div().p(7).rounded(6).bg(t.raised).border_1().border_color(t.blocked).text_size(11).text_color(t.blocked).whitespace_normal().child(this.error))
      )
      .when(Boolean(this.dialogNotice), (el) =>
        el.child(div().p(7).rounded(6).bg(t.raised).border_1().border_color(t.done).text_size(11).text_color(t.done).child(this.dialogNotice))
      )
      .child(
        v_flex()
          .id("af-limits-scroll")
          .flex_1()
          .min_h(0)
          .w_full()
          .gap(8)
          .overflow_y_scrollbar()
          .mode("hover")
          .children(
            LIMIT_FIELDS.map((f) => {
              const defVal = defs[f.key];
              return v_flex()
                .w_full()
                .min_w(0)
                .gap(3)
                .child(
                  h_flex()
                    .w_full()
                    .items_center()
                    .child(div().flex_1().text_size(11).text_color(t.muted).child(f.label))
                    .when(defVal !== undefined, (el) =>
                      el.child(div().text_size(10).text_color(t.dim).child(`профиль: ${defVal}`))
                    )
                )
                .child(
                  Input.new(this.limitInputs[f.key])
                    .h(32)
                    .px(9)
                    .rounded(6)
                    .border_1()
                    .border_color(t.border)
                    .bg(t.background)
                    .text_size(12)
                    .text_color(t.foreground)
                );
            })
          )
      )
      .child(
        h_flex()
          .w_full()
          .pt(4)
          .gap(6)
          .items_center()
          .child(
            this.renderBtn(t, "af-lim-reset", "Сбросить", (_ev, cx) => this.saveLimitsModal(cx, true), {
              compact: true,
              tooltip: "Сбросить переопределённые лимиты обратно к значениям из профиля",
            })
          )
          .child(div().flex_1())
          .child(
            this.renderBtn(t, "af-lim-close", "Закрыть", () => closeOverlay(p.overlay), {
              compact: true,
              tooltip: "Закрыть окно без сохранения изменений",
            })
          )
          .child(
            this.renderBtn(
              t,
              "af-lim-save",
              this.dialogBusy ? "..." : "Сохранить",
              (_ev, cx) => this.saveLimitsModal(cx, false),
              { active: true, compact: true, tooltip: "Применить новые лимиты бюджета и параллельности для проекта" }
            )
          )
      );
  }

  renderTermHeader(t) {
    const p = props() || {};
    const scopeType = String(p.scope_type || "project");
    const isTask = scopeType === "task";
    const isPanel = scopeType === "panel";
    const isInline = Boolean(p.inline);
    const pid = String(p.project_id || "");
    const tk = String(p.task_key || "");
    const scopeKey = String(p.scope_key || this.dialogScopeKey(scopeType, pid, tk));
    const viewMode = String(p.view_mode || "terminal");
    const curTerminal = String(p.terminal || "");
    const curAgentKey = String(p.agent_key || this.selectedAgentKey || "");
    const folder = String(p.folder || "");

    const liveTerm = curTerminal ? (terminals() || []).find((k) => k.address === curTerminal) : null;
    const agentState = curTerminal
      ? agents().find((a) => a.address === curTerminal)?.status ?? liveTerm?.status ?? null
      : null;
    const glyph = agentState === "working" ? SPIN[0] : agentState === "idle" ? "○" : agentState ? "●" : "·";
    const titleMain = isPanel ? "Панель Autofixer" : isTask ? `${pid} / ${tk}` : `Проект: ${pid}`;
    const titleSub = p.title ? String(p.title) : isPanel ? "Общий контекст" : folder;

    const liveByAgent = new Set(
      (terminals() || [])
        .filter((k) => k && k.state === "live" && k.labels?.["autofixer.dialog"] === scopeKey)
        .map((k) => String(k.labels?.["autofixer.agent"] || ""))
    );

    const agentChoices = [
      ...this.installedAgents.slice(0, 6),
      { key: "shell", name: "Shell" },
    ];
    const activeAgentObj =
      agentChoices.find((a) => a.key === curAgentKey) || agentChoices[0] || { key: "shell", name: "Shell" };

    return v_flex()
      .id("af-term-header")
      .size_full()
      .px(8)
      .py(5)
      .gap(5)
      .justify_center()
      .bg(t.surface || t.raised)
      .text_color(t.foreground)
      // Row 1: back button / title + terminal actions
      .child(
        h_flex()
          .w_full()
          .min_w(0)
          .items_center()
          .gap(5)
          .when(isInline, (el) =>
            el.child(
              this.renderBtn(
                t,
                "af-th-back",
                "← Назад",
                () => {
                  if (p.session_id) {
                    this.api(`/api/v1/dialog-sessions/${encodeURIComponent(String(p.session_id))}/sync`, "POST", {}).catch(() => {});
                  }
                  this.closeDialogView(p);
                },
                {
                  compact: true,
                  stopProp: true,
                  tooltip: "Вернуться в панель Autofixer (агент продолжит работу в фоне; вернётесь через «Диалог»)",
                }
              )
            )
          )
          .child(
            div()
              .w(12)
              .flex_none()
              .text_size(11.5)
              .text_color(t[agentState] ?? t.dim)
              .when(agentState === "working", (el) => el.frames(SPIN, 90))
              .child(glyph)
          )
          .child(
            div()
              .flex_1()
              .min_w(0)
              .truncate()
              .text_size(12)
              .font_semibold()
              .tooltip(titleSub ? `${titleMain} — ${titleSub}${folder ? `\n${folder}` : ""}` : titleMain)
              .child(titleMain)
          )
          .when(Boolean(this.sessionStats && (this.sessionStats.total_tokens > 0 || this.sessionStats.cost_usd > 0)), (el) =>
            el.child(
              div()
                .flex_none()
                .px(5)
                .py(1)
                .rounded(4)
                .bg(t.background)
                .border_1()
                .border_color(t.border)
                .text_size(9.5)
                .text_color(t.muted)
                .tooltip("Расход этой интерактивной сессии (записывается во вкладку «Статистика»)")
                .child(
                  `$${Number(this.sessionStats.cost_usd || 0).toFixed(3)} · ${this.formatTokens(this.sessionStats.total_tokens)}`
                )
            )
          )
          .when(Boolean(this.dialogBusy), (el) =>
            el.child(div().flex_none().text_size(10).text_color(t.working).child("запуск..."))
          )
          .when(Boolean(this.error), (el) =>
            el.child(
              div()
                .max_w(140)
                .truncate()
                .text_size(10)
                .text_color(t.blocked)
                .tooltip(this.error)
                .child(this.error)
            )
          )
          .when(Boolean(curTerminal && liveTerm?.state === "live"), (el) =>
            el
              .child(
                this.renderBtn(
                  t,
                  "af-th-keep",
                  isInline ? "↗" : "В таб ↗",
                  () => {
                    run("terminal.keep", { terminal: curTerminal });
                    this.closeDialogView(p);
                  },
                  { compact: true, stopProp: true, tooltip: "Вынести этот терминал в обычную вкладку активного Space" }
                )
              )
              .child(
                this.renderBtn(
                  t,
                  "af-th-restart",
                  "↻",
                  (_ev, clickCx) => this.switchDialogAgent(clickCx, activeAgentObj, true),
                  { compact: true, stopProp: true, tooltip: "Перезапустить агента с чистого листа и свежим контекстом" }
                )
              )
              .child(
                this.renderBtn(
                  t,
                  "af-th-kill",
                  "Стоп",
                  () => {
                    if (p.session_id) {
                      this.api(`/api/v1/dialog-sessions/${encodeURIComponent(String(p.session_id))}/close`, "POST", {}).catch(() => {});
                    }
                    run("terminal.kill", { terminal: curTerminal });
                    this.closeDialogView(p);
                  },
                  { danger: true, compact: true, stopProp: true, tooltip: "Завершить процесс агента и вернуться в панель" }
                )
              )
          )
          .when(!isInline, (el) =>
            el.child(
              this.renderBtn(
                t,
                "af-th-close",
                "✕",
                () => {
                  if (p.session_id) {
                    this.api(`/api/v1/dialog-sessions/${encodeURIComponent(String(p.session_id))}/sync`, "POST", {}).catch(() => {});
                  }
                  this.closeDialogView(p);
                },
                {
                  compact: true,
                  stopProp: true,
                  tooltip: "Свернуть окно (агент продолжит работу в фоне; вернётесь через «Диалог»)",
                }
              )
            )
          )
      )
      // Row 2: wrapped agent selector + Notes/Tracker tab switch
      .child(
        h_flex()
          .w_full()
          .min_w(0)
          .flex_wrap()
          .items_center()
          .gap(4)
          .children(
            agentChoices.map((a) => {
              const isSelected = viewMode === "terminal" && curAgentKey === a.key;
              const isAlive = liveByAgent.has(a.key);
              const lbl = isAlive ? `● ${a.name || a.key}` : a.name || a.key;
              const tip = isAlive
                ? `Переключиться на уже запущенную сессию ${a.name || a.key}`
                : a.key === "shell"
                  ? isPanel
                    ? "Открыть интерактивный shell в рабочем каталоге Autofixer"
                    : "Открыть интерактивный shell в рабочем каталоге проекта"
                  : `Запустить агента ${a.name || a.key} в контексте ${isPanel ? "всей панели Autofixer" : isTask ? "этой задачи" : "этого проекта"}`;
              return this.renderChip(
                t,
                `af-top-ag-${a.key}`,
                lbl,
                isSelected,
                (_ev, clickCx) => this.switchDialogAgent(clickCx, a, false),
                isAlive ? t.done : null,
                { stopProp: true, tooltip: tip }
              );
            })
          )
          .child(div().flex_1().min_w(0))
          .child(
            this.renderChip(
              t,
              "af-top-notes",
              isInline ? "Заметки" : isTask ? "Заметки / Трекер" : "Заметки / Идеи",
              viewMode === "notes",
              () => this.switchDialogViewMode(viewMode === "notes" ? "terminal" : "notes"),
              t.accent || t.working,
              {
                stopProp: true,
                tooltip: isTask
                  ? "Переключиться на заметки задачи, отправку уточнений в трекер и быстрый AI-чат"
                  : isPanel
                    ? "Переключиться на общие заметки панели, отправку идей/тикетов и быстрый AI-чат"
                    : "Переключиться на заметки проекта, отправку идей и быстрый AI-чат",
              }
            )
          )
      );
  }

  renderDialogModal(t) {
    const p = props() || {};
    const scopeType = String(p.scope_type || (this.dialogMode === "panel" ? "panel" : this.dialogMode === "project" ? "project" : "task"));
    const isTask = scopeType === "task";
    const isPanel = scopeType === "panel";
    const modeLabels = { chat: "AI-чат", note: "инфо", note_and_requeue: "инфо + в работу", intake: "идея" };

    return v_flex()
      .id("af-dialog-modal")
      .track_focus(this.handle)
      .size_full()
      .min_h(0)
      .p(12)
      .gap(8)
      .bg(t.popover || t.background)
      .text_color(t.foreground)
      .when(Boolean(this.error), (el) =>
        el.child(div().p(7).rounded(6).bg(t.raised).border_1().border_color(t.blocked).text_size(11).text_color(t.blocked).whitespace_normal().child(this.error))
      )
      .when(Boolean(this.dialogNotice), (el) =>
        el.child(div().p(6).rounded(6).bg(t.raised).border_1().border_color(t.border).text_size(10.5).text_color(t.done).child(this.dialogNotice))
      )
      .child(
        v_flex()
          .id("af-dlg-thread")
          .flex_1()
          .min_h(0)
          .w_full()
          .gap(6)
          .p(8)
          .rounded(6)
          .bg(t.background)
          .border_1()
          .border_color(t.border)
          .overflow_y_scrollbar()
          .mode("hover")
          .when(this.dialogMessages.length === 0, (el) =>
            el.child(
              div()
                .p(8)
                .text_size(11)
                .text_color(t.dim)
                .whitespace_normal()
                .child(
                  isTask
                    ? "Заметок пока нет. Напишите уточнение для задачи (отправится в трекер / вернёт в очередь) или задайте быстрый вопрос AI."
                    : isPanel
                      ? "Заметок пока нет. Оставьте общую заметку по панели, отправьте идею/тикет через анализатор или задайте быстрый вопрос AI."
                      : "Заметок пока нет. Оставьте заметку по проекту, отправьте идею или задайте быстрый вопрос AI."
                )
            )
          )
          .children(
            this.dialogMessages.map((m) => {
              const isAi = m.role === "assistant";
              return v_flex()
                .w_full()
                .min_w(0)
                .gap(3)
                .p(8)
                .rounded(6)
                .bg(t.raised)
                .border_1()
                .border_color(isAi ? t.accent || t.border : t.border)
                .child(
                  h_flex()
                    .w_full()
                    .items_center()
                    .gap(6)
                    .child(
                      div()
                        .text_size(10.5)
                        .font_semibold()
                        .text_color(isAi ? t.accent || t.done : t.foreground)
                        .child(isAi ? "AI" : "Оператор")
                    )
                    .child(
                      div()
                        .px(5)
                        .py(1)
                        .rounded(4)
                        .bg(t.background)
                        .text_size(9.5)
                        .text_color(t.dim)
                        .child(modeLabels[m.mode] || m.mode || "note")
                    )
                    .when(Boolean(m.synced_to_tracker), (el) =>
                      el.child(div().text_size(9.5).text_color(t.done).child("✓ в трекере"))
                    )
                    .child(div().flex_1())
                    .child(div().text_size(9.5).text_color(t.dim).child((m.created_at || "").slice(11, 19)))
                )
                .child(
                  div()
                    .w_full()
                    .min_w(0)
                    .whitespace_normal()
                    .text_size(11.5)
                    .text_color(t.foreground)
                    .child(m.content || "")
                );
            })
          )
      )
      .child(
        Textarea.new(this.msgInput)
          .w_full()
          .min_h(72)
          .px(10)
          .py(6)
          .rounded(7)
          .border_1()
          .border_color(t.accent || t.border)
          .bg(t.background)
          .text_size(12)
          .text_color(t.foreground)
      )
      .child(
        h_flex()
          .w_full()
          .flex_wrap()
          .gap(6)
          .items_center()
          .child(div().flex_none().text_size(10).text_color(t.dim).child("Enter — перенос строки"))
          .child(div().flex_1().min_w(0))
          .child(
            this.renderBtn(
              t,
              "af-dlg-chat",
              this.dialogBusy ? "..." : "Спросить AI",
              (_ev, cx) => this.sendDialogMessage(cx, "chat"),
              { compact: true, tooltip: "Задать быстрый read-only вопрос LLM по контексту (расход запишется в бюджет)" }
            )
          )
          .when(isTask, (el) =>
            el
              .child(
                this.renderBtn(
                  t,
                  "af-dlg-note",
                  "Добавить инфо",
                  (_ev, cx) => this.sendDialogMessage(cx, "note"),
                  { compact: true, tooltip: "Сохранить уточнение в Autofixer и отправить комментарием в трекер" }
                )
              )
              .child(
                this.renderBtn(
                  t,
                  "af-dlg-requeue",
                  "Инфо + в работу",
                  (_ev, cx) => this.sendDialogMessage(cx, "note_and_requeue"),
                  { active: true, compact: true, tooltip: "Сохранить уточнение, снять карантин и вернуть задачу в TODO для повторного запуска" }
                )
              )
          )
          .when(!isTask, (el) =>
            el
              .child(
                this.renderBtn(
                  t,
                  "af-dlg-pnote",
                  "Заметка",
                  (_ev, cx) => this.sendDialogMessage(cx, "note"),
                  { compact: true, tooltip: isPanel ? "Сохранить общую заметку в историю диалога панели" : "Сохранить заметку в историю диалога проекта" }
                )
              )
              .child(
                this.renderBtn(
                  t,
                  "af-dlg-pintake",
                  isPanel ? "Идея / Тикет" : "В идеи проекта",
                  (_ev, cx) => this.sendDialogMessage(cx, "intake"),
                  {
                    active: true,
                    compact: true,
                    tooltip: isPanel
                      ? "Отправить текст через анализатор (автоматически создаст тикет в подходящем проекте или сохранит как идею)"
                      : "Отправить текст в входящие идеи (intake) для этого проекта",
                  }
                )
              )
          )
      );
  }

  // --- Main Panel Header & Tabs ---

  renderHeader(t) {
    const budgets = this.status?.budgets || {};
    const paused = Boolean(budgets.global_paused);
    const cost = Number(budgets.global_daily_cost_usd ?? 0).toFixed(2);
    const limitCost = Number(budgets.global_limits?.daily_cost_usd ?? 0).toFixed(0);
    const activeSlots = Number(budgets.active_global ?? 0);
    const maxSlots = Number(budgets.global_limits?.max_concurrency ?? 0);
    const costText = limitCost > 0 ? `$${cost}/$${limitCost}` : `$${cost}`;
    const slotsText = maxSlots > 0 ? `${activeSlots}/${maxSlots}` : `${activeSlots}`;
    const attentionCount = Number(this.statusCounts?.attention ?? 0);
    const pausedProjects = this.projects.filter((p) => p.paused).length;

    const tabBtn = (id, label, countText, isActive, badgeDotColor, onClick) =>
      h_flex()
        .id(id)
        .flex_1()
        .min_w(0)
        .justify_center()
        .items_center()
        .gap(4)
        .py(5)
        .px(4)
        .rounded(6)
        .bg(isActive ? t.selected : t.raised)
        .border_1()
        .border_color(isActive ? t.accent || t.foreground : t.border)
        .text_size(11)
        .font_medium()
        .text_color(isActive ? t.foreground : t.muted)
        .hover((s) => s.bg(isActive ? t.selected : t.hover).text_color(t.foreground))
        .cursor_pointer()
        .on_click(onClick)
        .when(Boolean(badgeDotColor), (el) => el.child(div().size(6).rounded_full().flex_none().bg(badgeDotColor)))
        .child(div().truncate().child(label))
        .when(Boolean(countText !== ""), (el) =>
          el.child(div().flex_none().text_size(10).text_color(t.dim).child(String(countText)))
        );

    return v_flex()
      .flex_none()
      .w_full()
      .min_w(0)
      .gap(7)
      .px(10)
      .pt(10)
      .pb(8)
      .border_b_1()
      .border_color(t.border)
      .child(
        h_flex()
          .w_full()
          .min_w(0)
          .items_center()
          .gap(6)
          .child(div().size(8).rounded_full().flex_none().bg(paused ? t.blocked : t.done))
          .child(div().min_w(0).truncate().text_size(13).font_semibold().child("Autofixer"))
          .child(
            div()
              .flex_none()
              .px(5)
              .py(1)
              .rounded(4)
              .bg(t.raised)
              .border_1()
              .border_color(paused ? t.blocked : t.border)
              .text_size(9.5)
              .font_medium()
              .text_color(paused ? t.blocked : t.done)
              .child(paused ? "PAUSED" : "ACTIVE")
          )
          .child(div().flex_1().min_w(0))
          .child(div().flex_none().text_size(10.5).text_color(t.dim).tooltip("Активные слоты").child(slotsText))
          .child(div().flex_none().text_size(11).text_color(t.muted).tooltip("Расход за день / лимит").child(costText))
      )
      .when(Array.isArray(this.status?.services) && this.status.services.length > 0, (el) =>
        el.child(
          h_flex()
            .w_full()
            .min_w(0)
            .flex_wrap()
            .items_center()
            .gap(4)
            .children(
              (this.status.services || []).map((svc, idx) =>
                this.renderServicePill(t, `af-top-svc-${idx}`, svc, (_ev, clickCx) =>
                  this.triggerAction(clickCx, "/api/v1/services/check", {})
                )
              )
            )
        )
      )
      .child(
        h_flex()
          .w_full()
          .min_w(0)
          .flex_wrap()
          .gap(5)
          .items_center()
          .child(
            this.renderBtn(t, "af-refresh", "Refresh", (_ev, clickCx) => {
              this._actionTask = clickCx.spawn(async (taskCx) => {
                await this.refresh(taskCx);
              });
            }, { compact: true, dimText: this.loading, tooltip: "Обновить данные панели из Control API" })
          )
          .child(
            this.renderBtn(
              t,
              "af-poll",
              "Poll",
              (_ev, clickCx) => this.triggerAction(clickCx, "/api/v1/control/poll"),
              { compact: true, tooltip: "Немедленно опросить трекеры всех проектов и обновить статусы задач" }
            )
          )
          .child(
            this.renderBtn(
              t,
              "af-intake-toggle",
              this.intakeOpen ? "✕ Тикет" : "+ Тикет",
              (_ev, clickCx) => {
                this.intakeOpen = !this.intakeOpen;
                this.error = null;
                if (this.intakeOpen) {
                  if (this.liveSessionView) {
                    this._liveSessionLoop = (this._liveSessionLoop || 0) + 1;
                    this.liveSessionView = null;
                  }
                  if (this.intakeInput) {
                    this.intakeInput.focus();
                    if (!checking()) {
                      clickCx.timer.after(60, () => {
                        if (this.intakeOpen && this.intakeInput) this.intakeInput.focus();
                      });
                    }
                  }
                }
                clickCx.notify();
              },
              {
                compact: true,
                primary: this.intakeOpen,
                tooltip: "Создать тикет или идею — анализатор сам определит проект и тип",
              }
            )
          )
          .child(
            (() => {
              const panelLive = Boolean(this.findDialogTerminal("panel"));
              const panelMsgs = Number(this.status?.panel_messages_count ?? 0);
              const dlgLabel = panelLive
                ? "● Диалог"
                : panelMsgs > 0
                  ? `Диалог (${panelMsgs})`
                  : "Диалог";
              return this.renderBtn(
                t,
                "af-panel-dialog",
                dlgLabel,
                (_ev, clickCx) => this.openPanelDialogModal(clickCx),
                {
                  compact: true,
                  active: panelLive,
                  tooltip: "Открыть общий диалог с контекстом всей панели Autofixer (на всю панель)",
                }
              );
            })()
          )
          .child(div().flex_1().min_w(0))
          .child(
            this.renderBtn(
              t,
              "af-toggle-pause",
              paused ? "Resume" : "Pause",
              (_ev, clickCx) =>
                this.triggerAction(
                  clickCx,
                  paused ? "/api/v1/control/resume" : "/api/v1/control/pause",
                  { reason: "herdr" }
                ),
              {
                danger: !paused,
                compact: true,
                tooltip: paused
                  ? "Возобновить глобальный запуск задач Autofixer"
                  : "Поставить весь Autofixer на глобальную паузу",
              }
            )
          )
      )
      .child(
        h_flex()
          .w_full()
          .min_w(0)
          .gap(5)
          .child(
            tabBtn(
              "af-tab-tasks",
              "Задачи",
              this.statusCounts.all ?? this.tasks.length,
              this.activeTab === "tasks",
              attentionCount > 0 ? t.accent || t.working : null,
              (_ev, clickCx) => {
                this.activeTab = "tasks";
                this.selectedProjectId = null;
                this.intakeOpen = false;
                clickCx.notify();
              }
            )
          )
          .child(
            tabBtn(
              "af-tab-projects",
              "Проекты",
              this.projects.length,
              this.activeTab === "projects",
              pausedProjects > 0 ? t.blocked : null,
              (_ev, clickCx) => {
                this.activeTab = "projects";
                this.selectedTaskRef = null;
                this.intakeOpen = false;
                clickCx.notify();
              }
            )
          )
          .child(
            tabBtn(
              "af-tab-costs",
              "Статистика",
              `$${cost}`,
              this.activeTab === "costs",
              null,
              (_ev, clickCx) => {
                this.activeTab = "costs";
                this.selectedTaskRef = null;
                this.selectedProjectId = null;
                this.intakeOpen = false;
                this.reloadCosts(clickCx);
                clickCx.notify();
              }
            )
          )
      );
  }

  renderTasksFilterBar(t) {
    const counts = this.statusCounts || { all: 0, active: 0, queued: 0, attention: 0, problem: 0, done: 0 };

    return v_flex()
      .flex_none()
      .w_full()
      .min_w(0)
      .px(10)
      .py(7)
      .gap(6)
      .border_b_1()
      .border_color(t.border)
      .child(
        h_flex()
          .w_full()
          .min_w(0)
          .flex_wrap()
          .gap(4)
          .children(
            STATUS_BUCKETS.map((b) => {
              const count = Number(counts[b.id] ?? 0);
              const isSelected = this.filterStatusGroup === b.id;
              const col = b.id === "all" ? null : this.bucketColor(t, b.id);
              return this.renderChip(
                t,
                `af-st-${b.id}`,
                `${b.label} ${count}`,
                isSelected,
                (_ev, clickCx) => {
                  this.filterStatusGroup = b.id;
                  this.reloadTasks(clickCx);
                },
                count > 0 ? col : null
              );
            })
          )
          .when(this.archivedDoneCount > 0 || this.includeArchived, (el) =>
            el.child(
              this.renderChip(
                t,
                "af-toggle-archived",
                `Архив ${this.archivedDoneCount}`,
                this.includeArchived,
                (_ev, clickCx) => {
                  this.includeArchived = !this.includeArchived;
                  this.reloadTasks(clickCx);
                },
                null
              )
            )
          )
      )
      .when(Boolean(this.searchInput), (el) =>
        el.child(
          h_flex()
            .w_full()
            .min_w(0)
            .items_center()
            .gap(4)
            .child(
              Input.new(this.searchInput)
                .flex_1()
                .min_w(0)
                .h(28)
                .px(8)
                .rounded(5)
                .border_1()
                .border_color(this.filterQuery.trim() ? t.accent || t.foreground : t.border)
                .bg(t.background)
                .text_size(11.5)
                .text_color(t.foreground)
            )
            .when(Boolean(this.filterQuery.trim()), (row) =>
              row.child(
                this.renderBtn(
                  t,
                  "af-search-clear",
                  "✕",
                  (_ev, clickCx) => {
                    this._searchSeq++;
                    this.filterQuery = "";
                    if (this.searchInput) this.searchInput.set_value("");
                    this.reloadTasks(clickCx);
                  },
                  { compact: true, tooltip: "Очистить поиск" }
                )
              )
            )
        )
      )
      .when(this.projects.length > 0, (el) =>
        el.child(
          h_flex()
            .w_full()
            .min_w(0)
            .flex_wrap()
            .items_center()
            .gap(4)
            .child(
              this.renderChip(t, "af-proj-all", "Все проекты", !this.filterProject, (_ev, clickCx) => {
                this.filterProject = "";
                this.reloadTasks(clickCx);
              })
            )
            .children(
              this.projects.map((p) =>
                this.renderChip(t, `af-proj-${p.id}`, p.id, this.filterProject === p.id, (_ev, clickCx) => {
                  this.filterProject = this.filterProject === p.id ? "" : p.id;
                  this.reloadTasks(clickCx);
                })
              )
            )
        )
      )
      .child(
        h_flex()
          .w_full()
          .min_w(0)
          .flex_wrap()
          .items_center()
          .gap(4)
          .child(div().flex_none().text_size(10).text_color(t.dim).child("Сорт:"))
          .children(
            SORT_OPTIONS.map((opt) =>
              this.renderChip(t, `af-sort-${opt.id}`, opt.label, this.sortBy === opt.id, (_ev, clickCx) => {
                this.sortBy = opt.id;
                this.reloadTasks(clickCx);
              })
            )
          )
      );
  }

  renderTasksFeed(t) {
    const limit = Math.max(10, Number(this.visibleTasksLimit || 25));
    const visibleTasks = this.tasks.slice(0, limit);
    const remaining = Math.max(0, this.tasks.length - visibleTasks.length);
    return v_flex()
      .w_full()
      .min_w(0)
      .gap(8)
      .when(this.tasks.length === 0, (el) =>
        el.child(
          div()
            .w_full()
            .px(8)
            .py(12)
            .rounded(6)
            .bg(t.raised)
            .text_size(11)
            .text_color(t.dim)
            .child("Нет задач по текущему фильтру")
        )
      )
      .children(
        visibleTasks.map((task) => {
          const effStatus = task.effective_status || task.status;
          const isHeld = Boolean(task.held) || effStatus === "held";
          const col = this.statusColor(t, effStatus, task.status_group);
          const badge = this.statusBadgeText(task);
          const totalCost = `$${Number(task.total_cost_usd || 0).toFixed(2)}`;
          const showCost = Number(task.attempts_count || 0) > 0 || Number(task.total_cost_usd || 0) > 0;
          const rel = this.formatRelTime(task.updated_at);
          const attemptsStr =
            task.attempts_count > 1
              ? `v${task.task_version} · ×${task.attempts_count}`
              : task.attempts_count > 0
                ? `v${task.task_version}`
                : "ожидает";
          const boardSrc = this.formatBoardLabel(task);
          const boardNote = task.board_status
            ? boardSrc
              ? `${boardSrc}: ${task.board_status}`
              : `доска: ${task.board_status}`
            : boardSrc;
          const curLabel = STATUS_LABELS[task.simple_status || ""] || STATUS_LABELS[effStatus] || effStatus;
          const lastLabel = task.last_run_status ? (STATUS_LABELS[task.last_run_status] || task.last_run_status) : "";
          const lastNote =
            lastLabel && lastLabel !== curLabel
              ? `посл.: ${lastLabel}`
              : "";
          const wtRaw = String(task.work_type || "").trim().toLowerCase();
          const wtFallback = { bug: "Баг", feature: "Фича", chore: "Задача", task: "Задача", research: "Исследование", needs_info: "Уточнение", manual: "Ручная" }[wtRaw] || "";
          const wtLabel = String(task.work_type_label || wtFallback || "").trim();
          const wtCol = wtRaw === "bug" ? t.working : wtRaw === "feature" ? (t.accent || t.working) : t.muted;
          const metaLine = [task.project_id, attemptsStr, boardNote, lastNote, rel].filter(Boolean).join(" · ");
          const prCount = task.pr_urls ? Object.keys(task.pr_urls).length : 0;
          const msgCount = Number(task.messages_count || 0);
          const qPos = task.queue_position;
          const qPrio = Number(task.queue_priority || 0);
          const prioArrow = qPrio > 0 ? "▲" : qPrio < 0 ? "▼" : "";
          const qPosLabel = qPos !== null && qPos !== undefined ? `#${qPos}${prioArrow}` : "";
          const qPosTip =
            qPos !== null && qPos !== undefined
              ? `Позиция в очереди: #${qPos}${qPrio ? ` (приоритет ${qPrio > 0 ? "+" : ""}${qPrio})` : ""}`
              : "";
          const isDeferred = task.simple_status === "deferred" || effStatus === "deferred";
          const canQueueCtrl = task.status_group === "queued" || isHeld || isDeferred;
          const blockedHint =
            effStatus === "blocked" && Array.isArray(task.blocked_by) && task.blocked_by.length
              ? `Ждёт ${task.blocked_by[0].label || task.blocked_by[0].blocker_key}`
              : "";
          const previewRaw = task.pending_approval
            ? `${task.pending_approval.human_summary || ""}`
            : isHeld && task.hold_reason
              ? `Не брать: ${task.hold_reason}`
              : blockedHint
                ? `${blockedHint}${task.human_summary ? ` · ${this.stripPrBlock(task.human_summary)}` : ""}`
                : this.stripPrBlock(task.human_summary || "");
          const previewBase = previewRaw.replace(/\s+/g, " ").trim();
          const reasonText = String(task.status_reason || "").trim();
          const preview = reasonText
            ? (!previewBase ? reasonText : (previewBase.toLowerCase().startsWith(reasonText.toLowerCase()) ? previewBase : `${reasonText} — ${previewBase}`))
            : previewBase;
          const dsBadge = String(task.delivery_status?.badge || "").trim();
          const dsTone = String(task.delivery_status?.badge_tone || "queued");
          const dsCol =
            dsTone === "done"
              ? t.done
              : dsTone === "problem"
                ? t.blocked
                : dsTone === "attention"
                  ? (t.accent || t.working)
                  : t.muted;
          const cardId = `af-task-${task.project_id}-${task.task_key}`;

          return v_flex()
            .id(cardId)
            .w_full()
            .min_w(0)
            .gap(3)
            .px(8)
            .py(7)
            .rounded(6)
            .bg(t.raised)
            .border_1()
            .border_color(task.pending_approval ? t.accent || t.working : t.border)
            .hover((s) => s.bg(t.hover))
            .cursor_pointer()
            .on_click((_ev, clickCx) => this.openTaskDetail(clickCx, task.project_id, task.task_key))
            .child(
              h_flex()
                .w_full()
                .min_w(0)
                .items_center()
                .gap(5)
                .child(div().size(7).rounded_full().flex_none().bg(col))
                .when(Boolean(qPosLabel), (el) =>
                  el.child(
                    div()
                      .flex_none()
                      .px(4)
                      .py(1)
                      .rounded(4)
                      .bg(t.background)
                      .border_1()
                      .border_color(qPrio > 0 ? t.accent || t.working : t.border)
                      .text_size(9.5)
                      .font_semibold()
                      .text_color(qPrio > 0 ? t.accent || t.working : t.muted)
                      .tooltip(qPosTip)
                      .child(qPosLabel)
                  )
                )
                .when(Boolean(task.live_session), (el) => {
                  const ls = task.live_session;
                  const isPaused = ls?.status === "paused";
                  const lsCol = isPaused ? t.working : t.done;
                  return el.child(
                    div()
                      .flex_none()
                      .px(4)
                      .py(1)
                      .rounded(4)
                      .bg(t.background)
                      .border_1()
                      .border_color(lsCol)
                      .text_size(9.5)
                      .font_semibold()
                      .text_color(lsCol)
                      .tooltip(`Живая сессия исполнителя: ${this.sessionStatusLabel(ls?.status)}`)
                      .child(isPaused ? "⏸ Пауза" : "● Сессия")
                  );
                })
                .child(div().flex_none().text_size(12).font_semibold().text_color(isHeld ? t.muted : t.foreground).child(task.task_key))
                .when(Boolean(wtLabel), (el) =>
                  el.child(
                    div()
                      .flex_none()
                      .px(4)
                      .py(1)
                      .rounded(4)
                      .bg(t.background)
                      .border_1()
                      .border_color(t.border)
                      .text_size(9.5)
                      .font_semibold()
                      .text_color(wtCol)
                      .child(wtLabel)
                  )
                )
                .child(
                  div()
                    .min_w(0)
                    .truncate()
                    .px(5)
                    .py(1)
                    .rounded(4)
                    .bg(t.background)
                    .text_size(10)
                    .font_medium()
                    .text_color(col)
                    .child(badge)
                )
                .when(Boolean(dsBadge), (el) =>
                  el.child(
                    div()
                      .flex_none()
                      .px(4)
                      .py(1)
                      .rounded(4)
                      .bg(t.background)
                      .border_1()
                      .border_color(t.border)
                      .text_size(9.5)
                      .font_semibold()
                      .text_color(dsCol)
                      .child(dsBadge)
                  )
                )
                .child(div().flex_1().min_w(0))
                .when(msgCount > 0, (el) =>
                  el.child(div().flex_none().text_size(9.5).text_color(t.muted).child(`💬${msgCount}`))
                )
                .when(prCount > 0, (el) =>
                  el.child(
                    div()
                      .flex_none()
                      .px(4)
                      .py(1)
                      .rounded(4)
                      .bg(t.background)
                      .text_size(9.5)
                      .text_color(t.accent || t.done)
                      .child(`PR:${prCount}`)
                  )
                )
                .when(showCost, (el) =>
                  el.child(div().flex_none().text_size(10.5).text_color(t.dim).child(totalCost))
                )
            )
            .when(Boolean(task.task_title), (el) => {
              const titleEl = div()
                .w_full()
                .min_w(0)
                .pl(13)
                .truncate()
                .text_size(11.5)
                .text_color(isHeld ? t.muted : t.foreground)
                .child(task.task_title);
              return el.child(task.task_title.length > 48 ? titleEl.tooltip(task.task_title) : titleEl);
            })
            .child(div().w_full().min_w(0).pl(13).truncate().text_size(10).text_color(t.dim).child(metaLine))
            .when(Boolean(preview && preview !== "В работе"), (el) => {
              const prevEl = div()
                .w_full()
                .min_w(0)
                .pl(13)
                .truncate()
                .text_size(10.5)
                .text_color(task.pending_approval ? t.accent || t.working : t.muted)
                .child(preview);
              return el.child(preview.length > 56 ? prevEl.tooltip(preview) : prevEl);
            })
            .when(canQueueCtrl, (el) =>
              el.child(
                h_flex()
                  .w_full()
                  .min_w(0)
                  .pl(13)
                  .pt(2)
                  .flex_wrap()
                  .items_center()
                  .gap(4)
                  .when(!isHeld && !isDeferred, (row) =>
                    row
                      .child(
                        this.renderBtn(
                          t,
                          `${cardId}-qtop`,
                          "⤒",
                          (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "top" }),
                          { compact: true, stopProp: true, tooltip: "Поднять в начало очереди" }
                        )
                      )
                      .child(
                        this.renderBtn(
                          t,
                          `${cardId}-qup`,
                          "↑",
                          (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "up" }),
                          { compact: true, stopProp: true, tooltip: "Подвинуть на позицию выше в очереди" }
                        )
                      )
                      .child(
                        this.renderBtn(
                          t,
                          `${cardId}-qdown`,
                          "↓",
                          (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "down" }),
                          { compact: true, stopProp: true, tooltip: "Опустить на позицию ниже в очереди" }
                        )
                      )
                      .child(
                        this.renderBtn(
                          t,
                          `${cardId}-qclose`,
                          "✕ Закрыть",
                          (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "close" }),
                          { danger: true, compact: true, stopProp: true, tooltip: "Закрыть задачу в Autofixer и перевести в DONE на доске" }
                        )
                      )
                  )
                  .when(isHeld || isDeferred, (row) =>
                    row
                      .child(
                        this.renderBtn(
                          t,
                          `${cardId}-qunhold`,
                          "▶ В очередь",
                          (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "unhold" }),
                          {
                            active: true,
                            compact: true,
                            stopProp: true,
                            tooltip: isHeld
                              ? "Снять блокировку и вернуть задачу в очередь исполнения"
                              : "Перенести задачу из отложенных в очередь исполнения",
                          }
                        )
                      )
                      .child(
                        this.renderBtn(
                          t,
                          `${cardId}-qclose`,
                          "✕ Закрыть",
                          (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "close" }),
                          { danger: true, compact: true, stopProp: true, tooltip: "Закрыть задачу в Autofixer и перевести в DONE на доске" }
                        )
                      )
                  )
              )
            );
        })
      )
      .when(remaining > 0, (el) =>
        el.child(
          h_flex()
            .w_full()
            .justify_center()
            .pt(2)
            .child(
              this.renderBtn(
                t,
                "af-tasks-more",
                `Показать ещё (+${Math.min(25, remaining)}, осталось ${remaining})`,
                (_ev, clickCx) => {
                  this.visibleTasksLimit = limit + 25;
                  clickCx.notify();
                },
                { compact: true }
              )
            )
        )
      );
  }

  renderTaskDetailBar(t) {
    const det = this.taskDetail;
    const task = det?.task;
    const latestRun = det?.latest_run;
    const activeRun =
      this.attemptRunDetail && this.attemptRunDetail.run_id === this.selectedAttemptId
        ? this.attemptRunDetail
        : latestRun;
    const activeRunId = activeRun?.run_id || this.selectedAttemptId || "";

    return h_flex()
      .flex_none()
      .w_full()
      .min_w(0)
      .px(10)
      .py(7)
      .bg(t.background)
      .border_b_1()
      .border_color(t.border)
      .flex_wrap()
      .items_center()
      .gap(5)
      .child(
        this.renderBtn(
          t,
          "af-back-tasks",
          "← К задачам",
          (_ev, clickCx) => {
            this.selectedTaskRef = null;
            this.taskDetail = null;
            this.diffState = null;
            clickCx.notify();
          },
          { compact: true }
        )
      )
      .child(div().flex_1().min_w(0))
      .when(Boolean(task), (el) => {
        const blockers = Array.isArray(task.blocked_by) ? task.blocked_by : [];
        const canUnblock =
          task.status_group === "problem" ||
          (task.effective_status || task.status) === "blocked" ||
          Boolean(det?.quarantined) ||
          blockers.length > 0;
        const liveSess = det?.live_session || task.live_session || null;
        const canPauseSess = Boolean(
          liveSess &&
            liveSess.interactive_supported &&
            (liveSess.status === "running" || liveSess.status === "chatting")
        );
        return el
          .when(Boolean(liveSess), (b) =>
            b.child(
              this.renderBtn(
                t,
                "af-open-live-session",
                liveSess.status === "paused" ? "⏸ Сессия" : "● Сессия",
                (_ev, clickCx) =>
                  this.openLiveSessionView(clickCx, liveSess.run_id, task.project_id, task.task_key, task.task_title || ""),
                {
                  active: true,
                  compact: true,
                  tooltip: "Открыть живую сессию исполнителя задачи",
                }
              )
            )
          )
          .when(canPauseSess, (b) =>
            b.child(
              this.renderBtn(
                t,
                "af-pause-live-session",
                "Пауза",
                (_ev, clickCx) => this.pauseLiveSession(clickCx, liveSess.run_id),
                {
                  danger: true,
                  compact: true,
                  tooltip: "Остановить выполнение без завершения сессии, чтобы пообщаться с исполнителем",
                }
              )
            )
          )
          .when(canUnblock, (b) =>
            b.child(
              this.renderBtn(
                t,
                "af-unblock-task",
                "Разблокировать",
                (_ev, clickCx) =>
                  this.triggerAction(
                    clickCx,
                    `/api/v1/tasks/${encodeURIComponent(task.project_id)}/${encodeURIComponent(task.task_key)}/unblock`
                  ),
                {
                  active: !liveSess,
                  compact: true,
                  tooltip: "Снять карантин и блокеры и вернуть задачу в очередь (TO DO)",
                }
              )
            )
          )
          .child(
            this.renderBtn(
              t,
              "af-open-task-dialog",
              task.messages_count > 0 ? `Диалог (${task.messages_count})` : "Диалог",
              (_ev, clickCx) => this.openTaskDialogModal(clickCx, task.project_id, task.task_key, task.task_title || ""),
              { active: !canUnblock && !liveSess, compact: true, tooltip: "Открыть интерактивный терминал агента и заметки по этой задаче" }
            )
          )
          .child(
            this.renderBtn(
              t,
              "af-sync-task",
              "Синхр.",
              (_ev, clickCx) =>
                this.triggerAction(
                  clickCx,
                  `/api/v1/tasks/${encodeURIComponent(task.project_id)}/${encodeURIComponent(task.task_key)}/sync`
                ),
              { compact: true, tooltip: "Подтянуть актуальный статус задачи с доски трекера" }
            )
          );
      })
      .when(Boolean(task?.ticket_url), (el) => {
        const trName = this.trackerLabel(task.tracker_type);
        return el.child(
          this.renderBtn(
            t,
            "af-open-ticket",
            `${trName || "Тикет"} ↗`,
            (_ev, clickCx) => clickCx.open_url(task.ticket_url),
            {
              compact: true,
              tooltip: `Открыть задачу в ${this.formatBoardLabel(task) || "трекере"}`,
            }
          )
        );
      })
      .when(Boolean(activeRunId), (el) =>
        el.child(
          this.renderBtn(
            t,
            "af-toggle-diff",
            this.diffState?.runId === activeRunId ? "Скрыть Diff" : "Diff",
            (_ev, clickCx) => this.toggleDiff(clickCx, activeRunId),
            {
              compact: true,
              active: this.diffState?.runId === activeRunId,
              tooltip: "Показать или скрыть патч (unified diff) выбранной попытки",
            }
          )
        )
      );
  }

  renderTaskDetail(t) {
    const ref = this.selectedTaskRef;
    const det = this.taskDetail;
    const task = det?.task;
    const latestRun = det?.latest_run;
    const attempts = det?.attempts || [];
    const activeRun =
      this.attemptRunDetail && this.attemptRunDetail.run_id === this.selectedAttemptId
        ? this.attemptRunDetail
        : latestRun;
    const activeRunId = activeRun?.run_id || this.selectedAttemptId || "";
    const events = activeRun?.events || [];
    const ap = det?.pending_approval;
    const quarantined = Boolean(det?.quarantined);
    const prEntries = activeRun?.pr_urls ? Object.entries(activeRun.pr_urls).sort() : [];
    const cleanSummary = activeRun?.human_summary
      ? prEntries.length
        ? this.stripPrBlock(activeRun.human_summary)
        : activeRun.human_summary
      : "";

    return v_flex()
      .w_full()
      .min_w(0)
      .gap(8)
      .when(this.detailLoading && !det, (el) =>
        el.child(div().px(4).text_size(11).text_color(t.dim).child("Загрузка деталей задачи..."))
      )
      .when(Boolean(task), (el) => {
        const effStatus = task.effective_status || task.status;
        const isHeld = Boolean(task.held) || effStatus === "held";
        const isDeferred = task.simple_status === "deferred" || effStatus === "deferred";
        const qPos = task.queue_position;
        const qPrio = Number(task.queue_priority || 0);
        const col = this.statusColor(t, effStatus, task.status_group);
        const queueSummary = isHeld
          ? `Исключена из автозапуска${task.hold_reason ? ` (${task.hold_reason})` : ""}`
          : isDeferred
            ? `Отложено${task.status_reason ? ` (${task.status_reason})` : ""}`
            : qPos !== null && qPos !== undefined
              ? `Позиция #${qPos}${qPrio ? ` · приоритет ${qPrio > 0 ? "+" : ""}${qPrio}` : ""}`
              : qPrio
                ? `Приоритет ${qPrio > 0 ? "+" : ""}${qPrio}`
                : "Обычный порядок";
        const detWtRaw = String(task.work_type || "").trim().toLowerCase();
        const detWtFallback = { bug: "Баг", feature: "Фича", chore: "Задача", task: "Задача", research: "Исследование", needs_info: "Уточнение", manual: "Ручная" }[detWtRaw] || "";
        const detWtLabel = String(task.work_type_label || detWtFallback || "").trim();
        const detWtCol = detWtRaw === "bug" ? t.working : detWtRaw === "feature" ? (t.accent || t.working) : t.muted;
        const detReason = String(task.status_reason || "").trim();
        const detDs = task.delivery_status || null;
        const detDsSteps = detDs
          ? (() => {
              const sv = detDs.stage_verify || {};
              const pr = detDs.pr || {};
              const mg = detDs.merge || {};
              const pm = detDs.post_merge || {};
              const ui = detDs.ui_verify || {};
              const pmExp = Number(pm.expected || 0);
              const pmPass = Number(pm.passed || 0);
              const toneCol = (st) =>
                st === "done" ? t.done : st === "problem" ? t.blocked : st === "attention" ? (t.accent || t.working) : t.muted;
              const steps = [
                {
                  label:
                    sv.status === "passed"
                      ? "Стенд ✓"
                      : sv.status === "failed"
                        ? "Стенд ✗"
                        : sv.status === "deferred"
                          ? "Стенд ⏳"
                          : "Стенд —",
                  col: toneCol(
                    sv.status === "passed"
                      ? "done"
                      : sv.status === "failed"
                        ? "problem"
                        : sv.status === "deferred"
                          ? "attention"
                          : "muted"
                  ),
                },
                {
                  label: pr.status === "merged" ? `PR ✓ (${pr.count || 0})` : pr.status === "open" ? `PR (${pr.count || 0})` : "PR —",
                  col: toneCol(pr.status === "merged" ? "done" : pr.status === "open" ? "attention" : "problem"),
                },
                {
                  label:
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
                                  : "Ждёт мерджа",
                  col: toneCol(
                    mg.status === "auto_merged" || mg.status === "merged"
                      ? "done"
                      : mg.status === "paused" || mg.status === "blocked"
                        ? "problem"
                        : mg.status === "manual" || mg.status === "retrying"
                          ? "attention"
                          : "muted"
                  ),
                },
                {
                  label:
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
                              : "Прод —",
                  col: toneCol(
                    pm.status === "passed"
                      ? "done"
                      : pm.status === "failed"
                        ? "problem"
                        : pm.status === "partial" || pm.status === "pending" || pm.status === "deferred"
                          ? "attention"
                          : "muted"
                  ),
                },
              ];
              if (ui.status && ui.status !== "none") {
                steps.push({
                  label:
                    ui.status === "passed"
                      ? "UI ✓"
                      : ui.status === "failed"
                        ? "UI ✗"
                        : ui.status === "auth_expired"
                          ? "UI 🔑"
                          : ui.status === "deferred" || ui.status === "pending"
                            ? "UI ⏳"
                            : "UI —",
                  col: toneCol(
                    ui.status === "passed"
                      ? "done"
                      : ui.status === "failed"
                        ? "problem"
                        : ui.status === "deferred" || ui.status === "auth_expired" || ui.status === "pending"
                          ? "attention"
                          : "muted"
                  ),
                });
              }
              return steps;
            })()
          : [];
        const detDsNotes = detDs
          ? (() => {
              const out = [];
              if (detDs.stage_verify?.summary) out.push(`Стенд: ${detDs.stage_verify.summary}`);
              if (detDs.merge?.reason && detDs.merge?.status !== "merged" && detDs.merge?.status !== "auto_merged") {
                out.push(`Гейт: ${detDs.merge.reason}`);
              }
              const pm = detDs.post_merge || {};
              const checks = Array.isArray(pm.checks) ? pm.checks : [];
              const byWin = new Map(checks.map((c) => [Number(c.window_min || 0), c]));
              const wins = Array.isArray(pm.windows) && pm.windows.length ? pm.windows : [...byWin.keys()];
              if (pm.status && pm.status !== "none" && wins.length) {
                const parts = wins.map((w) => {
                  const c = byWin.get(Number(w));
                  if (!c) return `+${w}м ⏳`;
                  const mark = c.deferred ? "⏳" : c.ok ? "✓" : "✗";
                  return `+${w}м ${mark}${c.summary ? ` (${c.summary})` : ""}`;
                });
                out.push(`Прод: ${parts.join(" · ")}`);
              }
              const ui = detDs.ui_verify || {};
              if (ui.status && ui.status !== "none") {
                const uiPhase = ui.phase === "staging" ? "стенд" : ui.phase === "prod" ? "прод" : "";
                const shots = Array.isArray(ui.screenshots) && ui.screenshots.length ? ` · 📷 ${ui.screenshots.join(", ")}` : "";
                out.push(`UI${uiPhase ? ` (${uiPhase})` : ""}: ${ui.summary || ui.status}${shots}`);
              }
              const rev = detDs.revert_pr_urls && typeof detDs.revert_pr_urls === "object" ? Object.entries(detDs.revert_pr_urls) : [];
              if (rev.length) {
                out.push(`Откат PR: ${rev.map(([a, u]) => `${a}: ${u}`).join(", ")}`);
              }
              return out;
            })()
          : [];
        return el
          .child(
            v_flex()
              .w_full()
              .min_w(0)
              .gap(5)
              .p(9)
              .rounded(6)
              .bg(t.raised)
              .border_1()
              .border_color(t.border)
              .child(
                h_flex()
                  .w_full()
                  .min_w(0)
                  .items_center()
                  .gap(6)
                  .child(div().size(8).rounded_full().flex_none().bg(col))
                  .when(qPos !== null && qPos !== undefined, (b) =>
                    b.child(
                      div()
                        .flex_none()
                        .px(5)
                        .py(1)
                        .rounded(4)
                        .bg(t.background)
                        .border_1()
                        .border_color(qPrio > 0 ? t.accent || t.working : t.border)
                        .text_size(10)
                        .font_semibold()
                        .text_color(qPrio > 0 ? t.accent || t.working : t.muted)
                        .child(`#${qPos}`)
                    )
                  )
                  .child(div().flex_none().text_size(12.5).font_semibold().child(task.task_key))
                  .when(Boolean(detWtLabel), (b) =>
                    b.child(
                      div()
                        .flex_none()
                        .px(5)
                        .py(1)
                        .rounded(4)
                        .bg(t.background)
                        .border_1()
                        .border_color(t.border)
                        .text_size(10)
                        .font_semibold()
                        .text_color(detWtCol)
                        .child(detWtLabel)
                    )
                  )
                  .child(
                    div()
                      .flex_none()
                      .px(5)
                      .py(1)
                      .rounded(4)
                      .bg(t.background)
                      .text_size(10)
                      .font_medium()
                      .text_color(col)
                      .child(this.statusBadgeText(task))
                  )
                  .child(div().flex_1().min_w(0))
                  .child(div().flex_none().text_size(10.5).text_color(t.dim).child(task.project_id))
              )
              .when(Boolean(task.task_title), (b) =>
                b.child(
                  div()
                    .w_full()
                    .min_w(0)
                    .whitespace_normal()
                    .text_size(12)
                    .font_medium()
                    .text_color(t.foreground)
                    .child(task.task_title)
                )
              )
              .when(Boolean(detReason), (b) =>
                b.child(
                  div()
                    .w_full()
                    .min_w(0)
                    .px(6)
                    .py(3)
                    .rounded(4)
                    .bg(t.background)
                    .border_1()
                    .border_color(t.border)
                    .whitespace_normal()
                    .text_size(10.5)
                    .text_color(t.foreground)
                    .child(`Причина: ${detReason}`)
                )
              )
              .when(detDsSteps.length > 0, (b) =>
                b.child(
                  v_flex()
                    .w_full()
                    .min_w(0)
                    .gap(4)
                    .px(6)
                    .py(5)
                    .rounded(4)
                    .bg(t.background)
                    .border_1()
                    .border_color(t.border)
                    .child(
                      h_flex()
                        .w_full()
                        .flex_wrap()
                        .items_center()
                        .gap(4)
                        .children(
                          detDsSteps.flatMap((st, idx) => {
                            const chip = div()
                              .flex_none()
                              .px(5)
                              .py(1)
                              .rounded(4)
                              .bg(t.raised)
                              .border_1()
                              .border_color(t.border)
                              .text_size(9.5)
                              .font_semibold()
                              .text_color(st.col)
                              .child(st.label);
                            return idx > 0
                              ? [div().flex_none().text_size(9.5).text_color(t.dim).child("→"), chip]
                              : [chip];
                          })
                        )
                    )
                    .children(
                      detDsNotes.map((line) =>
                        div()
                          .w_full()
                          .min_w(0)
                          .whitespace_normal()
                          .text_size(10)
                          .text_color(t.muted)
                          .child(line)
                      )
                    )
                )
              )
              .when(Array.isArray(task.blocked_by) && task.blocked_by.length > 0, (b) =>
                b.child(
                  div()
                    .w_full()
                    .min_w(0)
                    .whitespace_normal()
                    .text_size(10.5)
                    .text_color(t.accent || t.working)
                    .child(
                      `Ждёт блокер: ${task.blocked_by.map((d) => `${d.label || d.blocker_key}${d.reason ? ` (${d.reason})` : ""}`).join(", ")}`
                    )
                )
              )
              .child(
                div()
                  .w_full()
                  .min_w(0)
                  .whitespace_normal()
                  .text_size(10.5)
                  .text_color(t.dim)
                  .child(
                    `Доска: ${[this.formatBoardLabel(task), task.board_status].filter(Boolean).join(" · ") || "-"} · Посл. попытка: ${STATUS_LABELS[task.last_run_status] || task.last_run_status || "-"} · Попыток: ${task.attempts_count} · Всего: $${Number(task.total_cost_usd || 0).toFixed(3)} (${this.formatTokens(task.total_tokens)} tok)${Number(task.total_duration_seconds || 0) > 0 ? ` · Время: ${this.formatDuration(task.total_duration_seconds)}` : ""}`
                  )
              )
              .when(Boolean(activeRun?.branch), (b) =>
                b.child(
                  div()
                    .w_full()
                    .min_w(0)
                    .truncate()
                    .text_size(10.5)
                    .text_color(t.muted)
                    .tooltip(activeRun.branch)
                    .child(`Ветка: ${activeRun.branch}`)
                )
              )
          )
          .when(task.status_group !== "done", (b) =>
            b.child(
              v_flex()
                .w_full()
                .min_w(0)
                .gap(6)
                .p(8)
                .rounded(6)
                .bg(t.raised)
                .border_1()
                .border_color(isHeld ? t.blocked : t.border)
                .child(
                  h_flex()
                    .w_full()
                    .min_w(0)
                    .items_center()
                    .gap(6)
                    .child(div().flex_none().text_size(10.5).font_medium().text_color(t.dim).child("Очередь:"))
                    .child(
                      div()
                        .flex_1()
                        .min_w(0)
                        .truncate()
                        .text_size(10.5)
                        .font_medium()
                        .text_color(isHeld ? t.blocked : t.foreground)
                        .tooltip(queueSummary)
                        .child(queueSummary)
                    )
                )
                .child(
                  h_flex()
                    .w_full()
                    .min_w(0)
                    .flex_wrap()
                    .gap(4)
                    .when(!isHeld && !isDeferred, (row) =>
                      row
                        .child(
                          this.renderBtn(
                            t,
                            "af-det-qtop",
                            "⤒ В начало",
                            (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "top" }),
                            { compact: true, tooltip: "Поставить задачу первой в очереди" }
                          )
                        )
                        .child(
                          this.renderBtn(
                            t,
                            "af-det-qup",
                            "↑ Выше",
                            (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "up" }),
                            { compact: true, tooltip: "Подвинуть на одну позицию выше в очереди" }
                          )
                        )
                        .child(
                          this.renderBtn(
                            t,
                            "af-det-qdown",
                            "↓ Ниже",
                            (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "down" }),
                            { compact: true, tooltip: "Опустить на одну позицию ниже в очереди" }
                          )
                        )
                        .child(
                          this.renderBtn(
                            t,
                            "af-det-qbottom",
                            "⤓ В конец",
                            (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "bottom" }),
                            { compact: true, tooltip: "Поставить задачу последней в очереди" }
                          )
                        )
                        .when(qPrio !== 0, (r) =>
                          r.child(
                            this.renderBtn(
                              t,
                              "af-det-qreset",
                              "Сброс",
                              (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "reset" }),
                              { compact: true, tooltip: "Сбросить ручной приоритет к обычному порядку" }
                            )
                          )
                        )
                        .child(
                          this.renderBtn(
                            t,
                            "af-det-qclose",
                            "✕ Закрыть",
                            (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "close" }),
                            { danger: true, compact: true, tooltip: "Закрыть задачу в Autofixer и перевести в DONE на доске" }
                          )
                        )
                    )
                    .when(isHeld || isDeferred, (row) =>
                      row
                        .child(
                          this.renderBtn(
                            t,
                            "af-det-qunhold",
                            "▶ Вернуть в очередь",
                            (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "unhold" }),
                            {
                              active: true,
                              compact: true,
                              tooltip: isHeld
                                ? "Разрешить Autofixer снова брать эту задачу в работу"
                                : "Перенести задачу из отложенных в очередь исполнения",
                            }
                          )
                        )
                        .child(
                          this.renderBtn(
                            t,
                            "af-det-qclose",
                            "✕ Закрыть",
                            (_ev, clickCx) => this.setTaskQueue(clickCx, task.project_id, task.task_key, { action: "close" }),
                            { danger: true, compact: true, tooltip: "Закрыть задачу в Autofixer и перевести в DONE на доске" }
                          )
                        )
                    )
                )
            )
          )
          .when(quarantined, (b) =>
            b.child(
              h_flex()
                .w_full()
                .min_w(0)
                .items_center()
                .gap(6)
                .p(8)
                .rounded(6)
                .bg(t.raised)
                .border_1()
                .border_color(t.blocked)
                .child(div().flex_1().min_w(0).text_size(11).text_color(t.blocked).child("Задача в карантине"))
                .child(
                  this.renderBtn(
                    t,
                    "af-release-q",
                    "Снять карантин",
                    (_ev, clickCx) =>
                      this.triggerAction(
                        clickCx,
                        `/api/v1/quarantine/${encodeURIComponent(ref.project_id)}/${encodeURIComponent(ref.task_key)}/release`
                      ),
                    { compact: true, tooltip: "Разрешить Autofixer снова брать эту задачу в работу" }
                  )
                )
            )
          )
          .when(Boolean(ap), (b) =>
            b.child(
              v_flex()
                .w_full()
                .min_w(0)
                .gap(6)
                .p(9)
                .rounded(6)
                .bg(t.raised)
                .border_1()
                .border_color(t.accent || t.working)
                .child(
                  div()
                    .w_full()
                    .min_w(0)
                    .text_size(11.5)
                    .font_semibold()
                    .text_color(t.accent || t.working)
                    .child(`Требуется одобрение: ${ap.kind}`)
                )
                .when(Boolean(ap.human_summary), (c) =>
                  c.child(div().w_full().min_w(0).whitespace_normal().text_size(11).text_color(t.foreground).child(ap.human_summary))
                )
                .child(
                  h_flex()
                    .w_full()
                    .gap(6)
                    .justify_end()
                    .child(
                      this.renderBtn(
                        t,
                        `ap-ok-${ap.approval_id}`,
                        "Approve",
                        (_ev, clickCx) => this.triggerAction(clickCx, `/api/v1/approvals/${ap.approval_id}/approve`),
                        { compact: true, tooltip: "Одобрить план / шаг и продолжить выполнение задачи" }
                      )
                    )
                    .child(
                      this.renderBtn(
                        t,
                        `ap-no-${ap.approval_id}`,
                        "Reject",
                        (_ev, clickCx) => this.triggerAction(clickCx, `/api/v1/approvals/${ap.approval_id}/reject`),
                        { danger: true, compact: true, tooltip: "Отклонить запрос на одобрение" }
                      )
                    )
                )
            )
          )
          .when(Boolean(cleanSummary), (b) =>
            b.child(
              v_flex()
                .w_full()
                .min_w(0)
                .gap(3)
                .p(8)
                .rounded(6)
                .bg(t.raised)
                .child(div().text_size(10).font_medium().text_color(t.dim).child("Итог"))
                .child(div().w_full().min_w(0).whitespace_normal().text_size(11).text_color(t.foreground).child(cleanSummary))
            )
          )
          .when(prEntries.length > 0, (b) => {
            const ms = this._mergeState[activeRunId];
            const pre = ms?.preflight;
            const orderTxt = pre && Array.isArray(pre.order) ? pre.order.join(" -> ") : "";
            const blockers = pre && Array.isArray(pre.blockers) ? pre.blockers : [];
            return b.child(
              v_flex()
                .w_full()
                .min_w(0)
                .gap(5)
                .p(8)
                .rounded(6)
                .bg(t.raised)
                .border_1()
                .border_color(t.border)
                .child(div().text_size(10).font_medium().text_color(t.dim).child(`Pull Requests (${prEntries.length})`))
                .children(
                  prEntries.map(([alias, rawUrl]) => {
                    const url = String(rawUrl || "");
                    const key = `${activeRunId}:${alias}`;
                    const copied = this._copiedKey === key;
                    return h_flex()
                      .w_full()
                      .min_w(0)
                      .items_center()
                      .gap(6)
                      .child(
                        div()
                          .id(`af-pr-open-${key}`)
                          .flex_1()
                          .min_w(0)
                          .px(6)
                          .py(3)
                          .rounded(4)
                          .bg(t.background)
                          .border_1()
                          .border_color(t.border)
                          .truncate()
                          .text_size(10.5)
                          .text_color(t.accent || t.working)
                          .hover((s) => s.bg(t.hover).border_color(t.accent || t.working))
                          .cursor_pointer()
                          .tooltip(`Open: ${url}`)
                          .on_click((_ev, clickCx) => {
                            if (url.startsWith("https://") || url.startsWith("http://")) clickCx.open_url(url);
                          })
                          .child(`PR ${alias} ↗`)
                      )
                      .child(
                        div()
                          .id(`af-pr-copy-${key}`)
                          .flex_none()
                          .px(6)
                          .py(3)
                          .rounded(4)
                          .bg(t.background)
                          .border_1()
                          .border_color(copied ? t.done : t.border)
                          .text_size(10)
                          .text_color(copied ? t.done : t.muted)
                          .hover((s) => s.bg(t.hover))
                          .cursor_pointer()
                          .tooltip(`Copy: ${url}`)
                          .on_click((_ev, clickCx) => {
                            clickCx.write_to_clipboard(url);
                            this._copiedKey = key;
                            clickCx.notify();
                          })
                          .child(copied ? "Copied" : "Copy")
                      );
                  })
                )
                .when(activeRun?.status === "published", (m) => {
                  if (!ms) {
                    return m.child(
                      h_flex()
                        .w_full()
                        .pt(2)
                        .gap(6)
                        .child(
                          this.renderBtn(
                            t,
                            `af-merge-ask-${activeRunId}`,
                            "Merge PRs",
                            (_ev, clickCx) => this.requestMergePreflight(clickCx, activeRunId),
                            { compact: true, tooltip: "Запустить проверку конфликтов и готовности PR перед мёржем" }
                          )
                        )
                    );
                  }
                  return m.child(
                    v_flex()
                      .w_full()
                      .min_w(0)
                      .pt(3)
                      .gap(4)
                      .when(Boolean(ms.loading), (x) =>
                        x.child(div().text_size(10.5).text_color(t.working).child("Проверка конфликтов и статуса PR..."))
                      )
                      .when(Boolean(!ms.loading && orderTxt), (x) =>
                        x.child(div().whitespace_normal().text_size(10.5).text_color(t.foreground).child(`Порядок мёржа: ${orderTxt}`))
                      )
                      .when(Boolean(!ms.loading && (ms.error || blockers.length)), (x) =>
                        x.child(div().whitespace_normal().text_size(10.5).text_color(t.blocked).child(ms.error || blockers.join("; ")))
                      )
                      .when(Boolean(!ms.loading), (x) =>
                        x.child(
                          h_flex()
                            .gap(6)
                            .when(Boolean(pre && pre.ready), (row) =>
                              row.child(
                                this.renderBtn(
                                  t,
                                  `af-merge-confirm-${activeRunId}`,
                                  "Confirm Merge",
                                  (_ev, clickCx) => this.confirmMerge(clickCx, activeRunId),
                                  { danger: true, compact: true, tooltip: "Подтвердить и влить все PR в указанном порядке" }
                                )
                              )
                            )
                            .child(
                              this.renderBtn(
                                t,
                                `af-merge-cancel-${activeRunId}`,
                                "Cancel",
                                (_ev, clickCx) => {
                                  delete this._mergeState[activeRunId];
                                  clickCx.notify();
                                },
                                { compact: true }
                              )
                            )
                        )
                      )
                  );
                })
            );
          })
          .when(Boolean(this.diffState && this.diffState.runId === activeRunId), (b) => {
            const ds = this.diffState;
            const snippet = ds.diff
              ? ds.diff.length > 8000
                ? ds.diff.slice(0, 8000) + "\n... (diff truncated; use Copy)"
                : ds.diff
              : "(no diff recorded)";
            return b.child(
              v_flex()
                .w_full()
                .min_w(0)
                .gap(5)
                .p(8)
                .rounded(6)
                .bg(t.raised)
                .border_1()
                .border_color(t.border)
                .child(
                  h_flex()
                    .w_full()
                    .items_center()
                    .gap(6)
                    .child(div().text_size(10.5).font_medium().text_color(t.dim).child("Unified Diff"))
                    .child(div().flex_1().min_w(0))
                    .when(Boolean(ds.diff), (row) =>
                      row.child(
                        this.renderBtn(
                          t,
                          "af-copy-diff",
                          this._copiedKey === `diff:${activeRunId}` ? "Copied" : "Copy Diff",
                          (_ev, clickCx) => {
                            clickCx.write_to_clipboard(ds.diff);
                            this._copiedKey = `diff:${activeRunId}`;
                            clickCx.notify();
                          },
                          { compact: true }
                        )
                      )
                    )
                )
                .child(
                  div()
                    .w_full()
                    .min_w(0)
                    .p(6)
                    .rounded(4)
                    .bg(t.background)
                    .whitespace_normal()
                    .text_size(10)
                    .text_color(ds.error ? t.blocked : t.muted)
                    .child(ds.loading ? "Загрузка diff..." : ds.error || snippet)
                )
            );
          })
          .child(
            v_flex()
              .w_full()
              .min_w(0)
              .gap(4)
              .child(div().text_size(10.5).font_medium().text_color(t.dim).child(`Этапы прогона (${events.length})`))
              .when(events.length === 0, (x) =>
                x.child(
                  div()
                    .px(2)
                    .text_size(10.5)
                    .text_color(t.dim)
                    .child(attempts.length === 0 ? "Попыток ещё не было — задача ожидает в очереди" : "Событий пока нет")
                )
              )
              .children(
                events
                  .slice()
                  .reverse()
                  .map((ev) => {
                    const evCol = this.statusColor(t, ev.state);
                    const timeStr = (ev.occurred_at || "").slice(11, 19);
                    const details = ev.details || {};
                    const model = details.model ? ` · ${details.model}` : "";
                    const detailNote = String(details.summary || details.cause || details.reason || details.error || "").trim();
                    return v_flex()
                      .w_full()
                      .min_w(0)
                      .gap(2)
                      .px(8)
                      .py(5)
                      .rounded(5)
                      .bg(t.raised)
                      .child(
                        h_flex()
                          .w_full()
                          .min_w(0)
                          .items_center()
                          .gap(6)
                          .child(div().size(6).rounded_full().flex_none().bg(evCol))
                          .child(div().flex_none().text_size(10).text_color(t.dim).child(timeStr))
                          .child(
                            div()
                              .flex_1()
                              .min_w(0)
                              .truncate()
                              .text_size(10.5)
                              .font_medium()
                              .text_color(t.foreground)
                              .child(`${ev.stage}:${ev.state}${model}`)
                          )
                      )
                      .when(Boolean(detailNote), (x) =>
                        x.child(div().w_full().min_w(0).pl(12).whitespace_normal().text_size(10).text_color(t.muted).child(detailNote.slice(0, 220)))
                      );
                  })
              )
          )
          .when(attempts.length > 0, (b) =>
            b.child(
              v_flex()
                .w_full()
                .min_w(0)
                .gap(4)
                .child(div().text_size(10.5).font_medium().text_color(t.dim).child(`История попыток (${attempts.length})`))
                .children(
                  attempts.slice(0, 12).map((att) => {
                    const isCur = att.run_id === activeRunId;
                    const aCol = this.statusColor(t, att.status);
                    return h_flex()
                      .id(`af-att-${att.run_id}`)
                      .w_full()
                      .min_w(0)
                      .items_center()
                      .gap(6)
                      .px(8)
                      .py(5)
                      .rounded(5)
                      .bg(isCur ? t.selected : t.raised)
                      .border_1()
                      .border_color(isCur ? t.accent || t.foreground : t.border)
                      .hover((s) => s.bg(t.hover))
                      .cursor_pointer()
                      .on_click((_ev, clickCx) => this.selectAttempt(clickCx, att.run_id))
                      .child(div().size(6).rounded_full().flex_none().bg(aCol))
                      .child(div().flex_none().text_size(10.5).font_medium().child(`v${att.task_version}`))
                      .child(div().flex_1().min_w(0).truncate().text_size(10.5).text_color(aCol).child(STATUS_LABELS[att.status] || att.status))
                      .when(Number(att.duration_seconds || 0) > 0, (r) =>
                        r.child(div().flex_none().text_size(10).text_color(t.muted).child(this.formatDuration(att.duration_seconds)))
                      )
                      .child(div().flex_none().text_size(10).text_color(t.dim).child(`$${Number(att.cost_usd || 0).toFixed(2)}`))
                      .child(div().flex_none().text_size(10).text_color(t.dim).child(this.formatRelTime(att.updated_at)));
                  })
                )
            )
          );
      });
  }

  renderProjectsList(t) {
    return v_flex()
      .w_full()
      .min_w(0)
      .gap(6)
      .when(this.projects.length === 0, (el) =>
        el.child(div().px(4).text_size(11).text_color(t.dim).child("Нет настроенных проектов"))
      )
      .children(
        this.projects.map((p) => {
          const repos = Object.keys(p.repos || {});
          const usedCost = Number(p.usage?.daily_cost_usd ?? 0).toFixed(2);
          const limCost = Number(p.budgets?.daily_cost_usd ?? 0).toFixed(0);
          const usedTok = this.formatTokens(p.usage?.daily_tokens ?? 0);
          const limTok = this.formatTokens(p.budgets?.daily_tokens ?? 0);
          const activeRuns = Number(p.usage?.active_runs ?? 0);
          const poll = p.last_poll;
          const pollStr = poll ? `Опрос: ${this.formatRelTime(poll.occurred_at)} · очередь: ${poll.pending}` : "Опроса ещё не было";

          return v_flex()
            .id(`af-proj-card-${p.id}`)
            .w_full()
            .min_w(0)
            .gap(4)
            .px(8)
            .py(7)
            .rounded(6)
            .bg(t.raised)
            .border_1()
            .border_color(p.paused ? t.blocked : t.border)
            .hover((s) => s.bg(t.hover))
            .cursor_pointer()
            .on_click((_ev, clickCx) => this.openProjectDetail(clickCx, p.id))
            .child(
              h_flex()
                .w_full()
                .min_w(0)
                .items_center()
                .gap(5)
                .child(div().size(7).rounded_full().flex_none().bg(p.paused ? t.blocked : t.done))
                .child(div().flex_1().min_w(0).truncate().text_size(12).font_semibold().tooltip(p.id).child(p.id))
                .when(p.auto_merge === "all" || p.auto_merge === "safe", (el) =>
                  el.child(
                    div()
                      .flex_none()
                      .px(4)
                      .py(1)
                      .rounded(4)
                      .bg(t.background)
                      .text_size(9)
                      .text_color(p.autonomy?.auto_merge_paused ? t.blocked : t.done)
                      .child(
                        p.autonomy?.auto_merge_paused
                          ? "⏸ авто-мердж"
                          : p.auto_merge === "safe"
                            ? "авто-мердж (safe)"
                            : "авто-мердж"
                      )
                  )
                )
                .when((p.autonomy?.post_merge_stats?.total || 0) > 0, (el) =>
                  el.child(
                    div()
                      .flex_none()
                      .px(4)
                      .py(1)
                      .rounded(4)
                      .bg(t.background)
                      .text_size(9)
                      .text_color((p.autonomy?.post_merge_stats?.failed || 0) > 0 ? t.attention : t.done)
                      .child(`прод ✓${p.autonomy.post_merge_stats.passed}/✗${p.autonomy.post_merge_stats.failed}`)
                  )
                )
                .when(Boolean(p.limits_overridden), (el) =>
                  el.child(div().flex_none().px(4).py(1).rounded(4).bg(t.background).text_size(9).text_color(t.working).child("custom"))
                )
                .child(
                  this.renderBtn(t, `af-p-lim-${p.id}`, "Лимиты", () => this.openLimitsModal(p.id), {
                    compact: true,
                    stopProp: true,
                    tooltip: "Настроить дневные лимиты бюджета, токенов и параллельности для проекта",
                  })
                )
                .child(
                  this.renderBtn(
                    t,
                    `af-p-toggle-${p.id}`,
                    p.paused ? "Resume" : "Pause",
                    (_ev, clickCx) =>
                      this.triggerAction(
                        clickCx,
                        p.paused ? "/api/v1/control/resume" : "/api/v1/control/pause",
                        { project_id: p.id, reason: "herdr" }
                      ),
                    {
                      danger: !p.paused,
                      compact: true,
                      stopProp: true,
                      tooltip: p.paused ? "Возобновить обработку задач этого проекта" : "Поставить проект на паузу",
                    }
                  )
                )
            )
            .child(
              div()
                .w_full()
                .min_w(0)
                .pl(12)
                .truncate()
                .text_size(10.5)
                .text_color(t.muted)
                .child(`Бюджет: $${usedCost}/$${limCost} · ${usedTok}/${limTok} tok · репо: ${repos.length}`)
            )
            .child(
              div()
                .w_full()
                .min_w(0)
                .pl(12)
                .truncate()
                .text_size(10)
                .text_color(t.dim)
                .child(`${pollStr}${activeRuns > 0 ? ` · активно: ${activeRuns}` : ""}${p.sprint_enabled ? " · спринт" : ""}`)
            )
            .when(Array.isArray(p.services) && p.services.length > 0, (el) =>
              el.child(
                h_flex()
                  .w_full()
                  .min_w(0)
                  .pl(12)
                  .flex_wrap()
                  .gap(4)
                  .children(
                    p.services.map((svc, idx) =>
                      this.renderServicePill(t, `af-psvc-${p.id}-${idx}`, svc)
                    )
                  )
              )
            );
        })
      );
  }

  renderProjectDetail(t) {
    const pid = this.selectedProjectId;
    const p = this.projectDetail || this.projects.find((x) => x.id === pid);
    const repos = p ? Object.entries(p.repos || {}).sort() : [];
    const poll = p?.last_poll;
    const sp = this.sprintState && this.sprintState.projectId === pid ? this.sprintState : null;
    const spItem = sp?.data?.items?.[0] || null;
    const events = p?.recent_events || [];

    return v_flex()
      .w_full()
      .min_w(0)
      .gap(8)
      .child(
        h_flex()
          .w_full()
          .min_w(0)
          .flex_wrap()
          .items_center()
          .gap(5)
          .child(
            this.renderBtn(
              t,
              "af-back-projects",
              "← К проектам",
              (_ev, clickCx) => {
                this.selectedProjectId = null;
                this.projectDetail = null;
                this.sprintState = null;
                clickCx.notify();
              },
              { compact: true }
            )
          )
          .child(div().flex_1().min_w(0))
          .when(Boolean(p), (el) =>
            el
              .child(
                this.renderBtn(t, `af-pdet-lim-${p.id}`, "Лимиты", () => this.openLimitsModal(p.id), {
                  compact: true,
                  tooltip: "Настроить дневные лимиты бюджета, токенов и параллельности для проекта",
                })
              )
              .child(
                this.renderBtn(
                  t,
                  `af-pdet-dlg-${p.id}`,
                  p.messages_count > 0 ? `Диалог (${p.messages_count})` : "Диалог",
                  (_ev, clickCx) => this.openProjectDialogModal(clickCx, p.id),
                  { active: true, compact: true, tooltip: "Открыть интерактивный терминал агента и заметки по проекту" }
                )
              )
              .child(
                this.renderBtn(
                  t,
                  `af-pdet-toggle-${p.id}`,
                  p.paused ? "Resume" : "Pause",
                  (_ev, clickCx) =>
                    this.triggerAction(
                      clickCx,
                      p.paused ? "/api/v1/control/resume" : "/api/v1/control/pause",
                      { project_id: p.id, reason: "herdr" }
                    ),
                  {
                    danger: !p.paused,
                    compact: true,
                    tooltip: p.paused ? "Возобновить обработку задач этого проекта" : "Поставить проект на паузу",
                  }
                )
              )
          )
      )
      .when(!p, (el) => el.child(div().px(4).text_size(11).text_color(t.dim).child("Загрузка проекта...")))
      .when(Boolean(p), (el) => {
        const usedCost = Number(p.usage?.daily_cost_usd ?? 0).toFixed(3);
        const limCost = Number(p.budgets?.daily_cost_usd ?? 0).toFixed(2);
        const usedTok = this.formatTokens(p.usage?.daily_tokens ?? 0);
        const limTok = this.formatTokens(p.budgets?.daily_tokens ?? 0);
        const taskLimTok = this.formatTokens(p.budgets?.max_tokens_per_task ?? 0);
        const taskLimCost = Number(p.budgets?.max_cost_usd_per_task ?? 0).toFixed(2);

        return el
          .child(
            v_flex()
              .w_full()
              .min_w(0)
              .gap(4)
              .p(9)
              .rounded(6)
              .bg(t.raised)
              .border_1()
              .border_color(p.paused ? t.blocked : t.border)
              .child(
                h_flex()
                  .w_full()
                  .min_w(0)
                  .items_center()
                  .gap(6)
                  .child(div().size(8).rounded_full().flex_none().bg(p.paused ? t.blocked : t.done))
                  .child(div().flex_1().min_w(0).truncate().text_size(12.5).font_semibold().child(p.id))
                  .when(p.auto_merge === "all" || p.auto_merge === "safe", (b) =>
                    b.child(
                      div()
                        .flex_none()
                        .px(5)
                        .py(1)
                        .rounded(4)
                        .bg(t.background)
                        .text_size(9.5)
                        .text_color(p.autonomy?.auto_merge_paused ? t.blocked : t.done)
                        .child(
                          p.autonomy?.auto_merge_paused
                            ? "⏸ авто-мердж на паузе"
                            : p.auto_merge === "safe"
                              ? "авто-мердж (safe)"
                              : "авто-мердж"
                        )
                    )
                  )
                  .when((p.autonomy?.post_merge_stats?.total || 0) > 0, (b) =>
                    b.child(
                      div()
                        .flex_none()
                        .px(5)
                        .py(1)
                        .rounded(4)
                        .bg(t.background)
                        .text_size(9.5)
                        .text_color((p.autonomy?.post_merge_stats?.failed || 0) > 0 ? t.attention : t.done)
                        .child(`Прод: ✓${p.autonomy.post_merge_stats.passed} / ✗${p.autonomy.post_merge_stats.failed}`)
                    )
                  )
                  .when(Boolean(p.limits_overridden), (b) =>
                    b.child(div().flex_none().px(5).py(1).rounded(4).bg(t.background).text_size(9.5).text_color(t.working).child("лимиты изменены"))
                  )
                  .child(div().flex_none().text_size(10.5).font_medium().text_color(p.paused ? t.blocked : t.done).child(p.paused ? "paused" : "active"))
              )
              .when(Boolean(p.autonomy?.auto_merge_paused), (b) =>
                b.child(
                  h_flex()
                    .w_full()
                    .min_w(0)
                    .items_center()
                    .gap(6)
                    .child(
                      div()
                        .flex_1()
                        .min_w(0)
                        .whitespace_normal()
                        .text_size(10)
                        .text_color(t.blocked)
                        .child(`Пауза авто-мерджа: ${p.autonomy.auto_merge_pause_reason || "сбой пост-проверки прода"}`)
                    )
                    .child(
                      this.renderBtn(
                        t,
                        `af-p-resume-am-${p.id}`,
                        "Возобновить авто-мердж",
                        (_ev, clickCx) =>
                          this.triggerAction(
                            clickCx,
                            `/api/v1/projects/${encodeURIComponent(p.id)}/autonomy/resume-auto-merge`,
                            {}
                          ),
                        { compact: true, primary: true }
                      )
                    )
                )
              )
              .child(
                div()
                  .w_full()
                  .min_w(0)
                  .whitespace_normal()
                  .text_size(10.5)
                  .text_color(t.dim)
                  .child(
                    `Режим: ${p.mode} · Трекер: ${p.tracker?.type || "-"} (${p.tracker?.board_id || "-"}) · Слоты: ${p.usage?.active_runs ?? 0}/${p.max_concurrency ?? 1}`
                  )
              )
              .child(
                div()
                  .w_full()
                  .min_w(0)
                  .whitespace_normal()
                  .text_size(11)
                  .text_color(t.foreground)
                  .child(`Дневной бюджет: $${usedCost} / $${limCost} · На задачу: $${taskLimCost}`)
              )
              .child(
                div()
                  .w_full()
                  .min_w(0)
                  .whitespace_normal()
                  .text_size(10.5)
                  .text_color(t.muted)
                  .child(`Токены за день: ${usedTok} / ${limTok} · На задачу: ${taskLimTok}`)
              )
              .when(Array.isArray(this.modelsData?.tiers) && this.modelsData.tiers.length > 0, (b) => {
                const tiers = this.modelsData.tiers;
                const eff = this.modelsData.projects?.[p.id] || p.models || {};
                const curWorker = String(eff.worker || "");
                const hasOv = Boolean(eff.override && Object.keys(eff.override).length);
                return b.child(
                  v_flex()
                    .w_full()
                    .min_w(0)
                    .gap(4)
                    .pt(4)
                    .child(
                      div()
                        .text_size(10.5)
                        .text_color(t.dim)
                        .child(`Модели: worker=${curWorker || "-"} · reviewer=${eff.reviewer || "-"}`)
                    )
                    .child(
                      h_flex()
                        .w_full()
                        .flex_wrap()
                        .gap(4)
                        .children(
                          tiers.slice(0, 8).map((tr) =>
                            this.renderBtn(
                              t,
                              `af-pm-${p.id}-${tr.name}`,
                              tr.name,
                              (_ev, clickCx) =>
                                this.triggerAction(
                                  clickCx,
                                  `/api/v1/projects/${encodeURIComponent(p.id)}/models`,
                                  { worker: tr.name }
                                ),
                              {
                                primary: curWorker === tr.name,
                                compact: true,
                                tooltip: `Назначить worker=${tr.name} (${tr.model}) для ${p.id}`,
                              }
                            )
                          )
                        )
                        .when(hasOv, (r) =>
                          r.child(
                            this.renderBtn(
                              t,
                              `af-pm-reset-${p.id}`,
                              "Сброс",
                              (_ev, clickCx) =>
                                this.triggerAction(
                                  clickCx,
                                  `/api/v1/projects/${encodeURIComponent(p.id)}/models`,
                                  { reset: true }
                                ),
                              { compact: true, tooltip: "Сбросить переопределение модели проекта" }
                            )
                          )
                        )
                    )
                );
              })
          )
          .when(Array.isArray(p.services) && p.services.length > 0, (b) =>
            b.child(
              v_flex()
                .w_full()
                .min_w(0)
                .gap(4)
                .p(8)
                .rounded(6)
                .bg(t.raised)
                .border_1()
                .border_color(p.services.some((s) => ["auth_error", "unreachable", "error"].includes(s.status)) ? t.blocked : t.border)
                .child(
                  h_flex()
                    .w_full()
                    .items_center()
                    .gap(6)
                    .child(div().text_size(10.5).font_medium().text_color(t.dim).child(`Связанные сервисы (${p.services.length})`))
                    .child(div().flex_1().min_w(0))
                    .child(
                      this.renderBtn(
                        t,
                        `af-pdet-svc-check-${p.id}`,
                        "Проверить",
                        (_ev, clickCx) => this.triggerAction(clickCx, "/api/v1/services/check", { project_id: p.id }),
                        { compact: true, tooltip: "Проверить доступность сервисов этого проекта прямо сейчас" }
                      )
                    )
                )
                .children(
                  p.services.map((svc, idx) => {
                    const col = this.serviceColor(t, svc.status);
                    const lbl = this.serviceStatusLabel(svc.status);
                    const meta = [svc.kind, svc.detail, svc.latency_ms ? `${svc.latency_ms}ms` : ""].filter(Boolean).join(" · ");
                    return h_flex()
                      .id(`af-pdet-svc-${idx}`)
                      .w_full()
                      .min_w(0)
                      .items_center()
                      .gap(6)
                      .px(7)
                      .py(4)
                      .rounded(5)
                      .bg(t.background)
                      .tooltip(this.serviceTooltip(svc))
                      .child(div().size(7).rounded_full().flex_none().bg(col))
                      .child(div().flex_none().text_size(11).font_medium().text_color(t.foreground).child(svc.name))
                      .child(div().flex_1().min_w(0).truncate().text_size(10).text_color(t.dim).child(meta))
                      .child(div().flex_none().text_size(10).font_semibold().text_color(col).child(lbl));
                  })
                )
            )
          )
          .child(
            v_flex()
              .w_full()
              .min_w(0)
              .gap(3)
              .p(8)
              .rounded(6)
              .bg(t.raised)
              .child(div().text_size(10.5).font_medium().text_color(t.dim).child("Последний опрос доски"))
              .child(
                div()
                  .w_full()
                  .min_w(0)
                  .whitespace_normal()
                  .text_size(10.5)
                  .text_color(t.foreground)
                  .child(
                    poll
                      ? `${(poll.occurred_at || "").slice(11, 19)} (${this.formatRelTime(poll.occurred_at)} назад) · в очереди: ${poll.pending}`
                      : "Событий опроса ещё нет"
                  )
              )
              .when(Boolean(poll && poll.keys && poll.keys.length), (b) =>
                b.child(div().w_full().min_w(0).whitespace_normal().text_size(10).text_color(t.muted).child(`Ключи: ${poll.keys.join(", ")}`))
              )
          )
          .when(Boolean(p.sprint_config?.use_active_sprint || p.sprint_enabled), (b) =>
            b.child(
              v_flex()
                .w_full()
                .min_w(0)
                .gap(5)
                .p(8)
                .rounded(6)
                .bg(t.raised)
                .border_1()
                .border_color(t.border)
                .child(
                  h_flex()
                    .w_full()
                    .items_center()
                    .gap(6)
                    .child(div().text_size(10.5).font_medium().text_color(t.dim).child("Спринт"))
                    .child(div().flex_1().min_w(0))
                    .child(
                      this.renderBtn(
                        t,
                        `af-sprint-refill-${p.id}`,
                        "Refill",
                        (_ev, clickCx) => this.triggerAction(clickCx, "/api/v1/sprints/refill", { project_id: p.id }),
                        { compact: true, tooltip: "Добрать свежие задачи из бэклога в активный спринт" }
                      )
                    )
                )
                .child(
                  div()
                    .w_full()
                    .min_w(0)
                    .whitespace_normal()
                    .text_size(10.5)
                    .text_color(sp?.error ? t.blocked : t.muted)
                    .child(
                      sp?.loading
                        ? "Загрузка статуса спринта..."
                        : sp?.error
                          ? `Ошибка: ${sp.error}`
                          : spItem
                            ? `${spItem.sprint_name || "Активный спринт"} · задач: ${spItem.active_count ?? spItem.total ?? "-"} · зависших: ${spItem.stalled_count ?? 0}`
                            : `Порог автодобора: ${p.sprint_config?.min_active_tasks ?? "-"}–${p.sprint_config?.max_active_tasks ?? "-"}`
                    )
                )
            )
          )
          .child(
            v_flex()
              .w_full()
              .min_w(0)
              .gap(4)
              .child(div().text_size(10.5).font_medium().text_color(t.dim).child(`Репозитории (${repos.length})`))
              .children(
                repos.map(([alias, r]) =>
                  h_flex()
                    .w_full()
                    .min_w(0)
                    .items_center()
                    .gap(6)
                    .px(8)
                    .py(5)
                    .rounded(5)
                    .bg(t.raised)
                    .child(div().flex_1().min_w(0).truncate().text_size(11).font_medium().tooltip(alias).child(alias))
                    .child(div().flex_none().text_size(10).text_color(t.dim).child(r.base || "-"))
                    .child(
                      div()
                        .flex_none()
                        .px(5)
                        .py(1)
                        .rounded(4)
                        .bg(t.background)
                        .text_size(9.5)
                        .text_color(r.delivery === "draft_pr" ? t.accent || t.done : t.muted)
                        .child(r.delivery || "-")
                    )
                )
              )
          )
          .when(events.length > 0, (b) =>
            b.child(
              v_flex()
                .w_full()
                .min_w(0)
                .gap(4)
                .child(div().text_size(10.5).font_medium().text_color(t.dim).child(`События проекта (${events.length})`))
                .children(
                  events.slice(0, 10).map((e) => {
                    const timeStr = (e.occurred_at || "").slice(11, 19);
                    const evCol = this.statusColor(t, e.state);
                    const msg = `${e.stage}:${e.state}${e.task_key ? ` [${e.task_key}]` : ""}`;
                    return h_flex()
                      .w_full()
                      .min_w(0)
                      .items_center()
                      .gap(6)
                      .px(8)
                      .py(4)
                      .rounded(5)
                      .bg(t.raised)
                      .child(div().flex_none().text_size(10).text_color(t.dim).child(timeStr))
                      .child(
                        div()
                          .flex_1()
                          .min_w(0)
                          .truncate()
                          .text_size(10.5)
                          .text_color(evCol === t.done ? t.muted : evCol)
                          .tooltip(`${timeStr} ${msg}`)
                          .child(msg)
                      );
                  })
                )
            )
          );
      });
  }

  renderCostsTab(t) {
    const data = this.costsData;
    const totals = data?.totals || {
      cost_usd: 0,
      tokens: 0,
      input_tokens: 0,
      output_tokens: 0,
      calls: 0,
      tasks_count: 0,
      runs_count: 0,
      completed_tasks_count: 0,
      failed_runs_count: 0,
      success_rate_pct: 0,
      duration_seconds: 0,
      avg_duration_per_task_seconds: 0,
      avg_duration_per_run_seconds: 0,
      avg_cost_per_task_usd: 0,
      dialog_cost_usd: 0,
      dialog_duration_seconds: 0,
      duration_estimated_runs: 0,
    };
    const dim = this.costDim || "project";
    const supportsTimeMetric = ["project", "task", "day", "status"].includes(dim);
    const metric = supportsTimeMetric ? (this.costMetric || "cost") : "cost";

    let rows = [];
    if (dim === "project") {
      rows = [...(data?.by_project || [])];
      if (metric === "time") {
        rows.sort((a, b) => Number(b.duration_seconds || 0) - Number(a.duration_seconds || 0) || Number(b.cost_usd || 0) - Number(a.cost_usd || 0));
      }
    } else if (dim === "task") {
      rows = [...(data?.by_task || [])];
      if (metric === "time") {
        rows.sort((a, b) => Number(b.duration_seconds || 0) - Number(a.duration_seconds || 0) || Number(b.cost_usd || 0) - Number(a.cost_usd || 0));
      }
    } else if (dim === "model") {
      rows = data?.by_model || [];
    } else if (dim === "status") {
      const grouped = new Map();
      for (const s of data?.by_status || []) {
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
      rows = [...grouped.values()];
      if (metric === "time") {
        rows.sort((a, b) => Number(b.duration_seconds || 0) - Number(a.duration_seconds || 0) || Number(b.runs_count || 0) - Number(a.runs_count || 0));
      } else {
        rows.sort((a, b) => Number(b.cost_usd || 0) - Number(a.cost_usd || 0) || Number(b.runs_count || 0) - Number(a.runs_count || 0));
      }
    } else {
      rows = (data?.by_day || []).slice(0, 14);
    }

    const maxDayVal =
      dim === "day"
        ? Math.max(0.0001, ...rows.map((x) => Number(metric === "time" ? (x.duration_seconds || 0) : (x.cost_usd || 0))))
        : 1;

    const durPrefix = Number(totals.duration_estimated_runs || 0) > 0 && Number(totals.duration_seconds || 0) > 0 ? "~" : "";
    const totalDurStr = Number(totals.duration_seconds || 0) > 0 ? `${durPrefix}${this.formatDuration(totals.duration_seconds)}` : "—";
    const avgCostTask = totals.tasks_count > 0 ? `$${Number(totals.avg_cost_per_task_usd || 0).toFixed(2)}/зад.` : "—";
    const avgDurTask = Number(totals.avg_duration_per_task_seconds || 0) > 0 ? `${this.formatDuration(totals.avg_duration_per_task_seconds)}/зад.` : "—";
    const avgDurRun = Number(totals.avg_duration_per_run_seconds || 0) > 0 ? `${this.formatDuration(totals.avg_duration_per_run_seconds)}/прог.` : "—";

    const shareBar = (pct, col) => {
      const clamped = Math.max(0, Math.min(100, Number(pct || 0)));
      return h_flex()
        .w_full()
        .h(4)
        .rounded_full()
        .overflow_hidden()
        .bg(t.background)
        .when(clamped > 0, (el) => el.child(div().h_full().bg(col).flex_grow(Math.max(1, Math.round(clamped)))))
        .when(clamped < 100, (el) => el.child(div().h_full().flex_grow(Math.max(1, Math.round(100 - clamped)))));
    };

    return v_flex()
      .w_full()
      .min_w(0)
      .gap(8)
      // Period selector
      .child(
        h_flex()
          .w_full()
          .min_w(0)
          .flex_wrap()
          .gap(4)
          .children(
            COST_PERIODS.map((pr) =>
              this.renderChip(t, `af-cp-${pr.id}`, pr.label, this.costPeriod === pr.id, (_ev, cx) => {
                this.costPeriod = pr.id;
                this.reloadCosts(cx);
              })
            )
          )
      )
      // Project filter
      .when(this.projects.length > 0, (el) =>
        el.child(
          h_flex()
            .w_full()
            .min_w(0)
            .flex_wrap()
            .gap(4)
            .child(
              this.renderChip(t, "af-cproj-all", "Все проекты", !this.costProject, (_ev, cx) => {
                this.costProject = "";
                this.reloadCosts(cx);
              })
            )
            .children(
              this.projects.map((p) =>
                this.renderChip(t, `af-cproj-${p.id}`, p.id, this.costProject === p.id, (_ev, cx) => {
                  this.costProject = this.costProject === p.id ? "" : p.id;
                  this.reloadCosts(cx);
                })
              )
            )
        )
      )
      // KPI summary card (Spend, Time, Outcomes, Tokens)
      .child(
        v_flex()
          .w_full()
          .min_w(0)
          .gap(4)
          .p(9)
          .rounded(6)
          .bg(t.raised)
          .border_1()
          .border_color(t.border)
          .child(
            h_flex()
              .w_full()
              .items_center()
              .gap(8)
              .child(div().text_size(14).font_semibold().text_color(t.foreground).child(`$${Number(totals.cost_usd || 0).toFixed(2)}`))
              .child(
                div()
                  .text_size(12.5)
                  .font_semibold()
                  .text_color(t.accent || t.working)
                  .tooltip("Активное время работы агента (без учёта ожидания аппрувов и мерджа PR)")
                  .child(totalDurStr)
              )
              .child(div().flex_1())
              .child(div().text_size(10.5).text_color(t.muted).child(`${this.formatTokens(totals.tokens)} tok`))
          )
          .child(
            div()
              .w_full()
              .whitespace_normal()
              .text_size(10)
              .text_color(t.dim)
              .child(
                `Ср.: ${avgCostTask} · ${avgDurTask} · ${avgDurRun}${Number(totals.dialog_cost_usd || 0) > 0 ? ` · диалоги $${Number(totals.dialog_cost_usd).toFixed(2)}` : ""}${Number(totals.dialog_duration_seconds || 0) > 0 ? ` (${this.formatDuration(totals.dialog_duration_seconds)})` : ""}`
              )
          )
          .child(
            div()
              .w_full()
              .whitespace_normal()
              .text_size(10)
              .text_color(t.dim)
              .child(
                `Задач: ${totals.tasks_count || 0} · Прогонов: ${totals.runs_count || 0} · Готово: ${totals.completed_tasks_count || 0}${totals.completed_tasks_count > 0 ? ` (${Number(totals.success_rate_pct || 0).toFixed(0)}%)` : ""} · Ошибок: ${totals.failed_runs_count || 0} · Вызовов: ${totals.calls || 0}`
              )
          )
      )
      // Dimension switcher
      .child(
        h_flex()
          .w_full()
          .min_w(0)
          .flex_wrap()
          .gap(4)
          .children(
            COST_DIMS.map((d) =>
              this.renderChip(t, `af-cdim-${d.id}`, d.label, dim === d.id, (_ev, cx) => {
                this.costDim = d.id;
                cx.notify();
              })
            )
          )
      )
      // Metric toggle (Cost vs Time)
      .when(supportsTimeMetric, (el) =>
        el.child(
          h_flex()
            .w_full()
            .min_w(0)
            .flex_wrap()
            .gap(4)
            .children(
              STATS_METRICS.map((m) =>
                this.renderChip(t, `af-cmet-${m.id}`, m.label, metric === m.id, (_ev, cx) => {
                  this.costMetric = m.id;
                  cx.notify();
                })
              )
            )
        )
      )
      .when(!data, (el) => el.child(div().px(4).text_size(11).text_color(t.dim).child("Загрузка статистики...")))
      .when(Boolean(data && rows.length === 0), (el) =>
        el.child(div().px(4).text_size(11).text_color(t.dim).child("Нет данных за выбранный период"))
      )
      .children(
        rows.slice(0, 35).map((row, idx) => {
          let title = "";
          let sub = "";
          let pct = Number(row.share_pct || 0);
          let primary = `$${Number(row.cost_usd || 0).toFixed(2)}`;
          let secondary = "";
          let clickTask = null;

          if (dim === "project") {
            const dur = this.formatDuration(row.duration_seconds);
            const avgC = row.tasks_count > 0 ? `$${Number(row.avg_cost_per_task_usd || 0).toFixed(2)}` : "—";
            const avgD = Number(row.avg_duration_per_task_seconds || 0) > 0 ? this.formatDuration(row.avg_duration_per_task_seconds) : "—";
            title = row.project_id === PANEL_SCOPE_ID ? "Панель" : (row.project_id || "-");
            sub = [
              `${row.tasks_count || 0} зад. (${row.runs_count || 0} прог.)`,
              `ср. ${avgC} / ${avgD}`,
              row.completed_tasks_count > 0 ? `готово ${row.completed_tasks_count} (${Number(row.success_rate_pct || 0).toFixed(0)}%)` : "",
              row.daily_limit_usd ? `лим./день $${Number(row.daily_limit_usd).toFixed(0)}` : "",
            ]
              .filter(Boolean)
              .join(" · ");
            pct = metric === "time" ? Number(row.duration_share_pct || 0) : Number(row.share_pct || 0);
            primary = metric === "time" ? dur : `$${Number(row.cost_usd || 0).toFixed(2)}`;
            secondary = metric === "time" ? `$${Number(row.cost_usd || 0).toFixed(2)}` : dur;
          } else if (dim === "task") {
            const pLabel = row.project_id === PANEL_SCOPE_ID ? "Панель" : row.project_id;
            const isSynthetic = ["(system/other)", "(project dialog)", "(panel dialog)"].includes(row.task_key);
            const rawDur = this.formatDuration(row.duration_seconds);
            const dur = row.duration_estimated && rawDur !== "—" ? `~${rawDur}` : rawDur;
            const stLbl = row.status ? (STATUS_LABELS[row.status] || row.status) : "";
            title = row.task_title ? `${row.task_key} — ${row.task_title}` : `${pLabel}/${row.task_key}`;
            sub = [
              pLabel,
              stLbl,
              row.attempts_count > 0 ? `${row.attempts_count} поп.` : "",
              `${this.formatTokens(row.tokens)} tok`,
              Number(row.dialog_cost_usd || 0) > 0 && !isSynthetic ? `диалог $${Number(row.dialog_cost_usd).toFixed(2)}` : "",
            ]
              .filter(Boolean)
              .join(" · ");
            pct = metric === "time" ? Number(row.duration_share_pct || 0) : Number(row.share_pct || 0);
            primary = metric === "time" ? dur : `$${Number(row.cost_usd || 0).toFixed(2)}`;
            secondary = metric === "time" ? `$${Number(row.cost_usd || 0).toFixed(2)}` : dur;
            if (!isSynthetic && row.project_id && row.project_id !== PANEL_SCOPE_ID) {
              clickTask = { project_id: row.project_id, task_key: row.task_key };
            }
          } else if (dim === "model") {
            title = row.legacy ? "(до учёта моделей)" : row.model;
            const avgC = row.calls > 0 ? `ср. $${Number(row.avg_cost_per_call_usd || 0).toFixed(3)}` : "";
            const avgD = Number(row.avg_call_duration_seconds || 0) > 0 ? `ср. ${this.formatDuration(row.avg_call_duration_seconds)}/выз.` : "";
            sub = [row.provider, row.tier, `${this.formatTokens(row.tokens)} tok`, `${row.calls} выз.`, avgC, avgD]
              .filter(Boolean)
              .join(" · ");
            pct = Number(row.share_pct || 0);
            primary = `$${Number(row.cost_usd || 0).toFixed(2)}`;
            secondary = Number(row.duration_seconds || 0) > 0 ? this.formatDuration(row.duration_seconds) : `${pct}%`;
          } else if (dim === "status") {
            const dur = this.formatDuration(row.duration_seconds);
            title = STATUS_LABELS[row.status] || row.status;
            sub = [
              `${row.runs_count || 0} прог.`,
              `${row.tasks_count || 0} зад.`,
              `расход ${Number(row.share_pct || 0).toFixed(1)}%`,
              Number(row.duration_share_pct || 0) > 0 ? `время ${Number(row.duration_share_pct).toFixed(1)}%` : "",
            ]
              .filter(Boolean)
              .join(" · ");
            pct = metric === "time" ? Number(row.duration_share_pct || 0) : Number(row.share_pct || 0);
            primary = metric === "time" ? dur : `$${Number(row.cost_usd || 0).toFixed(2)}`;
            secondary = metric === "time" ? `$${Number(row.cost_usd || 0).toFixed(2)}` : dur;
          } else {
            const dur = this.formatDuration(row.duration_seconds);
            const val = Number(metric === "time" ? (row.duration_seconds || 0) : (row.cost_usd || 0));
            title = row.day;
            sub = [
              `${row.tasks_count || 0} зад.`,
              `${row.runs_count || 0} прог.`,
              row.completed_tasks_count > 0 ? `готово ${row.completed_tasks_count}` : "",
              `${this.formatTokens(row.tokens)} tok`,
            ]
              .filter(Boolean)
              .join(" · ");
            pct = Math.round((val / maxDayVal) * 100);
            primary = metric === "time" ? dur : `$${Number(row.cost_usd || 0).toFixed(2)}`;
            secondary = metric === "time" ? `$${Number(row.cost_usd || 0).toFixed(2)}` : dur;
          }

          let card = v_flex()
            .id(`af-crow-${dim}-${idx}`)
            .w_full()
            .min_w(0)
            .gap(4)
            .px(8)
            .py(6)
            .rounded(6)
            .bg(t.raised)
            .child(
              h_flex()
                .w_full()
                .min_w(0)
                .items_center()
                .gap(6)
                .child(div().flex_1().min_w(0).truncate().text_size(11.5).font_medium().tooltip(title).child(title))
                .when(Boolean(secondary && secondary !== "—"), (r) =>
                  r.child(div().flex_none().text_size(10).text_color(t.dim).child(secondary))
                )
                .child(div().flex_none().text_size(11).font_semibold().text_color(t.foreground).child(primary))
            )
            .child(shareBar(pct, row.legacy ? t.muted : t.accent || t.working))
            .child(div().w_full().min_w(0).truncate().text_size(10).text_color(t.dim).tooltip(sub).child(sub));

          if (clickTask) {
            card = card
              .cursor_pointer()
              .hover((s) => s.bg(t.hover))
              .on_click((_ev, clickCx) => {
                this.activeTab = "tasks";
                this.openTaskDetail(clickCx, clickTask.project_id, clickTask.task_key);
              });
          }
          return card;
        })
      );
  }

  submitIntakeForm(
    cx,
    { create_ticket = true, auto_intent = true, dry_run = false, overrideProject = null, overrideText = null } = {}
  ) {
    if (this.intakeBusy) return;
    const text = String(overrideText !== null ? overrideText : this.intakeText || "").trim();
    if (!text) return;
    this.intakeLastText = text;
    const project_id = overrideProject !== null ? overrideProject : this.intakeProject;
    const task_type = this.intakeTaskType;
    this.intakeBusy = true;
    this.error = null;
    cx.notify();
    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        const res = await this.api(
          "/api/v1/intake",
          "POST",
          {
            source: "herdr",
            text,
            project_id,
            create_ticket: dry_run ? false : create_ticket,
            auto_intent: project_id ? false : auto_intent,
            dry_run,
            task_type,
          },
          30000
        );
        this.intakeResult = res;
        if (!dry_run) {
          this.intakeText = "";
          if (this.intakeInput && typeof this.intakeInput.set_value === "function") {
            this.intakeInput.set_value("");
          }
          await this.refresh(taskCx);
        }
      } catch (err) {
        this.error = String(err?.message || err);
      } finally {
        this.intakeBusy = false;
        taskCx.notify();
      }
    });
  }

  resolveIntakeApproval(cx, approvalId, decision, projectId) {
    if (this.intakeBusy) return;
    this.intakeBusy = true;
    this.error = null;
    cx.notify();
    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        const body = decision === "approve" && projectId ? { project_id: projectId } : {};
        const res = await this.api(
          `/api/v1/approvals/${encodeURIComponent(approvalId)}/${decision}`,
          "POST",
          body,
          30000
        );
        this.intakeResult = res;
        await this.refresh(taskCx);
      } catch (err) {
        this.error = String(err?.message || err);
      } finally {
        this.intakeBusy = false;
        taskCx.notify();
      }
    });
  }

  renderIntakeView(t) {
    const res = this.intakeResult;
    const cls = res && typeof res.classification === "object" ? res.classification : {};
    const action = String(res?.action || "");
    const rationale = String(cls?.rationale || "").trim();
    const confPct =
      typeof cls?.confidence === "number" && cls.confidence > 0 ? `${Math.round(cls.confidence * 100)}%` : "";
    const candidates = Array.isArray(res?.candidates) ? res.candidates : [];

    const projChip = (id, label, active) =>
      div()
        .id(`af-in-proj-${id || "auto"}`)
        .px(7)
        .py(3)
        .rounded(5)
        .cursor_pointer()
        .bg(active ? t.selected : t.raised)
        .border_1()
        .border_color(active ? t.accent || t.working : t.border)
        .text_size(10.5)
        .text_color(active ? t.foreground : t.muted)
        .on_click((_ev, clickCx) => {
          this.intakeProject = id;
          clickCx.notify();
        })
        .child(label);

    const typeChip = (val, label) =>
      div()
        .id(`af-in-type-${val || "auto"}`)
        .px(7)
        .py(3)
        .rounded(5)
        .cursor_pointer()
        .bg(this.intakeTaskType === val ? t.selected : t.raised)
        .border_1()
        .border_color(this.intakeTaskType === val ? t.accent || t.working : t.border)
        .text_size(10.5)
        .text_color(this.intakeTaskType === val ? t.foreground : t.muted)
        .on_click((_ev, clickCx) => {
          this.intakeTaskType = val;
          clickCx.notify();
        })
        .child(label);

    const renderResultCard = () => {
      if (!res) return null;
      let borderCol = t.accent || t.working;
      let heading = "";
      const meta = [];
      const btns = [];

      if (res.analyzed) {
        borderCol = res.ambiguous ? t.warn || t.working : t.accent || t.working;
        if (action === "ticket_created") {
          heading = `Анализ: тикет → ${res.project_id || "проект"}${confPct ? ` (${confPct})` : ""}`;
        } else if (action === "saved_idea") {
          heading = `Анализ: идея в инбокс${res.project_id ? ` (${res.project_id})` : ""}${confPct ? ` (${confPct})` : ""}`;
        } else {
          heading = `Анализ: нужно уточнить проект или тип${confPct ? ` (${confPct})` : ""}`;
        }
        if (rationale) meta.push(`Обоснование: ${rationale}`);
        if (res.draft && res.draft.title) meta.push(`Черновик: ${res.draft.title}`);
        btns.push(
          this.renderBtn(
            t,
            "af-in-confirm-auto",
            "Подтвердить и отправить",
            (_ev, clickCx) => this.submitIntakeForm(clickCx, { create_ticket: true, auto_intent: true }),
            { compact: true, primary: true }
          )
        );
        if (res.project_id) {
          btns.push(
            this.renderBtn(
              t,
              "af-in-confirm-proj",
              `Тикет в ${res.project_id}`,
              (_ev, clickCx) =>
                this.submitIntakeForm(clickCx, {
                  create_ticket: true,
                  auto_intent: false,
                  overrideProject: res.project_id,
                }),
              { compact: true }
            )
          );
        }
        btns.push(
          this.renderBtn(
            t,
            "af-in-confirm-idea",
            "Сохранить как идею",
            (_ev, clickCx) => this.submitIntakeForm(clickCx, { create_ticket: false, auto_intent: false }),
            { compact: true }
          )
        );
      } else if (action === "ticket_created" || res.ticket_key) {
        borderCol = t.done;
        const tk = res.ticket_key || res.idea?.ticket_key || "";
        const pid = res.project_id || res.idea?.project_id || "";
        heading = `Создан тикет ${tk}${pid ? ` в проекте ${pid}` : ""}`;
        if (rationale) meta.push(`Анализ: ${rationale}`);
        if (res.ticket_url && /^https?:\/\//.test(String(res.ticket_url))) {
          meta.push(`Ссылка: ${res.ticket_url}`);
          btns.push(
            this.renderBtn(
              t,
              "af-in-open-url",
              `Открыть ${tk} ↗`,
              (_ev, clickCx) => clickCx.open_url(String(res.ticket_url)),
              { compact: true }
            )
          );
        }
      } else if (action === "needs_clarification") {
        borderCol = t.warn || t.working;
        const apId = String(res.pending_approval_id || "");
        heading = "Уточни, куда положить запрос";
        if (res.project_id) meta.push(`Предположение: ${res.project_id}${confPct ? ` (${confPct})` : ""}`);
        if (rationale) meta.push(`Анализ: ${rationale}`);
        if (apId) {
          for (const c of candidates) {
            const cid = String(c.id || "").trim();
            if (!cid) continue;
            btns.push(
              this.renderBtn(
                t,
                `af-in-pick-${cid}`,
                `Тикет: ${cid}`,
                (_ev, clickCx) => this.resolveIntakeApproval(clickCx, apId, "approve", cid),
                { compact: true, primary: cid === res.project_id }
              )
            );
          }
          btns.push(
            this.renderBtn(
              t,
              "af-in-keep-idea",
              "Оставить как идею",
              (_ev, clickCx) => this.resolveIntakeApproval(clickCx, apId, "reject", ""),
              { compact: true }
            )
          );
        }
      } else {
        const ideaId = String(res.idea?.idea_id || res.idea_id || "").slice(0, 8);
        const pid = res.project_id || res.idea?.project_id || "";
        heading = `Сохранено как идея в инбокс${ideaId ? ` (${ideaId})` : ""}${pid ? ` · ${pid}` : ""}`;
        if (rationale) meta.push(`Анализ: ${rationale}`);
        if (this.intakeLastText && !res.kept_in_inbox) {
          btns.push(
            this.renderBtn(
              t,
              "af-in-force-ticket",
              "Всё равно создать тикет",
              (_ev, clickCx) =>
                this.submitIntakeForm(clickCx, {
                  create_ticket: true,
                  auto_intent: false,
                  overrideText: this.intakeLastText,
                }),
              { compact: true }
            )
          );
        }
      }

      return v_flex()
        .w_full()
        .min_w(0)
        .gap(6)
        .p(8)
        .rounded(6)
        .bg(t.raised)
        .border_1()
        .border_color(borderCol)
        .child(div().text_size(11.5).font_semibold().whitespace_normal().child(heading))
        .when(meta.length > 0, (el) =>
          el.child(div().text_size(10.5).text_color(t.muted).whitespace_normal().child(meta.join("\n")))
        )
        .when(btns.length > 0, (el) => el.child(h_flex().w_full().flex_wrap().gap(5).children(btns)));
    };

    const resultCard = renderResultCard();

    return v_flex()
      .w_full()
      .min_w(0)
      .gap(8)
      .child(
        h_flex()
          .w_full()
          .items_center()
          .gap(6)
          .child(
            this.renderBtn(
              t,
              "af-in-back",
              "← Назад",
              (_ev, clickCx) => {
                this.intakeOpen = false;
                clickCx.notify();
              },
              { compact: true }
            )
          )
          .child(div().text_size(12).font_semibold().child("Новый тикет или идея"))
      )
      .child(
        Textarea.new(this.intakeInput)
          .w_full()
          .min_h(72)
          .px(8)
          .py(6)
          .rounded(6)
          .bg(t.raised)
          .border_1()
          .border_color(t.border)
          .text_size(11.5)
          .text_color(t.foreground)
      )
      .child(
        h_flex()
          .w_full()
          .flex_wrap()
          .gap(6)
          .child(
            this.renderBtn(
              t,
              "af-in-submit",
              this.intakeBusy ? "Анализирую..." : "Отправить (авто)",
              (_ev, clickCx) => this.submitIntakeForm(clickCx, { create_ticket: true, auto_intent: true }),
              { compact: true, primary: true }
            )
          )
          .child(
            this.renderBtn(
              t,
              "af-in-analyze",
              "Анализ",
              (_ev, clickCx) => this.submitIntakeForm(clickCx, { create_ticket: false, auto_intent: true, dry_run: true }),
              { compact: true }
            )
          )
          .child(
            this.renderBtn(
              t,
              "af-in-idea-only",
              "Только идея",
              (_ev, clickCx) => this.submitIntakeForm(clickCx, { create_ticket: false, auto_intent: false }),
              { compact: true }
            )
          )
      )
      .child(
        v_flex()
          .w_full()
          .gap(4)
          .child(div().text_size(10).text_color(t.dim).child("Проект (по умолчанию определит анализатор):"))
          .child(
            h_flex()
              .w_full()
              .flex_wrap()
              .gap(4)
              .child(projChip("", "Авто (анализ)", this.intakeProject === ""))
              .children(
                (this.projects || []).map((p) => projChip(p.id, p.id, this.intakeProject === p.id))
              )
          )
      )
      .child(
        h_flex()
          .w_full()
          .items_center()
          .flex_wrap()
          .gap(4)
          .child(div().text_size(10).text_color(t.dim).child("Тип:"))
          .child(typeChip("", "Авто"))
          .child(typeChip("Bug", "Bug"))
          .child(typeChip("Task", "Task"))
      )
      .when(Boolean(resultCard), (el) => el.child(resultCard));
  }

  sessionStatusLabel(st) {
    const map = {
      running: "Работает",
      pausing: "Останавливается…",
      paused: "На паузе",
      chatting: "Отвечает…",
      resume_requested: "Возобновление…",
      completed: "Завершена",
      closed: "Закрыта",
      failed: "Ошибка",
    };
    return map[String(st || "")] || String(st || "—");
  }

  openLiveSessionView(cx, runId, projectId, taskKey, title = "") {
    this.intakeOpen = false;
    this.liveSessionView = {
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
    };
    this.liveSessionDraft = "";
    if (this.liveSessionInput) this.liveSessionInput.set_value("");
    cx.notify();
    if (checking()) return;
    this._pollLiveSession(cx, true);
    const loopId = (this._liveSessionLoop || 0) + 1;
    this._liveSessionLoop = loopId;
    const tick = () => {
      if (this._liveSessionLoop !== loopId || !this.liveSessionView) return;
      this._pollLiveSession(cx, false).finally(() => {
        if (this._liveSessionLoop === loopId && this.liveSessionView) {
          cx.timer.after(1500, tick);
        }
      });
    };
    cx.timer.after(1500, tick);
  }

  closeLiveSessionView(cx) {
    this._liveSessionLoop = (this._liveSessionLoop || 0) + 1;
    this.liveSessionView = null;
    cx.notify();
  }

  async _pollLiveSession(cx, forceFull = false) {
    const v = this.liveSessionView;
    if (!v) return;
    try {
      const after = forceFull ? 0 : v.lastSeq || 0;
      const res = await this.api(
        `/api/v1/runs/${encodeURIComponent(v.runId)}/session/events?after_seq=${after}&limit=200`
      );
      if (this.liveSessionView !== v) return;
      v.session = res.session || v.session;
      const incoming = Array.isArray(res.events) ? res.events : [];
      if (forceFull) {
        v.events = incoming;
      } else if (incoming.length) {
        v.events = v.events.concat(incoming).slice(-350);
      }
      v.lastSeq = Number(res.last_seq ?? v.lastSeq);
      v.busy = false;
      v.error = "";
    } catch (err) {
      if (this.liveSessionView === v) {
        v.busy = false;
        v.error = String(err?.message || err);
      }
    }
    cx.notify();
  }

  async pauseLiveSession(cx, runId) {
    const v = this.liveSessionView && this.liveSessionView.runId === runId ? this.liveSessionView : null;
    if (v) {
      v.actionBusy = true;
      v.error = "";
      v.notice = "Останавливаем текущий ход без закрытия сессии…";
      cx.notify();
    }
    try {
      const res = await this.api(`/api/v1/runs/${encodeURIComponent(runId)}/session/pause`, "POST", {});
      if (v) {
        v.session = res.session || v.session;
        v.notice = "Сигнал паузы отправлен…";
      }
      await this.refresh(cx);
    } catch (err) {
      if (v) v.error = String(err?.message || err);
      else this.error = String(err?.message || err);
    } finally {
      if (v) v.actionBusy = false;
      cx.notify();
    }
  }

  async sendLiveSessionMessage(cx) {
    const v = this.liveSessionView;
    if (!v || v.actionBusy) return;
    const text = String(this.liveSessionDraft || "").trim();
    if (!text) {
      v.error = "Введите сообщение для исполнителя";
      cx.notify();
      return;
    }
    v.actionBusy = true;
    v.error = "";
    v.notice = "Отправлено исполнителю…";
    cx.notify();
    try {
      const res = await this.api(`/api/v1/runs/${encodeURIComponent(v.runId)}/session/message`, "POST", { text });
      v.session = res.session || v.session;
      this.liveSessionDraft = "";
      if (this.liveSessionInput) this.liveSessionInput.set_value("");
      v.notice = "";
      await this._pollLiveSession(cx, false);
    } catch (err) {
      v.error = String(err?.message || err);
      v.notice = "";
    } finally {
      v.actionBusy = false;
      cx.notify();
    }
  }

  async resumeLiveSession(cx, runId, mode = "continue") {
    const v = this.liveSessionView && this.liveSessionView.runId === runId ? this.liveSessionView : null;
    const prompt = String(this.liveSessionDraft || "").trim();
    if (v) {
      v.actionBusy = true;
      v.error = "";
      cx.notify();
    }
    try {
      const res = await this.api(`/api/v1/runs/${encodeURIComponent(runId)}/session/resume`, "POST", { mode, prompt });
      if (v) {
        v.session = res.session || v.session;
        this.liveSessionDraft = "";
        if (this.liveSessionInput) this.liveSessionInput.set_value("");
        v.notice =
          mode === "verify_now"
            ? "Поставлено в очередь на проверку, ревью и публикацию"
            : "Поставлено в очередь на продолжение автовыполнения";
      }
      await this.refresh(cx);
    } catch (err) {
      if (v) v.error = String(err?.message || err);
      else this.error = String(err?.message || err);
    } finally {
      if (v) v.actionBusy = false;
      cx.notify();
    }
  }

  async closeLiveSessionRemote(cx, runId) {
    const v = this.liveSessionView && this.liveSessionView.runId === runId ? this.liveSessionView : null;
    if (v) {
      v.actionBusy = true;
      v.error = "";
      cx.notify();
    }
    try {
      const res = await this.api(`/api/v1/runs/${encodeURIComponent(runId)}/session/close`, "POST", { requeue: false });
      if (v) {
        v.session = res.session || v.session;
        v.notice = "Сессия закрыта";
      }
      await this.refresh(cx);
    } catch (err) {
      if (v) v.error = String(err?.message || err);
      else this.error = String(err?.message || err);
    } finally {
      if (v) v.actionBusy = false;
      cx.notify();
    }
  }

  async attachLiveSessionTerminal(cx, runId) {
    const v = this.liveSessionView && this.liveSessionView.runId === runId ? this.liveSessionView : null;
    if (v) {
      v.actionBusy = true;
      v.error = "";
      v.notice = "Запускаем интерактивный терминал agy в изолированном контейнере…";
      cx.notify();
    }
    try {
      const desc = await this.api(`/api/v1/runs/${encodeURIComponent(runId)}/session/attach-command`, "POST", {});
      const argv = Array.isArray(desc.argv) ? desc.argv : [];
      if (!argv.length) throw new Error("empty attach command");
      const envEntries = Object.entries(desc.env || {}).map(([k, val]) => `${k}=${val}`);
      const scopeKey = `live:${runId}`;
      const hcArgs = [
        "run",
        "--bg",
        "--no-parent",
        "--outlive-parent",
        "--label",
        `autofixer.dialog=${scopeKey}`,
        "--label",
        `autofixer.live_session=${runId}`,
        "--label",
        "autofixer.agent=agy",
        "--json",
      ];
      if (desc.cwd) hcArgs.push("--cwd", String(desc.cwd));
      hcArgs.push("--", "env", ...envEntries, ...argv);
      const res = await hc(hcArgs);
      if (res.code !== 0) {
        throw new Error((res.stderr || res.stdout || `hc exit ${res.code}`).trim().slice(0, 180));
      }
      const parsed = JSON.parse(res.stdout);
      const address = String(parsed.address || "");
      this.openDialogWindow({
        scopeType: "task",
        projectId: v?.projectId || desc.project_id || "",
        taskKey: v?.taskKey || desc.task_key || "",
        title: `Сессия ${v?.taskKey || desc.task_key || runId.slice(0, 8)}`,
        scopeKey,
        winKey: `af-live-${runId}`,
        viewMode: "terminal",
        terminal: address,
        agentKey: "antigravity",
        folder: String(desc.cwd || ""),
        sessionId: "",
      });
    } catch (err) {
      if (v) {
        v.error = String(err?.message || err);
        v.notice = "";
      } else {
        this.error = String(err?.message || err);
      }
    } finally {
      if (v) v.actionBusy = false;
      cx.notify();
    }
  }

  renderLiveSessionView(t) {
    const v = this.liveSessionView;
    const sess = v?.session || {};
    const st = String(sess.status || "running");
    const isPaused = st === "paused";
    const canPause = Boolean(sess.interactive_supported) && (st === "running" || st === "chatting");
    const canChat = isPaused && Boolean(sess.interactive_supported);
    const stCol = isPaused ? t.working : st === "running" || st === "chatting" ? t.done : t.muted;
    const events = Array.isArray(v?.events) ? v.events : [];

    return v_flex()
      .w_full()
      .min_w(0)
      .gap(8)
      .child(
        h_flex()
          .w_full()
          .items_center()
          .flex_wrap()
          .gap(6)
          .child(
            this.renderBtn(
              t,
              "af-ls-back",
              "← Назад",
              (_ev, clickCx) => this.closeLiveSessionView(clickCx),
              { compact: true }
            )
          )
          .child(div().text_size(12).font_semibold().child(`Сессия: ${v.projectId}/${v.taskKey}`))
          .child(
            div()
              .px(5)
              .py(1)
              .rounded(4)
              .bg(t.raised)
              .border_1()
              .border_color(stCol)
              .text_size(10)
              .font_semibold()
              .text_color(stCol)
              .child(this.sessionStatusLabel(st))
          )
          .when(Boolean(sess.model), (el) =>
            el.child(div().text_size(10).text_color(t.muted).child(String(sess.model)))
          )
      )
      .child(
        h_flex()
          .w_full()
          .flex_wrap()
          .gap(5)
          .when(canPause, (el) =>
            el.child(
              this.renderBtn(
                t,
                "af-ls-pause",
                "Пауза",
                (_ev, clickCx) => this.pauseLiveSession(clickCx, v.runId),
                {
                  compact: true,
                  danger: true,
                  tooltip: "Остановить ход исполнителя, сохранив сессию живой",
                }
              )
            )
          )
          .when(isPaused && Boolean(sess.interactive_supported), (el) =>
            el.child(
              this.renderBtn(
                t,
                "af-ls-attach",
                "Терминал (agy)",
                (_ev, clickCx) => this.attachLiveSessionTerminal(clickCx, v.runId),
                {
                  compact: true,
                  active: true,
                  tooltip: "Открыть интерактивный TUI agy --resume внутри изолированного контейнера",
                }
              )
            )
          )
          .when(isPaused, (el) =>
            el
              .child(
                this.renderBtn(
                  t,
                  "af-ls-continue",
                  "Продолжить",
                  (_ev, clickCx) => this.resumeLiveSession(clickCx, v.runId, "continue"),
                  {
                    compact: true,
                    primary: true,
                    tooltip: "Вернуть управление агенту, чтобы он доделал задачу и опубликовал PR",
                  }
                )
              )
              .child(
                this.renderBtn(
                  t,
                  "af-ls-verify",
                  "Проверить и PR",
                  (_ev, clickCx) => this.resumeLiveSession(clickCx, v.runId, "verify_now"),
                  {
                    compact: true,
                    tooltip: "Сразу запустить проверку, ревью и публикацию по текущим файлам в /workspace",
                  }
                )
              )
              .child(
                this.renderBtn(
                  t,
                  "af-ls-close",
                  "Закрыть",
                  (_ev, clickCx) => this.closeLiveSessionRemote(clickCx, v.runId),
                  {
                    compact: true,
                    danger: true,
                    tooltip: "Закрыть сессию и очистить временные файлы",
                  }
                )
              )
          )
          .child(
            this.renderBtn(
              t,
              "af-ls-refresh",
              "↻",
              (_ev, clickCx) => this._pollLiveSession(clickCx, true),
              { compact: true, tooltip: "Обновить ленту событий сессии" }
            )
          )
      )
      .when(Boolean(v.error || sess.last_error), (el) =>
        el.child(
          div()
            .w_full()
            .p(6)
            .rounded(6)
            .bg(t.raised)
            .border_1()
            .border_color(t.blocked)
            .text_size(10.5)
            .text_color(t.blocked)
            .whitespace_normal()
            .child(String(v.error || sess.last_error))
        )
      )
      .when(Boolean(v.notice), (el) =>
        el.child(
          div()
            .w_full()
            .p(6)
            .rounded(6)
            .bg(t.raised)
            .border_1()
            .border_color(t.done)
            .text_size(10.5)
            .text_color(t.done)
            .whitespace_normal()
            .child(String(v.notice))
        )
      )
      .child(
        v_flex()
          .w_full()
          .min_w(0)
          .gap(5)
          .when(events.length === 0, (el) =>
            el.child(
              div()
                .p(8)
                .text_size(11)
                .text_color(t.muted)
                .child(st === "running" ? "Ожидание первых шагов исполнителя…" : "Событий сессии пока нет.")
            )
          )
          .children(
            events.slice(-60).map((ev, idx) => {
              const kind = String(ev.kind || "");
              const ts = String(ev.ts || "").slice(11, 19);
              if (kind === "operator_message" || kind === "agent_message" || kind === "agent_progress" || kind === "turn_done") {
                const isOp = kind === "operator_message";
                return v_flex()
                  .id(`af-lsev-${ev.seq || idx}`)
                  .w_full()
                  .min_w(0)
                  .gap(3)
                  .p(7)
                  .rounded(6)
                  .bg(t.raised)
                  .border_1()
                  .border_color(isOp ? t.accent || t.border : t.border)
                  .child(
                    h_flex()
                      .w_full()
                      .items_center()
                      .gap(5)
                      .child(
                        div()
                          .text_size(10)
                          .font_semibold()
                          .text_color(isOp ? t.foreground : t.accent || t.done)
                          .child(isOp ? "Оператор" : "Исполнитель")
                      )
                      .child(div().flex_1())
                      .child(div().text_size(9.5).text_color(t.dim).child(ts))
                  )
                  .child(
                    div()
                      .w_full()
                      .min_w(0)
                      .whitespace_normal()
                      .text_size(11)
                      .text_color(t.foreground)
                      .child(String(ev.text || ""))
                  );
              }
              const line =
                kind === "tool_start"
                  ? `▶ ${ev.tool_name || "tool"}${ev.detail ? `: ${ev.detail}` : ""}`
                  : kind === "tool_done"
                    ? `✓ ${ev.tool_name || "tool"}${ev.detail ? `: ${ev.detail}` : ""}`
                    : kind === "paused"
                      ? "⏸ Выполнение на паузе — можно писать исполнителю"
                      : kind === "resumed"
                        ? `▶ Возвращено в автовыполнение (${ev.mode || "continue"})`
                        : kind === "closed"
                          ? "✕ Сессия закрыта"
                          : kind === "error"
                            ? `Ошибка: ${ev.text || ""}`
                            : `${kind}${ev.model ? ` (${ev.model})` : ""}`;
              return h_flex()
                .id(`af-lsev-${ev.seq || idx}`)
                .w_full()
                .min_w(0)
                .items_center()
                .gap(5)
                .px(6)
                .py(3)
                .rounded(5)
                .bg(t.background)
                .border_1()
                .border_color(kind === "error" ? t.blocked : t.border)
                .child(
                  div()
                    .flex_1()
                    .min_w(0)
                    .whitespace_normal()
                    .text_size(10)
                    .text_color(kind === "error" ? t.blocked : t.muted)
                    .child(line)
                )
                .child(div().flex_none().text_size(9.5).text_color(t.dim).child(ts));
            })
          )
      )
      .when(canChat, (el) =>
        el
          .child(
            Textarea.new(this.liveSessionInput)
              .w_full()
              .min_h(56)
              .px(8)
              .py(6)
              .rounded(6)
              .bg(t.raised)
              .border_1()
              .border_color(t.border)
              .text_size(11.5)
              .text_color(t.foreground)
          )
          .child(
            h_flex()
              .w_full()
              .justify_end()
              .child(
                this.renderBtn(
                  t,
                  "af-ls-send",
                  v.actionBusy ? "Отправка…" : "Отправить исполнителю",
                  (_ev, clickCx) => this.sendLiveSessionMessage(clickCx),
                  { compact: true, primary: true }
                )
              )
          )
      )
      .when(!canChat, (el) =>
        el.child(
          div()
            .text_size(10.5)
            .text_color(t.muted)
            .whitespace_normal()
            .child(
              st === "running" || st === "chatting"
                ? "Исполнитель сейчас работает — нажмите «Пауза», чтобы остановить ход и написать ему."
                : !sess.interactive_supported
                  ? "Интерактивная пауза и чат поддерживаются только для провайдера agy."
                  : `Статус сессии: ${this.sessionStatusLabel(st)}`
            )
        )
      );
  }

  render(_cx) {
    const t = theme();
    if (this.dialogMode === "limits") return this.renderLimitsModal(t);
    if (this.dialogMode === "term-header") return this.renderTermHeader(t);
    if (this.dialogMode === "notes" || this.dialogMode === "task" || this.dialogMode === "project" || this.dialogMode === "panel") return this.renderDialogModal(t);

    return v_flex()
      .id("autofixer-panel")
      .size_full()
      .min_h(0)
      .overflow_hidden()
      .bg(t.background)
      .text_color(t.foreground)
      .child(this.renderHeader(t))
      .when(!this.intakeOpen && !this.liveSessionView && this.activeTab === "tasks" && !this.selectedTaskRef, (el) => el.child(this.renderTasksFilterBar(t)))
      .when(!this.intakeOpen && !this.liveSessionView && this.activeTab === "tasks" && Boolean(this.selectedTaskRef), (el) =>
        el.child(this.renderTaskDetailBar(t))
      )
      .when(Boolean(this.error), (el) =>
        el.child(
          div()
            .flex_none()
            .mx(10)
            .mt(6)
            .px(8)
            .py(6)
            .rounded(6)
            .bg(t.raised)
            .border_1()
            .border_color(t.blocked)
            .min_w(0)
            .whitespace_normal()
            .text_size(10.5)
            .text_color(t.blocked)
            .child(`Error: ${this.error}`)
        )
      )
      .child(
        v_flex()
          .id("af-scroll")
          .flex_1()
          .min_h(0)
          .w_full()
          .px(10)
          .py(8)
          .gap(10)
          .overflow_y_scrollbar()
          .mode("hover")
          .child(
            this.liveSessionView
              ? this.renderLiveSessionView(t)
              : this.intakeOpen
                ? this.renderIntakeView(t)
                : this.activeTab === "tasks"
                  ? this.selectedTaskRef
                    ? this.renderTaskDetail(t)
                    : this.renderTasksFeed(t)
                  : this.activeTab === "projects"
                    ? this.selectedProjectId
                      ? this.renderProjectDetail(t)
                      : this.renderProjectsList(t)
                    : this.renderCostsTab(t)
          )
      );
  }
}
