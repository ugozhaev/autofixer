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
    this._loopTask = null;
    this._actionTask = null;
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

  render(cx) {
    const t = theme();
    const paused = Boolean(this.status?.budgets?.global_paused);
    const cost = Number(this.status?.budgets?.global_daily_cost_usd ?? 0).toFixed(3);
    const projects = this.status?.projects || [];

    const btn = (id, label, onClick, danger = false) =>
      div()
        .id(id)
        .px(8)
        .py(4)
        .rounded(5)
        .bg(danger ? t.blocked : t.raised)
        .border_1()
        .border_color(t.border)
        .text_size(11.5)
        .text_color(t.foreground)
        .on_click(onClick)
        .child(label);

    return v_flex()
      .size_full()
      .p(12)
      .gap(10)
      .bg(t.background)
      .text_color(t.foreground)
      .child(
        h_flex()
          .gap(8)
          .items_center()
          .child(div().text_size(14).child(`Autofixer · ${paused ? "PAUSED" : "ACTIVE"} · $${cost}`))
          .child(div().flex_1())
          .child(
            btn("af-refresh", this.loading ? "..." : "Refresh", (_ev, clickCx) => {
              this._actionTask = clickCx.spawn(async (taskCx) => {
                await this.refresh(taskCx);
              });
            })
          )
          .child(btn("af-poll", "Poll", (_ev, clickCx) => this.triggerAction(clickCx, "/api/v1/control/poll")))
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
      .when(Boolean(this.error), (el) =>
        el.child(div().text_size(11.5).text_color(t.blocked).child(`Error: ${this.error}`))
      )
      .child(
        v_flex()
          .gap(4)
          .child(div().text_size(11).text_color(t.muted).child(`Projects (${projects.length})`))
          .children(
            projects.map((p) =>
              h_flex()
                .gap(8)
                .px(8)
                .py(5)
                .rounded(5)
                .bg(t.raised)
                .child(div().text_size(12).child(`${p.id} [${p.tracker_type}]`))
                .child(div().text_size(11).text_color(t.muted).child(p.repos.join(", ")))
                .child(div().flex_1())
                .child(div().text_size(11).text_color(p.paused ? t.blocked : t.muted).child(p.paused ? "paused" : "ok"))
            )
          )
      )
      .child(
        v_flex()
          .gap(4)
          .child(div().text_size(11).text_color(t.muted).child(`Recent Runs (${this.runs.length})`))
          .children(
            this.runs.slice(0, 6).map((r) =>
              h_flex()
                .gap(8)
                .px(8)
                .py(4)
                .rounded(5)
                .bg(t.raised)
                .child(div().text_size(11.5).child(`${r.project_id}/${r.task_key}`))
                .child(div().text_size(11).text_color(t.muted).child(`[${r.status}]`))
                .child(div().flex_1())
                .child(div().text_size(11).text_color(t.muted).child(r.branch || `$${Number(r.cost_usd || 0).toFixed(2)}`))
            )
          )
      )
      .child(
        v_flex()
          .gap(4)
          .child(div().text_size(11).text_color(t.muted).child(`Recent Events (${this.events.length})`))
          .children(
            this.events.slice(0, 6).map((e) =>
              div()
                .px(8)
                .py(3)
                .rounded(4)
                .bg(t.raised)
                .text_size(10.5)
                .text_color(t.muted)
                .child(`${(e.occurred_at || "").slice(11, 19)} [${e.task_key || e.project_id || "-"}] ${e.stage}:${e.state}`)
            )
          )
      )
      .child(
        v_flex()
          .gap(4)
          .child(div().text_size(11).text_color(t.muted).child(`Pending Approvals (${this.approvals.length})`))
          .children(
            this.approvals.map((ap) =>
              h_flex()
                .gap(6)
                .items_center()
                .px(8)
                .py(5)
                .rounded(5)
                .bg(t.raised)
                .child(div().text_size(12).child(`${ap.project_id}: ${ap.kind}`))
                .child(div().flex_1())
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
      );
  }
}
