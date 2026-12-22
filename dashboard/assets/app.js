const state = {
  catalog: [],
  view: "tasks",
  tasks: [],
  decisions: [],
  autopilot: { enabled: false, min_confidence: 0.85, autonomous_decisions: 0 },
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
    outcome: "AI quarantines the job into the Dead-Letter Queue so it never wastes retries.",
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
};

const $ = (selector) => document.querySelector(selector);

function updateKeyButton() {
  const button = $("#apiKeyButton");
  if (!button) return;
  button.textContent = state.apiKey ? "API key ✓" : "API key";
  button.classList.toggle("active", Boolean(state.apiKey));
}

function promptApiKey() {
  const entered = window.prompt("Enter X-API-Key (leave empty to clear):", state.apiKey);
  if (entered === null) return false;
  state.apiKey = entered.trim();
  if (state.apiKey) sessionStorage.setItem("agentpulse_api_key", state.apiKey);
  else sessionStorage.removeItem("agentpulse_api_key");
  updateKeyButton();
  return true;
}

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (state.apiKey) headers["X-API-Key"] = state.apiKey;
  const response = await fetch(path, {
    ...options,
    headers,
  });
  const data = await response.json().catch(() => ({}));
  if (response.status === 401) {
    throw new Error("API key required — click 'API key' in the top bar to authenticate.");
  }
  if (!response.ok) throw new Error(data.detail || `Request failed (${response.status})`);
  return data;
}

function toast(message, error = false) {
  const node = $("#toast");
  node.textContent = message;
  node.className = `toast show${error ? " error" : ""}`;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { node.className = "toast"; }, 4200);
}

function pretty(value) { return JSON.stringify(value, null, 2); }

function ago(value) {
  const seconds = Math.max(0, Math.floor((Date.now() - new Date(value).getTime()) / 1000));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  return `${Math.floor(seconds / 3600)}h ago`;
}

