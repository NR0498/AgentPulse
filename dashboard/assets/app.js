const AI_STORAGE_KEY = "agentpulse_ai_config";

function loadSavedAiConfig() {
  try {
    const raw = sessionStorage.getItem(AI_STORAGE_KEY);
    return raw ? JSON.parse(raw) : { provider: "policy", apiKey: "", model: "", baseUrl: "" };
  } catch {
    return { provider: "policy", apiKey: "", model: "", baseUrl: "" };
  }
}

const state = {
  mainTab: "live",
  view: "tasks",
  snippetLang: "js",
  catalog: [],
  providers: [],
  tasks: [],
  decisions: [],
  monitors: [],
  autopilot: { enabled: false, min_confidence: 0.85, autonomous_decisions: 0 },
  alerts: { channel: "none", webhook_configured: false, webhook_preview: "", notify_on_failure: true, notify_on_escalate: true, notify_on_auto_heal: false },
  auth: { clerk_enabled: false, publishable_key: "", frontend_api: "", require_auth: false },
  clerkInstance: null,
  clerkUser: null,
  aiConfig: loadSavedAiConfig(),
  serverAiLabel: "free-built-in",
  selectedTaskType: "",
  apiKey: sessionStorage.getItem("agentpulse_api_key") || "",
};

const SCENARIO_META = {
  network_sync: {
    title: "Sync Store Inventory",
    badge: "Auto-Retry",
    summary: "Simulates a supplier API timing out temporarily during a stock sync.",
    outcome: "AI sees a temporary timeout and safely retries until the sync completes.",
  },
  data_validation: {
    title: "Check Customer List",
    badge: "Repair & Retry",
    summary: "Simulates an imported customer row missing a required email field.",
    outcome: "AI spots the bad input, applies a safe bounded repair, and re-runs the check.",
  },
  report_generation: {
    title: "Monthly PDF Export",
    badge: "Bigger Server",
    summary: "Simulates a 75,000-row report crashing a standard worker's memory limit.",
    outcome: "AI reassigns the heavy job to a high-memory worker queue instead of failing again.",
  },
  flaky_api: {
    title: "Payment Webhook",
    badge: "Auto-Retry",
    summary: "Simulates a payment gateway returning a temporary 503 outage.",
    outcome: "AI recognizes the transient 503 error and retries until accepted.",
  },
  clean_dataset: {
    title: "Corrupted Backup",
    badge: "Quarantine",
    summary: "Simulates a damaged archive with a broken checksum that cannot be fixed.",
    outcome: "AI quarantines the job into a safe box so it never wastes retries.",
  },
  url_health_check: {
    title: "Live Website Check",
    badge: "Real URL",
    summary: "Performs a real HTTP health check on any public website or API endpoint.",
    outcome: "If it returns 503/timeout, AI recommends retrying; if 404, AI flags it for quarantine.",
  },
  github_ci_check: {
    title: "GitHub Actions CI",
    badge: "Real CI",
    summary: "Checks the latest live GitHub Actions workflow run for any public repository.",
    outcome: "If a build fails, AI reads the failing job/step names and alerts your team.",
  },
  external_incident: {
    title: "Live App Webhook",
    badge: "Live App",
    summary: "Incident pushed directly from an external running app.",
    outcome: "AI diagnoses the error and calls your retry_url if Autopilot is ON.",
  },
};

const ACTION_LABELS = {
  RETRY: "Auto-Retry",
  RETRY_WITH_FIX: "Repair & Retry",
  REASSIGN: "Move to Bigger Server",
  ESCALATE: "Alert Human Team",
  DEAD_LETTER: "Safely Quarantine",
};

const STATUS_LABELS = {
  SUCCESS: "Healthy",
  FAILED: "Needs Attention",
  PENDING: "Queued",
  RUNNING: "Running",
  ESCALATED: "Sent to Human",
  DEAD_LETTERED: "Quarantined",
  RESOLVED: "Resolved",
  UNCHECKED: "Not checked",
};

const $ = (selector) => document.querySelector(selector);

function escapeHtml(value = "") {
  return String(value).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function pretty(value) { return JSON.stringify(value, null, 2); }

function ago(value) {
  if (!value) return "never";
  const seconds = Math.max(0, Math.floor((Date.now() - new Date(value).getTime()) / 1000));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  return `${Math.floor(seconds / 3600)}h ago`;
}

function toast(message, error = false) {
  const node = $("#toast");
  node.textContent = message;
  node.className = `toast show${error ? " error" : ""}`;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { node.className = "toast"; }, 4200);
}

function aiHeadersFromConfig(cfg = state.aiConfig) {
  const headers = {};
  if (cfg && cfg.provider && cfg.provider !== "policy") {
    headers["X-AI-Provider"] = cfg.provider;
    if (cfg.apiKey) headers["X-AI-Api-Key"] = cfg.apiKey;
    if (cfg.model) headers["X-AI-Model"] = cfg.model;
    if (cfg.baseUrl) headers["X-AI-Base-Url"] = cfg.baseUrl;
  }
  return headers;
}

