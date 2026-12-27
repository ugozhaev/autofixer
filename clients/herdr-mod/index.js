// Optional standalone Herdr Desktop (gpui-kit) mod consuming Autofixer Control API (/api/v1/*).
// Configure AUTOFIXER_CONTROL_URL and AUTOFIXER_CONTROL_TOKEN in your Herdr environment/props.

const DEFAULT_URL = "http://127.0.0.1:8420";

export default function autofixerMod(ctx) {
  const baseUrl = (ctx.props && ctx.props.url) || DEFAULT_URL;
  const token = (ctx.props && ctx.props.token) || "";
  const state = ctx.state({ status: null, approvals: [], error: null });

  async function api(path, method = "GET", body = null) {
    const headers = { Authorization: `Bearer ${token}` };
    if (body) headers["Content-Type"] = "application/json";
    if (method === "POST") headers["Idempotency-Key"] = `herdr-${Date.now()}`;
    const res = await ctx.fetch(`${baseUrl}${path}`, {
      method,
      headers,
      body: body ? JSON.stringify(body) : undefined,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }

  async function refresh() {
    try {
      const [status, ap] = await Promise.all([
        api("/api/v1/status"),
        api("/api/v1/approvals?status=pending"),
      ]);
      state.set({ status, approvals: ap.approvals || [], error: null });
    } catch (err) {
      state.set({ ...state.get(), error: String(err) });
    }
  }

  ctx.onMount(() => {
    refresh();
  });

  return () => {
    const { status, approvals, error } = state.get();
    const paused = status && status.budgets && status.budgets.global_paused;
    const cost = status && status.budgets ? status.budgets.global_daily_cost_usd : 0;
    return ctx.ui.div({ flex: "col", gap: 6, padding: 8 }, [
      ctx.ui.text(`Autofixer · ${paused ? "PAUSED" : "ACTIVE"} · $${cost}`),
      error ? ctx.ui.text(`Error: ${error}`) : null,
      ctx.ui.div({ flex: "row", gap: 6 }, [
        ctx.ui.button("Refresh", () => refresh()),
        ctx.ui.button(paused ? "Resume" : "Pause", async () => {
          await api(paused ? "/api/v1/control/resume" : "/api/v1/control/pause", "POST", {});
          await refresh();
        }),
      ]),
      ...approvals.map((ap) =>
        ctx.ui.div({ flex: "row", gap: 4 }, [
          ctx.ui.text(`${ap.project_id}: ${ap.kind}`),
          ctx.ui.button("Approve", async () => {
            await api(`/api/v1/approvals/${ap.approval_id}/approve`, "POST", {});
            await refresh();
          }),
          ctx.ui.button("Reject", async () => {
            await api(`/api/v1/approvals/${ap.approval_id}/reject`, "POST", {});
            await refresh();
          }),
        ])
      ),
    ]);
  };
}
