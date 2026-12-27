(() => {
  const $ = (id) => document.getElementById(id);
  const token = () => $("token").value.trim();

  async function api(path, method = "GET", body = null) {
    const headers = { Authorization: "Bearer " + token() };
    if (body !== null) headers["Content-Type"] = "application/json";
    if (method === "POST") headers["Idempotency-Key"] = "web-" + Date.now() + "-" + Math.random().toString(36).slice(2);
    const resp = await fetch(path, { method, headers, body: body ? JSON.stringify(body) : null });
    if (!resp.ok) throw new Error(await resp.text());
    return resp.json();
  }

  async function refresh() {
    const [status, runsData, approvalsData] = await Promise.all([
      api("/api/v1/status"),
      api("/api/v1/runs?limit=20"),
      api("/api/v1/approvals?status=pending"),
    ]);
    $("statusBox").textContent = JSON.stringify(status, null, 2);

    const runsBox = $("runsBox");
    runsBox.innerHTML = "";
    for (const run of runsData.runs) {
      const div = document.createElement("div");
      div.className = "item";
      div.innerHTML = `<span><strong>${run.project_id}/${run.task_key}</strong> [${run.status}] ${run.branch || ""}</span>`;
      const btn = document.createElement("button");
      btn.textContent = "Diff";
      btn.onclick = async () => {
        const diff = await api(`/api/v1/runs/${encodeURIComponent(run.run_id)}/diff`);
        $("diffBox").textContent = diff.diff || "(no diff recorded)";
      };
      div.appendChild(btn);
      runsBox.appendChild(div);
    }

    const apBox = $("approvalsBox");
    apBox.innerHTML = approvalsData.approvals.length ? "" : "None";
    for (const ap of approvalsData.approvals) {
      const div = document.createElement("div");
      div.className = "item";
      div.innerHTML = `<span>${ap.project_id}: ${ap.kind} (${ap.approval_id.slice(0, 8)})</span>`;
      const ok = document.createElement("button");
      ok.textContent = "Approve";
      ok.onclick = async () => { await api(`/api/v1/approvals/${ap.approval_id}/approve`, "POST", {}); await refresh(); };
      const no = document.createElement("button");
      no.className = "danger";
      no.textContent = "Reject";
      no.onclick = async () => { await api(`/api/v1/approvals/${ap.approval_id}/reject`, "POST", {}); await refresh(); };
      div.append(ok, no);
      apBox.appendChild(div);
    }
  }

  $("connectBtn").onclick = () => refresh().catch((e) => ($("statusBox").textContent = String(e)));
  $("pauseBtn").onclick = () => api("/api/v1/control/pause", "POST", { reason: "web-ui" }).then(refresh);
  $("resumeBtn").onclick = () => api("/api/v1/control/resume", "POST", {}).then(refresh);
  $("sendIdeaBtn").onclick = () => {
    const text = $("ideaText").value.trim();
    const project_id = $("ideaProject").value.trim();
    if (!text) return;
    api("/api/v1/intake", "POST", { source: "web-ui", text, project_id }).then(() => {
      $("ideaText").value = "";
      refresh();
    });
  };
})();