function activeAiDisplay() {
  if (state.aiConfig.provider && state.aiConfig.provider !== "policy" && (state.aiConfig.apiKey || state.aiConfig.baseUrl)) {
    const prov = state.providers.find((p) => p.id === state.aiConfig.provider);
    return prov ? `${prov.id.toUpperCase()} · ${state.aiConfig.model || prov.default_model}` : state.aiConfig.provider;
  }
  return state.serverAiLabel === "free-built-in" ? "Free Built-in AI" : state.serverAiLabel;
}

async function getClerkToken() {
  try {
    if (state.clerkInstance && state.clerkInstance.session) {
      return (await state.clerkInstance.session.getToken()) || "";
    }
  } catch {
    return "";
  }
  return "";
}

async function api(path, options = {}) {
  const clerkToken = await getClerkToken();
  const headers = {
    "Content-Type": "application/json",
    ...aiHeadersFromConfig(),
    ...(options.headers || {}),
  };
  if (clerkToken) headers["Authorization"] = `Bearer ${clerkToken}`;
  if (state.apiKey) headers["X-API-Key"] = state.apiKey;
  const response = await fetch(path, { ...options, headers });
  const data = await response.json().catch(() => ({}));
  if (response.status === 401) {
    throw new Error(data.detail || "Authentication required — sign in to continue.");
  }
  if (!response.ok) throw new Error(data.detail || `Request failed (${response.status})`);
  return data;
}

function switchMainTab(tabName) {
  state.mainTab = tabName;
  document.querySelectorAll("[data-main-tab]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.mainTab === tabName);
  });
  ["live", "demo", "history"].forEach((id) => {
    const pane = $(`#pane-${id}`);
    if (pane) pane.hidden = id !== tabName;
  });
}

function webhookSnippetFor(lang) {
  const url = `${window.location.origin}/api/webhooks/incident`;
  if (lang === "python") {
    return `import httpx

httpx.post("${url}", json={
    "app_name": "my-store",
    "job_name": "send_invoice",
    "error_type": "TimeoutError",
    "error_message": "Payment gateway returned 503 Service Unavailable",
    "retry_url": "https://httpbin.org/post",  # optional auto-retry callback
})`;
  }
  if (lang === "curl") {
    return `curl -X POST "${url}" \\
  -H "Content-Type: application/json" \\
  -d '{"app_name":"my-store","job_name":"send_invoice","error_type":"TimeoutError","error_message":"Upstream returned 503 Service Unavailable","retry_url":"https://httpbin.org/post"}'`;
  }
  if (lang === "zapier") {
    return `Action: Webhooks by Zapier → POST
URL: ${url}
Payload Type: JSON
Data:
  app_name:      "my-zap-workflow"
  job_name:      "sync_order"
  error_type:    "ConnectionError"
  error_message: "{{error_message}}"`;
  }
  return `// Next.js / Node.js — inside any catch (err) block
await fetch("${url}", {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({
    app_name: "my-store",
    job_name: "send_invoice",
    error_type: err.name || "RuntimeError",
    error_message: err.message,
    retry_url: "https://httpbin.org/post", // optional auto-retry callback
  }),
});`;
}

function renderWebhookSnippet() {
  const box = $("#webhookSnippet");
  if (box) box.textContent = webhookSnippetFor(state.snippetLang);
  document.querySelectorAll("[data-snippet]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.snippet === state.snippetLang);
  });
}

function updateTopbarButtons() {
  const aiBtn = $("#aiSettingsButton");
  if (aiBtn) {
    const customActive = state.aiConfig.provider !== "policy" && (state.aiConfig.apiKey || state.aiConfig.baseUrl);
    aiBtn.textContent = customActive ? `AI: ${state.aiConfig.provider}` : "AI Model";
    aiBtn.classList.toggle("active", Boolean(customActive));
  }
  const dot = $("#alertDot");
  if (dot) dot.classList.toggle("on", Boolean(state.alerts.webhook_configured));
  const alertsBtn = $("#alertsButton");
  if (alertsBtn) alertsBtn.classList.toggle("active", Boolean(state.alerts.webhook_configured));
}

function renderAlerts() {
  const badge = $("#alertStatusBadge");
  if (badge) {
    badge.textContent = state.alerts.webhook_configured
      ? `${state.alerts.channel.toUpperCase()} connected`
      : "Not connected";
  }
  const urlInput = $("#alertUrlInput");
  if (urlInput && !urlInput.value && state.alerts.webhook_preview) {
    urlInput.placeholder = `Saved: ${state.alerts.webhook_preview}`;
  }
  $("#notifyFailure").checked = Boolean(state.alerts.notify_on_failure);
  $("#notifyEscalate").checked = Boolean(state.alerts.notify_on_escalate);
  $("#notifyAutoHeal").checked = Boolean(state.alerts.notify_on_auto_heal);
}

