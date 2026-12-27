// Native Herdr Desktop (gpui-kit) panel consuming Autofixer Control API (/api/v1/*).
import { View, div } from "gpui-kit";
import { h_flex, v_flex } from "gpui-base";
import { checking, exec, props, theme } from "herdr";

const DEFAULT_URL = "http://127.0.0.1:8420";

export default class AutofixerPanel extends View {
  constructor() {
    super();
    this.status = null;
    this.runs = [];
    this.events = [];
    this.approvals = [];
    this.error = null;
    this.loading = false;
    this._copiedKey = "";
    this._mergeState = {};
    this._loopTask = null;
    this._actionTask = null;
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

  stripPrBlock(text) {
    return String(text || "")
      .replace(/\n?PR:\n(?:- [^\n]+\n?)*/g, "")
      .trim();
  }

  baseUrl() {
    return (props()?.url || DEFAULT_URL).replace(/\/$/, "");
  }

  init(_p, cx) {
    if (checking()) return;
    this._loopTask = cx.spawn(async (taskCx) => {
      while (true) {
        await this.refresh(taskCx);
        await taskCx.sleep(10000);
      }
    });
  }

  async api(path, method = "GET", body = null) {
    const url = `${this.baseUrl()}${path}`;
    const bodyJson = body !== null ? JSON.stringify(body) : "";
    const script =
      'set -e; ' +
      'if [ -f "$HOME/.config/autofixer/control.env" ]; then . "$HOME/.config/autofixer/control.env"; fi; ' +
      'TOK="${AUTOFIXER_CONTROL_TOKEN:-${AUTOFIXER_READ_TOKEN:-}}"; ' +
      'METHOD="$1"; URL="$2"; BODY="$3"; ' +
      'if [ "$METHOD" = "POST" ]; then ' +
      '  IDEM="herdr-$(date +%s%N)"; ' +
      '  exec curl -fsS --max-time 8 -X POST -H "Authorization: Bearer $TOK" -H "Content-Type: application/json" -H "Idempotency-Key: $IDEM" --data "$BODY" "$URL"; ' +
      'else ' +
      '  exec curl -fsS --max-time 8 -H "Authorization: Bearer $TOK" "$URL"; ' +
      'fi';
    const res = await exec("sh", ["-c", script, "autofixer-herdr", method, url, bodyJson], { timeout: 12000 });
    if (res.code !== 0) {
      throw new Error((res.stderr || res.stdout || `exit ${res.code}`).trim().slice(0, 120));
    }
    return JSON.parse(res.stdout);
  }

  async refresh(cx) {
    this.loading = true;
    cx.notify();
    try {
      const [status, runsData, ap, ev] = await Promise.all([
        this.api("/api/v1/status"),
        this.api("/api/v1/runs?limit=8"),
        this.api("/api/v1/approvals?status=pending"),
        this.api("/api/v1/events/recent?limit=10"),
      ]);
      this.status = status;
      this.runs = runsData.runs || [];
      this.approvals = ap.approvals || [];
      this.events = ev.events || [];
      this.error = null;
    } catch (err) {
      this.error = String(err);
    } finally {
      this.loading = false;
      cx.notify();
    }
  }

  triggerAction(cx, path, body = {}) {
    this._actionTask = cx.spawn(async (taskCx) => {
      try {
        await this.api(path, "POST", body);
        await this.refresh(taskCx);
      } catch (err) {
        this.error = String(err);
        taskCx.notify();
      }
    });
  }

  statusColor(t, status) {
    const s = String(status || "").toLowerCase();
    if (["running", "working", "in_progress", "queued", "pending"].includes(s)) return t.working;
    if (["failed", "error", "rejected", "cancelled", "timed_out", "blocked"].includes(s)) return t.blocked;
    if (["completed", "published", "succeeded", "done", "merged", "ok"].includes(s)) return t.done;
    return t.muted;
  }

  render(cx) {
    const t = theme();
    const paused = Boolean(this.status?.budgets?.global_paused);
    const cost = Number(this.status?.budgets?.global_daily_cost_usd ?? 0).toFixed(3);
    const projects = this.status?.projects || [];

    const btn = (id, label, onClick, danger = false) =>
      div()
        .id(id)
        .flex_none()
        .px(9)
        .py(4)
        .rounded(6)
        .bg(danger ? t.blocked : t.raised)
        .border_1()
        .border_color(danger ? t.blocked : t.border)
        .text_size(11.5)
        .font_medium()
        .text_color(t.foreground)
        .hover((s) => s.bg(danger ? t.blocked : t.hover))
        .cursor_pointer()
        .on_click(onClick)
        .child(label);

    const sectionTitle = (label, count) =>
      h_flex()
        .w_full()
        .min_w(0)
        .items_center()
        .gap(6)
        .child(div().text_size(11).font_medium().text_color(t.dim).child(label))
        .child(div().text_size(10.5).text_color(t.muted).child(String(count)));

    return v_flex()
      .id("autofixer-panel")
      .size_full()
      .min_h(0)
      .overflow_hidden()
      .bg(t.background)
      .text_color(t.foreground)
      .child(
        v_flex()
          .flex_none()
          .w_full()
          .min_w(0)
          .gap(8)
          .px(12)
          .pt(10)
          .pb(10)
          .border_b_1()
          .border_color(t.border)
          .child(
            h_flex()
              .w_full()
              .min_w(0)
              .items_center()
              .gap(6)
              .child(div().size(8).rounded_full().flex_none().bg(paused ? t.blocked : t.done))
              .child(div().min_w(0).truncate().text_size(13.5).font_semibold().child("Autofixer"))
              .child(
                div()
                  .flex_none()
                  .px(6)
                  .py(1)
                  .rounded(4)
                  .bg(t.raised)
                  .border_1()
                  .border_color(paused ? t.blocked : t.border)
                  .text_size(10)
                  .font_medium()
                  .text_color(paused ? t.blocked : t.done)
                  .child(paused ? "PAUSED" : "ACTIVE")
              )
              .child(div().flex_1().min_w(0))
              .child(div().flex_none().text_size(11.5).text_color(t.muted).child(`$${cost}`))
          )
          .child(
            h_flex()
              .w_full()
              .min_w(0)
              .gap(6)
              .items_center()
              .child(
                btn("af-refresh", this.loading ? "..." : "Refresh", (_ev, clickCx) => {
                  this._actionTask = clickCx.spawn(async (taskCx) => {
                    await this.refresh(taskCx);
                  });
                })
              )
              .child(btn("af-poll", "Poll", (_ev, clickCx) => this.triggerAction(clickCx, "/api/v1/control/poll")))
              .child(div().flex_1().min_w(0))
              .child(
                btn(
                  "af-toggle-pause",
                  paused ? "Resume" : "Pause",
                  (_ev, clickCx) =>
                    this.triggerAction(
                      clickCx,
                      paused ? "/api/v1/control/resume" : "/api/v1/control/pause",
                      { reason: "herdr" }
                    ),
                  !paused
                )
              )
          )
      )
      .when(Boolean(this.error), (el) =>
        el.child(
          div()
            .flex_none()
            .mx(12)
            .mt(8)
            .px(8)
            .py(6)
            .rounded(6)
            .bg(t.raised)
            .border_1()
            .border_color(t.blocked)
            .min_w(0)
            .whitespace_normal()
            .text_size(11)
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
          .px(12)
          .py(10)
          .gap(12)
          .overflow_y_scrollbar()
          .mode("hover")
          .child(
            v_flex()
              .w_full()
              .min_w(0)
              .flex_none()
              .gap(5)
              .child(sectionTitle("Projects", projects.length))
              .when(projects.length === 0, (el) =>
                el.child(div().px(2).text_size(11).text_color(t.dim).child("No projects configured"))
              )
              .children(
                projects.map((p) => {
                  const reposText = (p.repos || []).join(", ");
                  return v_flex()
                    .w_full()
                    .min_w(0)
                    .gap(3)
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
                        .child(div().size(6).rounded_full().flex_none().bg(p.paused ? t.blocked : t.done))
                        .child(
                          div()
                            .flex_1()
                            .min_w(0)
                            .truncate()
                            .text_size(12)
                            .font_medium()
                            .tooltip(p.id)
                            .child(p.id)
                        )
                        .child(
                          div()
                            .flex_none()
                            .px(5)
                            .py(1)
                            .rounded(4)
                            .bg(t.hover)
                            .text_size(10)
                            .text_color(t.dim)
                            .child(p.tracker_type)
                        )
                        .child(
                          div()
                            .flex_none()
                            .text_size(10.5)
                            .text_color(p.paused ? t.blocked : t.done)
                            .child(p.paused ? "paused" : "ok")
                        )
                    )
                    .when(Boolean(reposText), (el) =>
                      el.child(
                        div()
                          .w_full()
                          .min_w(0)
                          .pl(12)
                          .whitespace_normal()
                          .text_size(10.5)
                          .text_color(t.dim)
                          .child(reposText)
                      )
                    );
                })
              )
          )
          .child(
            v_flex()
              .w_full()
              .min_w(0)
              .flex_none()
              .gap(5)
              .child(sectionTitle("Recent Runs", this.runs.length))
              .when(this.runs.length === 0, (el) =>
                el.child(div().px(2).text_size(11).text_color(t.dim).child("No runs yet"))
              )
              .children(
                this.runs.slice(0, 8).map((r) => {
                  const runLabel = `${r.project_id}/${r.task_key}`;
                  const runColor = this.statusColor(t, r.status);
                  const runCost = `$${Number(r.cost_usd || 0).toFixed(2)}`;
                  return v_flex()
                    .w_full()
                    .min_w(0)
                    .gap(2)
                    .px(8)
                    .py(5)
                    .rounded(6)
                    .bg(t.raised)
                    .child(
                      h_flex()
                        .w_full()
                        .min_w(0)
                        .items_center()
                        .gap(6)
                        .child(div().size(6).rounded_full().flex_none().bg(runColor))
                        .child(
                          div()
                            .flex_1()
                            .min_w(0)
                            .truncate()
                            .text_size(11.5)
                            .tooltip(runLabel)
                            .child(runLabel)
                        )
                        .child(div().flex_none().text_size(10.5).text_color(runColor).child(r.status || "-"))
                        .child(div().flex_none().text_size(10.5).text_color(t.dim).child(runCost))
                    )
                    .when(Boolean(r.branch), (el) =>
                      el.child(
                        div()
                          .w_full()
                          .min_w(0)
                          .pl(12)
                          .truncate()
                          .text_size(10)
                          .text_color(t.dim)
                          .tooltip(r.branch)
                          .child(r.branch)
                      )
                    )
                    .when(Boolean(r.human_summary), (el) => {
                      const hasPrs = Boolean(r.pr_urls && Object.keys(r.pr_urls).length);
                      const cleanSummary = hasPrs ? this.stripPrBlock(r.human_summary) : r.human_summary;
                      if (!cleanSummary) return el;
                      return el.child(
                        div()
                          .w_full()
                          .min_w(0)
                          .pl(12)
                          .whitespace_normal()
                          .text_size(10.5)
                          .text_color(t.muted)
                          .child(cleanSummary)
                      );
                    })
                    .when(Boolean(r.pr_urls && Object.keys(r.pr_urls).length), (el) =>
                      el.children(
                        Object.entries(r.pr_urls)
                          .sort()
                          .map(([alias, rawUrl]) => {
                            const url = String(rawUrl || "");
                            const key = `${r.run_id}:${alias}`;
                            const copied = this._copiedKey === key;
                            return h_flex()
                              .w_full()
                              .min_w(0)
                              .pl(12)
                              .items_center()
                              .gap(6)
                              .child(
                                div()
                                  .id(`af-pr-open-${key}`)
                                  .flex_1()
                                  .min_w(0)
                                  .px(6)
                                  .py(2)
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
                                    if (url.startsWith("https://") || url.startsWith("http://")) {
                                      clickCx.open_url(url);
                                    }
                                  })
                                  .child(`PR ${alias} ↗`)
                              )
                              .child(
                                div()
                                  .id(`af-pr-copy-${key}`)
                                  .flex_none()
                                  .px(6)
                                  .py(2)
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
                    )
                    .when(
                      Boolean(r.status === "published" && r.pr_urls && Object.keys(r.pr_urls).length),
                      (el) => {
                        const ms = this._mergeState[r.run_id];
                        if (!ms) {
                          return el.child(
                            h_flex()
                              .w_full()
                              .pl(12)
                              .pt(2)
                              .gap(6)
                              .child(
                                btn(`af-merge-ask-${r.run_id}`, "Merge PRs", (_ev, clickCx) =>
                                  this.requestMergePreflight(clickCx, r.run_id)
                                )
                              )
                          );
                        }
                        const pre = ms.preflight;
                        const orderTxt = pre && Array.isArray(pre.order) ? pre.order.join(" -> ") : "";
                        const blockers = pre && Array.isArray(pre.blockers) ? pre.blockers : [];
                        return el.child(
                          v_flex()
                            .w_full()
                            .min_w(0)
                            .pl(12)
                            .pt(3)
                            .gap(4)
                            .when(Boolean(ms.loading), (b) =>
                              b.child(div().text_size(10.5).text_color(t.working).child("Checking conflicts & PR status..."))
                            )
                            .when(Boolean(!ms.loading && orderTxt), (b) =>
                              b.child(
                                div()
                                  .whitespace_normal()
                                  .text_size(10.5)
                                  .text_color(t.foreground)
                                  .child(`Merge order: ${orderTxt}`)
                              )
                            )
                            .when(Boolean(!ms.loading && (ms.error || blockers.length)), (b) =>
                              b.child(
                                div()
                                  .whitespace_normal()
                                  .text_size(10.5)
                                  .text_color(t.blocked)
                                  .child(ms.error || blockers.join("; "))
                              )
                            )
                            .when(Boolean(!ms.loading), (b) =>
                              b.child(
                                h_flex()
                                  .gap(6)
                                  .when(Boolean(pre && pre.ready), (row) =>
                                    row.child(
                                      btn(
                                        `af-merge-confirm-${r.run_id}`,
                                        "Confirm Merge",
                                        (_ev, clickCx) => this.confirmMerge(clickCx, r.run_id),
                                        true
                                      )
                                    )
                                  )
                                  .child(
                                    btn(`af-merge-cancel-${r.run_id}`, "Cancel", (_ev, clickCx) => {
                                      delete this._mergeState[r.run_id];
                                      clickCx.notify();
                                    })
                                  )
                              )
                            )
                        );
                      }
                    );
                })
              )
          )
          .child(
            v_flex()
              .w_full()
              .min_w(0)
              .flex_none()
              .gap(5)
              .child(sectionTitle("Recent Events", this.events.length))
              .when(this.events.length === 0, (el) =>
                el.child(div().px(2).text_size(11).text_color(t.dim).child("No events yet"))
              )
              .children(
                this.events.slice(0, 8).map((e) => {
                  const timeStr = (e.occurred_at || "").slice(11, 19);
                  const target = e.task_key || e.project_id || "-";
                  const msg = `[${target}] ${e.stage}:${e.state}`;
                  const evColor = this.statusColor(t, e.state);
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
                        .text_color(evColor === t.done ? t.muted : evColor)
                        .tooltip(`${timeStr} ${msg}`)
                        .child(msg)
                    );
                })
              )
          )
          .child(
            v_flex()
              .w_full()
              .min_w(0)
              .flex_none()
              .gap(5)
              .child(sectionTitle("Pending Approvals", this.approvals.length))
              .when(this.approvals.length === 0, (el) =>
                el.child(div().px(2).text_size(11).text_color(t.dim).child("No pending approvals"))
              )
              .children(
                this.approvals.map((ap) =>
                  v_flex()
                    .w_full()
                    .min_w(0)
                    .gap(6)
                    .px(8)
                    .py(6)
                    .rounded(6)
                    .bg(t.raised)
                    .border_1()
                    .border_color(t.border)
                    .child(
                      div()
                        .w_full()
                        .min_w(0)
                        .whitespace_normal()
                        .text_size(11.5)
                        .font_medium()
                        .child(`${ap.project_id}${ap.task_key ? ` · ${ap.task_key}` : ""} (${ap.kind})`)
                    )
                    .when(Boolean(ap.human_summary), (el) =>
                      el.child(
                        div()
                          .w_full()
                          .min_w(0)
                          .whitespace_normal()
                          .text_size(10.5)
                          .text_color(t.muted)
                          .child(ap.human_summary)
                      )
                    )
                    .child(
                      h_flex()
                        .w_full()
                        .gap(6)
                        .justify_end()
                        .child(
                          btn(`ap-ok-${ap.approval_id}`, "Approve", (_ev, clickCx) =>
                            this.triggerAction(clickCx, `/api/v1/approvals/${ap.approval_id}/approve`)
                          )
                        )
                        .child(
                          btn(
                            `ap-no-${ap.approval_id}`,
                            "Reject",
                            (_ev, clickCx) => this.triggerAction(clickCx, `/api/v1/approvals/${ap.approval_id}/reject`),
                            true
                          )
                        )
                    )
                )
              )
          )
      );
  }
}
