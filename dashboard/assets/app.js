const state = { catalog: [], view: "tasks", tasks: [], decisions: [], apiKey: sessionStorage.getItem("agentpulse_api_key") || "" };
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
  toast.timer = setTimeout(() => node.className = "toast", 3200);
}

function pretty(value) { return JSON.stringify(value, null, 2); }
function ago(value) {
  const seconds = Math.max(0, Math.floor((Date.now() - new Date(value).getTime()) / 1000));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  return `${Math.floor(seconds / 3600)}h ago`;
}
function escapeHtml(value = "") {
  return String(value).replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
}

function selectCatalog(id) {
  const item = state.catalog.find(entry => entry.id === id);
  if (!item) return;
  $("#taskDescription").textContent = item.description;
  $("#payload").value = pretty(item.defaults);
}

async function load() {
  try {
    const [health, catalog, stats, tasks, decisions] = await Promise.all([
      api("/api/health"), api("/api/catalog"), api("/api/dashboard"), api("/api/tasks?limit=50"), api("/api/decisions?limit=50")
    ]);
    state.catalog = catalog; state.tasks = tasks; state.decisions = decisions;
    $("#systemMode").textContent = `${health.ai_mode} · ${health.database}`;
    $("#totalMetric").textContent = stats.total;
    $("#successMetric").textContent = stats.success_rate;
    $("#failureMetric").textContent = stats.failure;
    $("#confidenceMetric").textContent = stats.avg_confidence;
    $("#agentState").textContent = stats.failure ? `${stats.failure} failure${stats.failure === 1 ? "" : "s"} detected` : "System nominal";
    $("#agentDetail").textContent = stats.failure ? "Diagnosis is ready. Run the agent to select recovery actions." : "No unresolved failures detected.";
    if (!$("#taskType").options.length) {
      $("#taskType").innerHTML = catalog.map(item => `<option value="${item.id}">${item.label}</option>`).join("");
      selectCatalog(catalog[0]?.id);
    }
    renderActivity();
  } catch (error) {
    toast(error.message, true);
  }
}

function renderActivity() {
  const list = $("#activityList");
  if (state.view === "decisions") {
    if (!state.decisions.length) return list.innerHTML = empty("No agent decisions", "Diagnose a failed task to generate an explainable decision.");
    list.innerHTML = state.decisions.map(item => `
      <article class="activity-row">
        <span class="status-icon status-RESOLVED">A</span>
        <div class="row-title"><strong>${escapeHtml(item.action)}</strong><span>${escapeHtml(item.reasoning)}</span></div>
        <div class="row-meta hide-mobile"><span class="badge">${Math.round(item.confidence * 100)}% CONFIDENCE</span></div>
        <div class="row-meta mono hide-mobile">${escapeHtml(item.source)}</div>
        <div class="row-meta mono">${ago(item.created_at)}</div>
      </article>`).join("");
    return;
  }
  if (!state.tasks.length) return list.innerHTML = empty("No activity yet", "Run a task to start the operations timeline.");
  const statusGlyph = (s) => ({ SUCCESS: "✓", FAILED: "!", ESCALATED: "⚑", DEAD_LETTERED: "×" }[s] || "·");
  list.innerHTML = state.tasks.map(item => `
    <article class="activity-row">
      <span class="status-icon status-${item.status}">${statusGlyph(item.status)}</span>
      <div class="row-title"><strong>${escapeHtml(item.task_type.replaceAll("_", " "))}</strong><span>${escapeHtml(item.error_message || `Completed by ${item.worker}`)}</span></div>
      <div class="row-meta hide-mobile"><span class="badge">${item.status}</span></div>
      <div class="row-meta mono hide-mobile">${item.duration_ms ?? "—"} ms · ${item.attempts} try</div>
      <div class="row-action">${item.status === "FAILED" ? `<button class="recover" data-recover="${item.id}">Recover →</button>` : `<span class="row-meta mono">${ago(item.created_at)}</span>`}</div>
    </article>`).join("");
}

function empty(title, copy) {
  return `<div class="empty-state"><div class="empty-icon">⌁</div><strong>${title}</strong><p>${copy}</p></div>`;
}

async function submit(taskType, payload) {
  $("#submitButton").disabled = true;
  try {
    const task = await api("/api/tasks/submit", { method: "POST", body: JSON.stringify({ task_type: taskType, payload }) });
    toast(task.status === "FAILED" ? "Task failed as planned — the agent can diagnose it." : "Task completed successfully.");
    await load();
  } finally { $("#submitButton").disabled = false; }
}

$("#taskForm").addEventListener("submit", async event => {
  event.preventDefault();
  try { await submit($("#taskType").value, JSON.parse($("#payload").value)); }
  catch (error) { toast(error.message, true); }
});
$("#taskType").addEventListener("change", event => selectCatalog(event.target.value));
$("#refreshButton").addEventListener("click", load);
$("#agentButton").addEventListener("click", async () => {
  const button = $("#agentButton"); button.disabled = true;
  try {
    const result = await api("/api/agent/run", { method: "POST" });
    toast(result.processed ? `${result.processed} failure${result.processed === 1 ? "" : "s"} diagnosed.` : "No unresolved failures to diagnose.");
    state.view = "decisions"; document.querySelectorAll(".tab").forEach(t => t.classList.toggle("active", t.dataset.view === "decisions"));
    await load();
  } catch (error) { toast(error.message, true); }
  finally { button.disabled = false; }
});
$("#demoButton").addEventListener("click", async () => {
  const button = $("#demoButton"); button.disabled = true;
  try {
    await api("/api/tasks/batch", { method: "POST", body: JSON.stringify({ tasks: [
      { task_type: "network_sync", payload: {} }, { task_type: "data_validation", payload: {} },
      { task_type: "report_generation", payload: {} }, { task_type: "clean_dataset", payload: {} }
    ] }) });
    toast("Incident scenario launched: four failure classes created.");
    await load();
  } catch (error) { toast(error.message, true); }
  finally { button.disabled = false; }
});
document.querySelectorAll(".tab").forEach(tab => tab.addEventListener("click", () => {
  state.view = tab.dataset.view;
  document.querySelectorAll(".tab").forEach(t => t.classList.toggle("active", t === tab));
  renderActivity();
}));
$("#activityList").addEventListener("click", async event => {
  const button = event.target.closest("[data-recover]");
  if (!button) return;
  button.disabled = true;
  try {
    const result = await api(`/api/tasks/${button.dataset.recover}/recover`, { method: "POST" });
    toast(`Agent selected ${result.decision.action}. Task is now ${result.task.status}.`);
    await load();
  } catch (error) { toast(error.message, true); }
});

$("#apiKeyButton")?.addEventListener("click", () => {
  if (promptApiKey()) load();
});

updateKeyButton();
load();
setInterval(load, 15000);