function friendlyName(taskType) {
  return SCENARIO_META[taskType]?.title || taskType.replaceAll("_", " ");
}

function renderScenarioCards() {
  const grid = $("#scenarioGrid");
  if (!grid || !state.catalog.length) return;
  grid.innerHTML = state.catalog.map((item) => {
    const meta = SCENARIO_META[item.id] || { title: item.label, badge: "Demo" };
    const selected = item.id === state.selectedTaskType;
    return `
      <button type="button" class="scenario-card${selected ? " active" : ""}" data-scenario="${escapeHtml(item.id)}" role="radio" aria-checked="${selected}">
        <span class="scenario-badge">${escapeHtml(meta.badge)}</span>
        <strong>${escapeHtml(meta.title)}</strong>
      </button>`;
  }).join("");
}

function selectCatalog(id) {
  const item = state.catalog.find((entry) => entry.id === id);
  if (!item) return;
  state.selectedTaskType = item.id;
  $("#taskType").value = item.id;
  const meta = SCENARIO_META[item.id];
  $("#scenarioTitle").textContent = meta ? meta.title : item.label;
  $("#taskDescription").textContent = meta ? meta.summary : item.description;
  $("#scenarioOutcome").textContent = meta ? `Expected AI fix: ${meta.outcome}` : "";
  $("#payload").value = pretty(item.defaults);
  renderScenarioCards();
}

function renderAutopilot() {
  const ap = state.autopilot;
  $("#autopilotToggle").checked = Boolean(ap.enabled);
  $("#autopilotCard").classList.toggle("active", Boolean(ap.enabled));
  $("#autopilotLabel").textContent = ap.enabled ? "Autopilot Mode: ON · Self-Healing" : "Autopilot Mode: OFF";
  $("#autopilotHelp").textContent = ap.enabled
    ? `Auto-healing any failure with >= ${Math.round(ap.min_confidence * 100)}% AI confidence.`
    : "Turn ON to auto-diagnose & heal failures hands-free.";
  const select = $("#autopilotConfidence");
  const targetVal = Number(ap.min_confidence).toFixed(2);
  if ([...select.options].some((o) => o.value === targetVal)) {
    select.value = targetVal;
  }
}

function renderMonitors() {
  const list = $("#monitorList");
  const checkAllBtn = $("#checkAllMonitorsButton");
  if (checkAllBtn) checkAllBtn.disabled = state.monitors.length === 0;
  if (!state.monitors.length) {
    list.innerHTML = `<p class="assistant-placeholder">No live monitors added yet. Click a quick test button or add your own website / GitHub repo.</p>`;
    return;
  }
  list.innerHTML = state.monitors.map((m) => {
    const isOk = m.last_status === "SUCCESS";
    const isFail = ["FAILED", "ESCALATED", "DEAD_LETTERED"].includes(m.last_status);
    const cls = isOk ? "status-SUCCESS" : isFail ? "status-FAILED" : "status-PENDING";
    const icon = isOk ? "✓" : isFail ? "!" : "·";
    const kindLabel = m.kind === "url" ? "URL" : "GITHUB CI";
    const statusText = STATUS_LABELS[m.last_status] || m.last_status;
    return `
      <article class="monitor-row">
        <span class="status-icon ${cls}">${icon}</span>
        <div class="row-title">
          <strong>${escapeHtml(m.name)} <small class="action-code">${kindLabel}</small></strong>
          <span>${escapeHtml(m.last_message || m.target)}</span>
        </div>
        <div class="row-meta hide-mobile"><span class="badge">${escapeHtml(statusText)}</span></div>
        <div class="row-meta mono hide-mobile">${ago(m.last_checked_at)}</div>
        <div class="monitor-row-actions">
          <button type="button" class="recover" data-check-monitor="${m.id}">Check now</button>
          <button type="button" class="delete-btn" data-delete-monitor="${m.id}" title="Remove monitor">×</button>
        </div>
      </article>`;
  }).join("");
}