function escapeHtml(value = "") {
  return String(value).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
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

async function load() {
  try {
    const [health, catalog, stats, tasks, decisions, autopilot] = await Promise.all([
      api("/api/health"),
      api("/api/catalog"),
      api("/api/dashboard"),
      api("/api/tasks?limit=50"),
      api("/api/decisions?limit=50"),
      api("/api/autopilot"),
    ]);
    state.catalog = catalog;
    state.tasks = tasks;
    state.decisions = decisions;
    state.autopilot = autopilot;
    const aiLabel = health.ai_mode === "anthropic" ? "Claude AI" : "Policy Engine";
    const apLabel = autopilot.enabled ? "Autopilot ON" : "Manual Mode";
    $("#systemMode").textContent = `${aiLabel} · ${apLabel}`;
    $("#totalMetric").textContent = stats.total;
    $("#successMetric").textContent = stats.success_rate;
    $("#failureMetric").textContent = stats.failure;
    $("#autoMetric").textContent = stats.autonomous_decisions ?? 0;
    $("#confidenceMetric").textContent = stats.avg_confidence;
    $("#taskCount").textContent = tasks.length;
    $("#decisionCount").textContent = decisions.length;
    $("#agentState").textContent = stats.failure
      ? `${stats.failure} job${stats.failure === 1 ? "" : "s"} need attention`
      : autopilot.enabled
        ? "Autopilot standing guard"
        : "All systems healthy";
    $("#agentDetail").textContent = stats.failure
      ? "Click 'Diagnose all failures' to inspect why they broke, or 'Fix all failures with AI' to resolve them."
      : autopilot.enabled
        ? "Any new failure will be diagnosed and healed automatically."
        : "No failed jobs right now. Pick a scenario on the left to test recovery.";
    $("#recoverAllButton").disabled = stats.failure === 0;
    if (!$("#taskType").options.length) {
      $("#taskType").innerHTML = catalog.map((item) => `<option value="${item.id}">${item.label}</option>`).join("");
      selectCatalog(catalog[0]?.id);
    }
    renderAutopilot();
    renderActivity();
  } catch (error) {
    toast(error.message, true);
  }
}

function renderActivity() {
  const list = $("#activityList");
  if (state.view === "decisions") {
    if (!state.decisions.length) {
      list.innerHTML = empty("No AI decisions yet", "Run a failing scenario, then diagnose it or enable Autopilot Mode.");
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
    list.innerHTML = empty("No jobs yet", "Click 'Launch all 4 failure demos' above to see AgentPulse diagnose and recover failures.");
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

function empty(title, copy) {
  return `<div class="empty-state"><div class="empty-icon">⌁</div><strong>${title}</strong><p>${copy}</p></div>`;
}

async function submit(taskType, payload) {
  $("#submitButton").disabled = true;
  try {
    const task = await api("/api/tasks/submit", { method: "POST", body: JSON.stringify({ task_type: taskType, payload }) });
    if (task.autopilot?.triggered && task.autopilot.auto_applied) {
      const actionLabel = ACTION_LABELS[task.autopilot.action] || task.autopilot.action;
      const statusLabel = STATUS_LABELS[task.status] || task.status;
      toast(`Autopilot detected a failure in ${friendlyName(taskType)} and auto-applied ${actionLabel} → ${statusLabel}!`);
    } else if (task.status === "FAILED") {
      toast(`${friendlyName(taskType)} failed as simulated — click "Diagnose all failures" or turn on Autopilot.`);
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
    if (enabled) {
      toast(
        result.healed_now
          ? `Autopilot ON — automatically healed ${result.healed_now} open failure${result.healed_now === 1 ? "" : "s"}!`
          : "Autopilot ON — any new failures will now self-heal automatically."
      );
    } else {
      toast("Autopilot OFF — switched back to manual review mode.");
    }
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
  reply.innerHTML = `<p class="assistant-placeholder">Thinking over live tasks and AI decisions...</p>`;
  try {
    const data = await api("/api/assistant/ask", {
      method: "POST",
      body: JSON.stringify({ question }),
    });
    $("#assistantSource").textContent = data.source === "anthropic" ? "Powered by Claude AI" : "Assistant Engine";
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

$("#scenarioGrid").addEventListener("click", (event) => {
  const card = event.target.closest("[data-scenario]");
  if (!card) return;
  selectCatalog(card.dataset.scenario);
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

$("#promptChips").addEventListener("click", (event) => {
  const chip = event.target.closest("[data-question]");
  if (!chip) return;
  $("#assistantInput").value = chip.dataset.question;
  askAssistant(chip.dataset.question);
});

$("#assistantForm").addEventListener("submit", (event) => {
  event.preventDefault();
  const question = $("#assistantInput").value.trim();
  if (!question) return;
  askAssistant(question);
});

$("#agentButton").addEventListener("click", async () => {
  const button = $("#agentButton");
  button.disabled = true;
  try {
    const result = await api("/api/agent/run", { method: "POST" });
    toast(
      result.processed
        ? `AI diagnosed ${result.processed} failure${result.processed === 1 ? "" : "s"}. Review the plan below, then click "Fix all" or "Fix with AI →".`
        : "All open failures are already diagnosed. Switch to Jobs or click 'Fix all failures with AI'."
    );
    state.view = "decisions";
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.view === "decisions"));
    await load();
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
    toast(`AI processed ${openFailures.length} failed job${openFailures.length === 1 ? "" : "s"}.`);
    state.view = "tasks";
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.view === "tasks"));
    await load();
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
    state.view = autoCount ? "decisions" : "tasks";
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.view === state.view));
    toast(
      autoCount
        ? `4 failure scenarios launched — Autopilot automatically healed/quarantined ${autoCount} of them hands-free!`
        : "4 real-world failure scenarios launched! Next: click 'Diagnose all failures' or turn on Autopilot Mode."
    );
    await load();
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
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
    const actionLabel = ACTION_LABELS[result.decision.action] || result.decision.action;
    const statusLabel = STATUS_LABELS[result.task.status] || result.task.status;
    toast(`AI chose ${actionLabel} → Job is now ${statusLabel}.`);
    await load();
  } catch (error) {
    toast(error.message, true);
  }
});

$("#apiKeyButton")?.addEventListener("click", () => {
  if (promptApiKey()) load();
});

updateKeyButton();
load();
setInterval(load, 15000);
