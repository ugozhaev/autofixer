// Optional standalone Herdr Desktop (gpui-kit) panel consuming Autofixer Control API (/api/v1/*).
import { View, div } from "gpui-kit";
import { h_flex, v_flex } from "gpui-base";
import { checking, home, props, readTextFile, theme } from "herdr";

const DEFAULT_URL = "http://127.0.0.1:8420";

function parseControlToken(text) {
  if (!text) return "";
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    if (line.startsWith("AUTOFIXER_CONTROL_TOKEN=")) {
      return line.slice("AUTOFIXER_CONTROL_TOKEN=".length).trim();
    }
    if (line.startsWith("AUTOFIXER_READ_TOKEN=")) {
      return line.slice("AUTOFIXER_READ_TOKEN=".length).trim();
    }
  }
  return "";
}

export default class AutofixerPanel extends View {
  constructor() {
    super();
    this.status = null;
    this.approvals = [];
    this.error = null;
    this.token = "";
    this.loading = false;
    if (!checking()) {
      this.bootstrap();
    }
  }

  baseUrl() {
    return (props()?.url || DEFAULT_URL).replace(/\/$/, "");
  }

  async bootstrap() {
    const pToken = props()?.token;
    if (pToken) {
      this.token = String(pToken);
    } else {
      try {
        const envText = await readTextFile(`${home()}/.config/autofixer/control.env`);
        this.token = parseControlToken(envText);
      } catch (_) {}
    }
    await this.refresh();
  }

  async api(path, method = "GET", body = null) {
    const headers = { Authorization: `Bearer ${this.token}` };
    if (body !== null) headers["Content-Type"] = "application/json";
    if (method === "POST") headers["Idempotency-Key"] = `herdr-${Date.now()}`;
    const res = await fetch(`${this.baseUrl()}${path}`, {
      method,
      headers,
      body: body !== null ? JSON.stringify(body) : undefined,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }

  async refresh() {
    this.loading = true;
    this.notify();
    try {
      const [status, ap] = await Promise.all([
        this.api("/api/v1/status"),
        this.api("/api/v1/approvals?status=pending"),
      ]);
      this.status = status;
      this.approvals = ap.approvals || [];
      this.error = null;
    } catch (err) {
      this.error = String(err);
    } finally {
      this.loading = false;
      this.notify();
    }
  }

  async postAndRefresh(path, body = {}) {
    try {
      await this.api(path, "POST", body);
      await this.refresh();
    } catch (err) {
      this.error = String(err);
      this.notify();
    }
  }

  render() {
    const t = theme();
    const paused = Boolean(this.status?.budgets?.global_paused);
    const cost = this.status?.budgets?.global_daily_cost_usd ?? 0;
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
          .child(btn("af-refresh", this.loading ? "..." : "Refresh", () => this.refresh()))
          .child(btn("af-poll", "Poll", () => this.postAndRefresh("/api/v1/control/poll")))
          .child(
            btn(
              "af-toggle-pause",
              paused ? "Resume" : "Pause",
              () => this.postAndRefresh(paused ? "/api/v1/control/resume" : "/api/v1/control/pause", { reason: "herdr" }),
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
                .child(btn(`ap-ok-${ap.approval_id}`, "Approve", () => this.postAndRefresh(`/api/v1/approvals/${ap.approval_id}/approve`)))
                .child(btn(`ap-no-${ap.approval_id}`, "Reject", () => this.postAndRefresh(`/api/v1/approvals/${ap.approval_id}/reject`), true))
            )
          )
      );
  }
}