function renderActivity() {
  const list = $("#activityList");
  if (state.view === "decisions") {
    if (!state.decisions.length) {
      list.innerHTML = `<div class="empty-state"><div class="empty-icon">⌁</div><strong>No AI decisions yet</strong><p>Run the 10-second demo or check a live monitor to see AI explanations and postmortems.</p></div>`;
      return;
    }
    list.innerHTML = state.decisions.map((item) => {
      const label = ACTION_LABELS[item.action] || item.action;
      const modeTag = item.mode === "autonomous"
        ? '<span class="mode-pill auto">AUTOPILOT</span>'
        : '<span class="mode-pill">MANUAL</span>';
      return `
        <article class="activity-row decision-row">
          <span class="status-icon status-RESOLVED">AI</span>
          <div class="row-title">
            <strong>${escapeHtml(label)} <small class="action-code">${escapeHtml(item.action)}</small> ${modeTag}</strong>
            <span>${escapeHtml(item.reasoning)}</span>
            <p class="postmortem">${escapeHtml(item.postmortem)}</p>
          </div>
          <div class="row-meta hide-mobile"><span class="badge">${Math.round(item.confidence * 100)}% CONFIDENT</span></div>
          <div class="row-meta mono hide-mobile">${escapeHtml(item.source)}</div>
          <div class="row-meta mono">${ago(item.created_at)}</div>
        </article>`;
    }).join("");
    return;
  }

  if (!state.tasks.length) {
    list.innerHTML = `<div class="empty-state"><div class="empty-icon">⌁</div><strong>No jobs yet</strong><p>Open <em>Demo &amp; Autopilot</em> to run the 10-second demo, or connect a live app in <em>Live Apps &amp; Connect</em>.</p></div>`;
    return;
  }

  const statusGlyph = (s) => ({ SUCCESS: "✓", FAILED: "!", ESCALATED: "⚑", DEAD_LETTERED: "×" }[s] || "·");
  list.innerHTML = state.tasks.map((item) => {
    const statusLabel = STATUS_LABELS[item.status] || item.status;
    const subtitle = item.error_message
      ? item.error_message
      : item.status === "ESCALATED"
        ? "Automation paused — sent to human team for review"
        : item.status === "DEAD_LETTERED"
          ? "Safely quarantined — permanently unrecoverable input"
          : `Completed smoothly by ${item.worker}`;
    return `
      <article class="activity-row">
        <span class="status-icon status-${item.status}">${statusGlyph(item.status)}</span>
        <div class="row-title"><strong>${escapeHtml(friendlyName(item.task_type))}</strong><span>${escapeHtml(subtitle)}</span></div>
        <div class="row-meta hide-mobile"><span class="badge">${escapeHtml(statusLabel)}</span></div>
        <div class="row-meta mono hide-mobile">${item.duration_ms ?? "—"} ms · ${item.attempts} try</div>
        <div class="row-action">${item.status === "FAILED" ? `<button class="recover" data-recover="${item.id}">Fix with AI →</button>` : `<span class="row-meta mono">${ago(item.created_at)}</span>`}</div>
      </article>`;
  }).join("");
}

function renderAiModalFields() {
  const select = $("#aiProviderSelect");
  const providerId = select.value;
  const meta = state.providers.find((p) => p.id === providerId);
  $("#aiProviderHint").textContent = meta ? meta.hint : "";
  $("#aiKeyGroup").hidden = providerId === "policy";
  $("#aiModelGroup").hidden = providerId === "policy";
  $("#aiBaseUrlGroup").hidden = providerId !== "custom";
  if (meta && providerId !== "policy") {
    $("#aiModelInput").placeholder = `Default: ${meta.default_model}`;
  }
}

function openAiModal() {
  const select = $("#aiProviderSelect");
  if (!select.options.length && state.providers.length) {
    select.innerHTML = state.providers
      .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.label)}</option>`)
      .join("");
  }
  select.value = state.aiConfig.provider || "policy";
  $("#aiApiKeyInput").value = state.aiConfig.apiKey || "";
  $("#aiModelInput").value = state.aiConfig.model || "";
  $("#aiBaseUrlInput").value = state.aiConfig.baseUrl || "";
  $("#aiModalStatus").textContent = "";
  $("#aiModalStatus").className = "modal-status";
  renderAiModalFields();
  $("#aiModal").hidden = false;
}

function closeAiModal() { $("#aiModal").hidden = true; }

async function loadExternalScript(src, attrs = {}) {
  return new Promise((resolve) => {
    const script = document.createElement("script");
    script.async = true;
    script.crossOrigin = "anonymous";
    Object.entries(attrs).forEach(([k, v]) => script.setAttribute(k, v));
    script.src = src;
    script.onload = resolve;
    script.onerror = resolve;
    document.head.appendChild(script);
  });
}

async function initClerk() {
  try {
    state.auth = await fetch("/api/auth/config").then((r) => r.json());
  } catch {
    return;
  }
  if (!state.auth.clerk_enabled || !state.auth.frontend_api) return;

  const base = `https://${state.auth.frontend_api}/npm`;
  // Clerk Core 3 requires @clerk/ui@1 + @clerk/clerk-js@6 (note: @latest resolves to deprecated v4).
  await Promise.all([
    loadExternalScript(`${base}/@clerk/ui@1/dist/ui.browser.js`),
    loadExternalScript(`${base}/@clerk/clerk-js@6/dist/clerk.browser.js`, {
      "data-clerk-publishable-key": state.auth.publishable_key,
    }),
  ]);

  if (!window.Clerk) return;
  try {
    const loadOpts = window.__internal_ClerkUICtor
      ? { ui: { ClerkUI: window.__internal_ClerkUICtor } }
      : {};
    await window.Clerk.load(loadOpts);
    state.clerkInstance = window.Clerk;
    state.clerkUser = window.Clerk.user;
    renderClerkControls();
    window.Clerk.addListener(({ user }) => {
      const changed = (state.clerkUser?.id || null) !== (user?.id || null);
      state.clerkUser = user;
      renderClerkControls();
      if (changed) load();
    });
  } catch {
    // Graceful fallback: keep dashboard usable even if Clerk CDN fails.
  }
}

