(() => {
  const $ = (id) => document.getElementById(id);
  const STORAGE_KEY = "autofixer_bearer_token";
  const token = () => $("token").value.trim();
  let sseAbort = null;
  let pollTimer = null;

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

  async function api(path, method = "GET", body = null) {
    const t = token();
    if (!t) throw new Error("Enter Bearer token and click Connect");
    const headers = { Authorization: "Bearer " + t };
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
      div.className = "item item-col";
      const header = document.createElement("div");
      header.className = "item-head";
      const title = document.createElement("span");
      const cost = typeof run.cost_usd === "number" ? ` $${run.cost_usd.toFixed(3)}` : "";
      const strong = document.createElement("strong");
      strong.textContent = `${run.project_id}/${run.task_key}`;
      title.append(strong, document.createTextNode(` [${run.status}]${cost}${run.branch ? " · " + run.branch : ""}`));
      const btn = document.createElement("button");
      btn.textContent = "Diff";
      btn.onclick = async () => {
        const diff = await api(`/api/v1/runs/${encodeURIComponent(run.run_id)}/diff`);
        $("diffBox").textContent = diff.diff || "(no diff recorded)";
      };
      header.append(title, btn);
      div.appendChild(header);
      const hasPrs = Boolean(run.pr_urls && Object.keys(run.pr_urls).length);
      if (run.human_summary) {
        const cleanSummary = hasPrs
          ? String(run.human_summary).replace(/\n?PR:\n(?:- [^\n]+\n?)*/g, "").trim()
          : run.human_summary;
        if (cleanSummary) {
          const summary = document.createElement("div");
          summary.className = "summary";
          summary.textContent = cleanSummary;
          div.appendChild(summary);
        }
      }
      if (hasPrs) {
        const prRow = document.createElement("div");
        prRow.className = "pr-links";
        for (const [alias, url] of Object.entries(run.pr_urls).sort()) {
          if (typeof url === "string" && (url.startsWith("https://") || url.startsWith("http://"))) {
            const chip = document.createElement("span");
            chip.className = "pr-chip";
            const a = document.createElement("a");
            a.href = url;
            a.target = "_blank";
            a.rel = "noopener noreferrer";
            a.title = url;
            a.textContent = `PR: ${alias} ↗`;
            const cp = document.createElement("button");
            cp.type = "button";
            cp.className = "copy-btn";
            cp.textContent = "Copy";
            cp.onclick = async () => {
              try {
                await navigator.clipboard.writeText(url);
                cp.textContent = "Copied";
                setTimeout(() => { cp.textContent = "Copy"; }, 1500);
              } catch (_) {}
            };
            chip.append(a, cp);
            prRow.appendChild(chip);
          }
        }
        if (prRow.childNodes.length) div.appendChild(prRow);
      }
      runsBox.appendChild(div);
    }

    const apBox = $("approvalsBox");
    apBox.innerHTML = approvalsData.approvals.length ? "" : "None";
    for (const ap of approvalsData.approvals) {
      const div = document.createElement("div");
      div.className = "item item-col";
      const header = document.createElement("div");
      header.className = "item-head";
      const title = document.createElement("strong");
      const tk = ap.task_key ? ` · ${ap.task_key}` : "";
      title.textContent = `${ap.project_id}${tk} (${ap.kind})`;
      const actions = document.createElement("div");
      actions.className = "row";
      const ok = document.createElement("button");
      ok.textContent = "Approve";
      ok.onclick = async () => { await api(`/api/v1/approvals/${ap.approval_id}/approve`, "POST", {}); await refresh(); };
      const no = document.createElement("button");
      no.className = "danger";
      no.textContent = "Reject";
      no.onclick = async () => { await api(`/api/v1/approvals/${ap.approval_id}/reject`, "POST", {}); await refresh(); };
      actions.append(ok, no);
      header.append(title, actions);
      div.appendChild(header);
      if (ap.human_summary) {
        const summary = document.createElement("div");
        summary.className = "summary";
        summary.textContent = ap.human_summary;
        div.appendChild(summary);
      }
      apBox.appendChild(div);
    }

    $("eventsBox").textContent = (eventsData.events || [])
      .map((e) => `${e.occurred_at} [${e.project_id || "-"}] ${e.task_key || ""} ${e.stage}:${e.state} ${JSON.stringify(e.details)}`)
      .join("\n");
  }

  function startAutoRefresh() {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(() => {
      if (token()) refresh().catch(() => {});
    }, 5000);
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
              const line = `${ev.occurred_at} [${ev.project_id || "-"}] ${ev.task_key || ""} ${ev.stage}:${ev.state} ${JSON.stringify(ev.details)}`;
              $("eventsBox").textContent = line + "\n" + $("eventsBox").textContent;
              refresh().catch(() => {});
            }
          }
        }
      }
    } catch (_) {}
  }

  function connect() {
    const t = token();
    if (t) localStorage.setItem(STORAGE_KEY, t);
    refresh()
      .then(() => {
        startAutoRefresh();
        startSse();
      })
      .catch((e) => ($("statusBox").textContent = String(e)));
  }

  $("connectBtn").onclick = connect;
  $("pollBtn").onclick = () => api("/api/v1/control/poll", "POST", {}).then(refresh).catch((e) => ($("statusBox").textContent = String(e)));
  $("pauseBtn").onclick = () => api("/api/v1/control/pause", "POST", { reason: "web-ui" }).then(refresh).catch((e) => ($("statusBox").textContent = String(e)));
  $("resumeBtn").onclick = () => api("/api/v1/control/resume", "POST", {}).then(refresh).catch((e) => ($("statusBox").textContent = String(e)));
  $("sendIdeaBtn").onclick = () => {
    const text = $("ideaText").value.trim();
    const project_id = $("ideaProject").value.trim();
    if (!text) return;
    api("/api/v1/intake", "POST", { source: "web-ui", text, project_id }).then(() => {
      $("ideaText").value = "";
      refresh();
    }).catch((e) => ($("statusBox").textContent = String(e)));
  };

  loadInitialToken();
  if (token()) connect();
})();
