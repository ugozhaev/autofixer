(() => {
  const $ = (id) => document.getElementById(id);
  const token = () => $("token").value.trim();
  let sseAbort = null;

  async function api(path, method = "GET", body = null) {
    const headers = { Authorization: "Bearer " + token() };
    if (body !== null) headers["Content-Type"] = "application/json";
    if (method === "POST") headers["Idempotency-Key"] = "web-" + Date.now() + "-" + Math.random().toString(36).slice(2);
    const resp = await fetch(path, { method, headers, body: body ? JSON.stringify(body) : null });
    if (!resp.ok) throw new Error(await resp.text());
    return resp.json();
  }

  async function refresh() {
    const [status, runsData, approvalsData, eventsData] = await Promise.all([
      api("/api/v1/status"),
      api("/api/v1/runs?limit=20"),
      api("/api/v1/approvals?status=pending"),
      api("/api/v1/events/recent?limit=25"),
    ]);
    $("statusBox").textContent = JSON.stringify(status, null, 2);

    const runsBox = $("runsBox");
    runsBox.innerHTML = runsData.runs.length ? "" : "No runs yet";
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

    $("eventsBox").textContent = (eventsData.events || [])
      .map((e) => `${e.occurred_at} [${e.project_id || "-"}] ${e.stage}:${e.state} ${JSON.stringify(e.details)}`)
      .join("\n");
  }

  async function startSse() {
    if (sseAbort) sseAbort.abort();
    sseAbort = new AbortController();
    try {
      const resp = await fetch("/api/v1/events", {
        headers: { Authorization: "Bearer " + token() },
        signal: sseAbort.signal,
      });
      if (!resp.ok || !resp.body) return;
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
          for (const chunk of parts) {
            const dataLine = chunk.split("\n").find((l) => l.startsWith("data:"));
            if (dataLine) {
              const ev = JSON.parse(dataLine.slice(5));
              const line = `${ev.occurred_at} [${ev.project_id || "-"}] ${ev.stage}:${ev.state} ${JSON.stringify(ev.details)}`;
              $("eventsBox").textContent = line + "\n" + $("eventsBox").textContent;
              refresh().catch(() => {});
            }
          }
        }
      }
    } catch (_) {}
  }

  $("connectBtn").onclick = () => {
    refresh().then(() => startSse()).catch((e) => ($("statusBox").textContent = String(e)));
  };
  $("pollBtn").onclick = () => api("/api/v1/control/poll", "POST", {}).then(refresh).catch((e) => ($("statusBox").textContent = String(e)));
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