function renderClerkControls() {
  const area = $("#clerkAuthArea");
  const gate = $("#authGate");
  const shell = $("#workspaceShell");
  if (!area) return;

  if (state.clerkInstance && state.clerkUser) {
    area.innerHTML = `<div id="clerkUserButton"></div>`;
    state.clerkInstance.mountUserButton($("#clerkUserButton"));
    if (gate) gate.hidden = true;
    if (shell) shell.hidden = false;
    return;
  }

  area.innerHTML = `<button class="key-button signin-btn" id="signInButton" type="button">Sign In</button>`;
  $("#signInButton")?.addEventListener("click", handleSignInClick);
  const mustGate = Boolean(state.auth.clerk_enabled && state.auth.require_auth && !state.clerkUser);
  if (gate) gate.hidden = !mustGate;
  if (shell) shell.hidden = mustGate;
}

function handleSignInClick() {
  if (state.clerkInstance) {
    state.clerkInstance.openSignIn();
    return;
  }
  $("#clerkModal").hidden = false;
}

async function load({ silent = false } = {}) {
  if (state.auth.clerk_enabled && state.auth.require_auth && !state.clerkUser) {
    renderClerkControls();
    return;
  }
  const dot = document.querySelector(".live-dot");
  try {
    const [health, catalog, providersData, stats, tasks, decisions, autopilot, monitors, alerts] = await Promise.all([
      api("/api/health"),
      api("/api/catalog"),
      api("/api/ai/providers"),
      api("/api/dashboard"),
      api("/api/tasks?limit=50"),
      api("/api/decisions?limit=50"),
      api("/api/autopilot"),
      api("/api/monitors"),
      api("/api/alerts/config"),
    ]);
    if (dot) dot.classList.remove("offline");
    state.catalog = catalog;
    state.providers = providersData.providers || [];
    state.serverAiLabel = health.ai_mode || "free-built-in";
    state.tasks = tasks;
    state.decisions = decisions;
    state.autopilot = autopilot;
    state.monitors = monitors;
    state.alerts = alerts;

    const apLabel = autopilot.enabled ? "Autopilot ON" : "Manual";
    $("#systemMode").textContent = `${activeAiDisplay()} · ${apLabel}`;
    $("#assistantSource").textContent = activeAiDisplay();
    $("#totalMetric").textContent = stats.total;
    $("#monitorCountNote").textContent = stats.monitors_count ?? monitors.length;
    $("#successMetric").textContent = stats.success_rate;
    $("#failureMetric").textContent = stats.failure;
    $("#autoMetric").textContent = stats.autonomous_decisions ?? 0;
    $("#confidenceMetric").textContent = stats.avg_confidence;
    $("#taskCount").textContent = tasks.length;
    $("#decisionCount").textContent = decisions.length;
    $("#navHistoryCount").textContent = tasks.length;
    $("#agentState").textContent = stats.failure
      ? `${stats.failure} job${stats.failure === 1 ? "" : "s"} need attention`
      : autopilot.enabled
        ? "Autopilot standing guard"
        : "All systems healthy";
    $("#agentDetail").textContent = stats.failure
      ? "Click 'Diagnose all failures' to inspect why they broke, or 'Fix all failures with AI' to resolve them."
      : autopilot.enabled
        ? "Any new failure will be diagnosed and healed automatically."
        : "No failed jobs right now. Run the 10-second demo or check a live monitor.";
    $("#recoverAllButton").disabled = stats.failure === 0;
    if (!$("#taskType").options.length) {
      $("#taskType").innerHTML = catalog.map((item) => `<option value="${item.id}">${item.label}</option>`).join("");
      selectCatalog(catalog[0]?.id);
    }
    updateTopbarButtons();
    renderAlerts();
    renderAutopilot();
    renderMonitors();
    renderActivity();
  } catch (error) {
    if (dot) dot.classList.add("offline");
    $("#systemMode").textContent = "Offline · Reconnecting...";
    if (!silent) {
      const msg = error.message === "Failed to fetch"
        ? "Cannot reach server — check your connection or restart the server."
        : error.message;
      toast(msg, true);
    }
  }
}

async function submit(taskType, payload) {
  $("#submitButton").disabled = true;
  try {
    const task = await api("/api/tasks/submit", { method: "POST", body: JSON.stringify({ task_type: taskType, payload }) });
    if (task.autopilot?.triggered && task.autopilot.auto_applied) {
      toast(`Autopilot healed ${friendlyName(taskType)} → ${STATUS_LABELS[task.status] || task.status}!`);
    } else if (task.status === "FAILED") {
      toast(`${friendlyName(taskType)} failed — click "Diagnose all failures" or turn on Autopilot.`);
    } else {
      toast(`${friendlyName(taskType)} completed successfully.`);
    }
    await load();
  } finally {
    $("#submitButton").disabled = false;
  }
}

async function updateAutopilot(enabled, minConfidence, healExisting = false) {
  try {
    const result = await api("/api/autopilot", {
      method: "POST",
      body: JSON.stringify({ enabled, min_confidence: minConfidence, heal_existing: healExisting }),
    });
    state.autopilot = result;
    renderAutopilot();
    toast(
      enabled
        ? result.healed_now
          ? `Autopilot ON — automatically handled ${result.healed_now} open failure(s)!`
          : "Autopilot ON — new failures will now self-heal automatically."
        : "Autopilot OFF — switched back to manual review mode."
    );
    await load();
  } catch (error) {
    toast(error.message, true);
    renderAutopilot();
  }
}

async function askAssistant(question) {
  const reply = $("#assistantReply");
  const button = $("#assistantSubmit");
  button.disabled = true;
  reply.innerHTML = `<p class="assistant-placeholder">Thinking over live monitors, tasks, and AI decisions...</p>`;
  try {
    const data = await api("/api/assistant/ask", { method: "POST", body: JSON.stringify({ question }) });
    $("#assistantSource").textContent = data.source === "built-in-assistant" ? "Free Built-in AI" : data.source;
    const bullets = (data.highlights || []).map((item) => `<li>${escapeHtml(item)}</li>`).join("");
    reply.innerHTML = `
      <div class="assistant-question">You asked: “${escapeHtml(data.question)}”</div>
      <p class="assistant-answer">${escapeHtml(data.answer)}</p>
      ${bullets ? `<ul class="assistant-highlights">${bullets}</ul>` : ""}
    `;
  } catch (error) {
    reply.innerHTML = `<p class="assistant-placeholder">${escapeHtml(error.message)}</p>`;
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
}

async function addMonitor(name, kind, target) {
  try {
    await api("/api/monitors", { method: "POST", body: JSON.stringify({ name, kind, target }) });
    toast(`Added live monitor: ${name}`);
    await load();
  } catch (error) {
    toast(error.message, true);
  }
}

// Primary tab bindings
document.querySelectorAll("[data-main-tab]").forEach((btn) =>
  btn.addEventListener("click", () => switchMainTab(btn.dataset.mainTab))
);

// Snippet language tabs & copy
document.querySelectorAll("[data-snippet]").forEach((btn) =>
  btn.addEventListener("click", () => {
    state.snippetLang = btn.dataset.snippet;
    renderWebhookSnippet();
  })
);
$("#copySnippetButton").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(webhookSnippetFor(state.snippetLang));
    toast("Webhook snippet copied! Paste it into any app's error handler.");
  } catch {
    toast("Copy failed — select the code box and press Ctrl+C.", true);
  }
});
$("#testWebhookButton").addEventListener("click", async () => {
  const btn = $("#testWebhookButton");
  btn.disabled = true;
  try {
    const res = await api("/api/webhooks/incident", {
      method: "POST",
      body: JSON.stringify({
        app_name: "demo-storefront",
        job_name: "send_order_receipt",
        error_type: "ConnectionError",
        error_message: "Upstream email API returned 503 Service Unavailable",
        retry_url: "https://httpbin.org/post",
      }),
    });
    const actionLabel = ACTION_LABELS[res.decision.action] || res.decision.action;
    toast(`Live incident received! AI chose ${actionLabel}${res.alert_sent ? " · Alert sent!" : ""}.`);
    state.view = "decisions";
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.view === "decisions"));
    await load();
    switchMainTab("history");
  } catch (error) {
    toast(error.message, true);
  } finally {
    btn.disabled = false;
  }
});

// Alerts config & test
$("#alertsButton").addEventListener("click", () => {
  switchMainTab("live");
  $("#alertUrlInput").focus();
});
$("#alertQuickForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const payload = {
      notify_on_failure: $("#notifyFailure").checked,
      notify_on_escalate: $("#notifyEscalate").checked,
      notify_on_auto_heal: $("#notifyAutoHeal").checked,
    };
    const rawUrl = $("#alertUrlInput").value.trim();
    if (rawUrl) payload.webhook_url = rawUrl;
    state.alerts = await api("/api/alerts/config", { method: "POST", body: JSON.stringify(payload) });
    $("#alertUrlInput").value = "";
    renderAlerts();
    updateTopbarButtons();
    toast(state.alerts.webhook_configured ? `Alerts saved (${state.alerts.channel.toUpperCase()}).` : "Alert settings updated.");
  } catch (error) {
    toast(error.message, true);
  }
});
$("#testAlertButton").addEventListener("click", async () => {
  try {
    const res = await api("/api/alerts/test", { method: "POST" });
    toast(`✓ ${res.message}`);
  } catch (error) {
    toast(error.message, true);
  }
});

// Reset demo
$("#resetDemoButton").addEventListener("click", async () => {
  if (!window.confirm("Clear all jobs and AI decisions in this workspace? (Your monitors & alert settings stay saved.)")) return;
  try {
    await api("/api/demo/reset", { method: "POST", body: JSON.stringify({ include_monitors: false }) });
    toast("Workspace cleared — ready for a fresh demo!");
    await load();
  } catch (error) {
    toast(error.message, true);
  }
});

// Interactive 10-second demo
$("#interactiveDemoButton").addEventListener("click", async () => {
  const btn = $("#interactiveDemoButton");
  btn.disabled = true;
  try {
    await api("/api/tasks/batch", {
      method: "POST",
      body: JSON.stringify({
        tasks: [
          { task_type: "network_sync", payload: {} },
          { task_type: "data_validation", payload: {} },
          { task_type: "report_generation", payload: {} },
          { task_type: "clean_dataset", payload: {} },
        ],
      }),
    });
    await api("/api/agent/run", { method: "POST" });
    state.view = "decisions";
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.view === "decisions"));
    await load();
    switchMainTab("history");
    toast("10-second demo complete! Review all 4 AI diagnoses & postmortems below.");
  } catch (error) {
    toast(error.message, true);
  } finally {
    btn.disabled = false;
  }
});

// Monitors
$("#monitorForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = $("#monitorName").value.trim();
  const kind = $("#monitorKind").value;
  const target = $("#monitorTarget").value.trim();
  if (!name || !target) return;
  await addMonitor(name, kind, target);
  $("#monitorName").value = "";
  $("#monitorTarget").value = "";
});
$("#quickHttpbin").addEventListener("click", () => addMonitor("Test 503 Outage", "url", "https://httpbin.org/status/503"));
$("#quickGithub").addEventListener("click", () => addMonitor("AgentPulse CI", "github_actions", "NR0498/agentpulse"));
$("#checkAllMonitorsButton").addEventListener("click", async () => {
  const button = $("#checkAllMonitorsButton");
  button.disabled = true;
  try {
    const res = await api("/api/monitors/check-all", { method: "POST" });
    toast(`Checked ${res.checked} live monitor(s).`);
    await load();
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
});
$("#monitorList").addEventListener("click", async (event) => {
  const checkBtn = event.target.closest("[data-check-monitor]");
  if (checkBtn) {
    checkBtn.disabled = true;
    try {
      const res = await api(`/api/monitors/${checkBtn.dataset.checkMonitor}/check`, { method: "POST" });
      toast(`${res.monitor.name}: ${res.monitor.last_status === "SUCCESS" ? "Healthy!" : "Issue detected — check Ask AI & History."}`);
      await load();
    } catch (error) {
      toast(error.message, true);
    }
    return;
  }
  const delBtn = event.target.closest("[data-delete-monitor]");
  if (delBtn) {
    try {
      await api(`/api/monitors/${delBtn.dataset.deleteMonitor}`, { method: "DELETE" });
      toast("Monitor removed.");
      await load();
    } catch (error) {
      toast(error.message, true);
    }
  }
});

// Scenarios & Autopilot
$("#scenarioGrid").addEventListener("click", (event) => {
  const card = event.target.closest("[data-scenario]");
  if (card) selectCatalog(card.dataset.scenario);
});
$("#taskForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await submit($("#taskType").value, JSON.parse($("#payload").value));
  } catch (error) {
    toast(error.message, true);
  }
});
$("#taskType").addEventListener("change", (event) => selectCatalog(event.target.value));
$("#refreshButton").addEventListener("click", load);
$("#autopilotToggle").addEventListener("change", (event) => {
  updateAutopilot(event.target.checked, parseFloat($("#autopilotConfidence").value), event.target.checked);
});
$("#autopilotConfidence").addEventListener("change", (event) => {
  updateAutopilot($("#autopilotToggle").checked, parseFloat(event.target.value), false);
});
$("#agentButton").addEventListener("click", async () => {
  const button = $("#agentButton");
  button.disabled = true;
  try {
    const result = await api("/api/agent/run", { method: "POST" });
    toast(result.processed ? `AI diagnosed ${result.processed} failure(s).` : "All open failures are already diagnosed.");
    state.view = "decisions";
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.view === "decisions"));
    await load();
    switchMainTab("history");
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
});
$("#recoverAllButton").addEventListener("click", async () => {
  const button = $("#recoverAllButton");
  const openFailures = state.tasks.filter((item) => item.status === "FAILED");
  if (!openFailures.length) {
    toast("No failed jobs to fix.");
    return;
  }
  button.disabled = true;
  try {
    for (const item of openFailures) {
      await api(`/api/tasks/${item.id}/recover`, { method: "POST" });
    }
    toast(`AI processed ${openFailures.length} failed job(s).`);
    state.view = "tasks";
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.view === "tasks"));
    await load();
    switchMainTab("history");
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
});
$("#demoButton").addEventListener("click", async () => {
  const button = $("#demoButton");
  button.disabled = true;
  try {
    const batch = await api("/api/tasks/batch", {
      method: "POST",
      body: JSON.stringify({
        tasks: [
          { task_type: "network_sync", payload: {} },
          { task_type: "data_validation", payload: {} },
          { task_type: "report_generation", payload: {} },
          { task_type: "clean_dataset", payload: {} },
        ],
      }),
    });
    const autoCount = (batch.tasks || []).filter((t) => t.autopilot?.auto_applied).length;
    toast(autoCount ? `4 scenarios launched — Autopilot handled ${autoCount} hands-free!` : "4 scenarios launched! Click Diagnose or Fix all.");
    await load();
    switchMainTab("history");
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
});

// Ask AI & Activity tabs
$("#promptChips").addEventListener("click", (event) => {
  const chip = event.target.closest("[data-question]");
  if (!chip) return;
  $("#assistantInput").value = chip.dataset.question;
  askAssistant(chip.dataset.question);
});
$("#assistantForm").addEventListener("submit", (event) => {
  event.preventDefault();
  const q = $("#assistantInput").value.trim();
  if (q) askAssistant(q);
});
document.querySelectorAll(".tab").forEach((tab) =>
  tab.addEventListener("click", () => {
    state.view = tab.dataset.view;
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t === tab));
    renderActivity();
  })
);
$("#activityList").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-recover]");
  if (!button) return;
  button.disabled = true;
  try {
    const result = await api(`/api/tasks/${button.dataset.recover}/recover`, { method: "POST" });
    toast(`AI chose ${ACTION_LABELS[result.decision.action] || result.decision.action} → ${STATUS_LABELS[result.task.status] || result.task.status}.`);
    await load();
  } catch (error) {
    toast(error.message, true);
  }
});

// AI Model BYOK modal
$("#aiSettingsButton").addEventListener("click", openAiModal);
$("#aiModalClose").addEventListener("click", closeAiModal);
$("#aiModal").addEventListener("click", (e) => { if (e.target.id === "aiModal") closeAiModal(); });
$("#aiProviderSelect").addEventListener("change", renderAiModalFields);
$("#aiTestButton").addEventListener("click", async () => {
  const statusEl = $("#aiModalStatus");
  const draft = {
    provider: $("#aiProviderSelect").value,
    apiKey: $("#aiApiKeyInput").value.trim(),
    model: $("#aiModelInput").value.trim(),
    baseUrl: $("#aiBaseUrlInput").value.trim(),
  };
  statusEl.textContent = "Testing connection...";
  statusEl.className = "modal-status";
  try {
    const result = await api("/api/ai/test", { method: "POST", headers: aiHeadersFromConfig(draft) });
    statusEl.textContent = `✓ ${result.message}`;
    statusEl.className = "modal-status ok";
  } catch (error) {
    statusEl.textContent = `× ${error.message}`;
    statusEl.className = "modal-status err";
  }
});
$("#aiResetButton").addEventListener("click", () => {
  state.aiConfig = { provider: "policy", apiKey: "", model: "", baseUrl: "" };
  sessionStorage.removeItem(AI_STORAGE_KEY);
  closeAiModal();
  updateTopbarButtons();
  toast("Switched back to the 100% Free Built-in Engine.");
  load();
});
$("#aiSettingsForm").addEventListener("submit", (event) => {
  event.preventDefault();
  state.aiConfig = {
    provider: $("#aiProviderSelect").value,
    apiKey: $("#aiApiKeyInput").value.trim(),
    model: $("#aiModelInput").value.trim(),
    baseUrl: $("#aiBaseUrlInput").value.trim(),
  };
  if (state.aiConfig.provider === "policy") sessionStorage.removeItem(AI_STORAGE_KEY);
  else sessionStorage.setItem(AI_STORAGE_KEY, JSON.stringify(state.aiConfig));
  closeAiModal();
  updateTopbarButtons();
  toast(`Active AI updated: ${activeAiDisplay()}`);
  load();
});

// Clerk modal & sign in
$("#signInButton")?.addEventListener("click", handleSignInClick);
$("#gateSignInButton")?.addEventListener("click", handleSignInClick);
$("#clerkModalClose").addEventListener("click", () => { $("#clerkModal").hidden = true; });
$("#clerkModalDone").addEventListener("click", () => { $("#clerkModal").hidden = true; });
$("#clerkModal").addEventListener("click", (e) => { if (e.target.id === "clerkModal") $("#clerkModal").hidden = true; });

renderWebhookSnippet();
updateTopbarButtons();
initClerk().then(() => load());
setInterval(() => {
  if (!document.hidden) load({ silent: true });
}, 15000);
