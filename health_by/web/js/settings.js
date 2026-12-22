import { initTheme } from "./theme.js";
import { t, initLanguage, formatTimestampISO } from "./i18n.js";
// 设置页：数据源 / Google Health 连接 / 目标 / 同步 / 数据管理
import { get, post, toast } from "./api.js";
import { initSelects, ensureFreshDocument } from "./ui-controls.js";

const $ = (id) => document.getElementById(id);

const saved = {
  gh: { client_id: "", redirect_uri: "", configured: false, connected: false, has_client_secret: false },
  goals: { steps: "8000", sleepHours: "8", sleepMinutes: "0" },
  ai: { enabled: false, base_url: "", model: "", has_api_key: false },
  sync: { interval: "360" },
};
const dirty = { gh: false, goals: false, ai: false, sync: false };
const inFlight = { gh: false, goals: false, ai: false, sync: false, clearData: false };

let aiConfigRevision = 0;
let aiSavedRevision = 0;
let aiTesting = false;
let aiModelsLoading = false;

function hasAnyDirtySection() {
  return dirty.gh || dirty.goals || dirty.ai || dirty.sync;
}

function setDirty(section, isDirty) {
  dirty[section] = Boolean(isDirty);
  const badgeIds = { gh: "gh-dirty", goals: "goals-dirty", ai: "ai-dirty", sync: "sync-dirty" };
  const badge = $(badgeIds[section]);
  if (badge) badge.hidden = !dirty[section];
}

function createInlineConfirm({ triggerId, barId, confirmId, cancelId, onConfirm }) {
  let open = false;
  const elements = () => ({
    trigger: $(triggerId),
    bar: $(barId),
    confirmBtn: $(confirmId),
    cancelBtn: $(cancelId),
  });
  function close(restoreFocus = false) {
    if (!open) return;
    open = false;
    const { trigger, bar } = elements();
    if (bar) bar.hidden = true;
    if (trigger) {
      trigger.hidden = false;
      if (restoreFocus && !trigger.disabled) trigger.focus?.();
    }
  }
  function show() {
    const { trigger, bar, cancelBtn } = elements();
    if (!trigger || trigger.disabled || !bar) return;
    open = true;
    trigger.hidden = true;
    bar.hidden = false;
    cancelBtn?.focus?.();
  }
  function bindConfirm() {
    const { trigger, bar, confirmBtn, cancelBtn } = elements();
    trigger?.addEventListener("click", show);
    cancelBtn?.addEventListener("click", () => close(true));
    confirmBtn?.addEventListener("click", async () => {
      close(false);
      await onConfirm();
    });
    bar?.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        close(true);
      }
    });
  }
  return { bind: bindConfirm, show, close, isOpen: () => open };
}

const disconnectConfirm = createInlineConfirm({
  triggerId: "disconnect-gh",
  barId: "gh-disconnect-confirm",
  confirmId: "gh-disconnect-confirm-yes",
  cancelId: "gh-disconnect-confirm-cancel",
  onConfirm: () => disconnect(),
});

const aiClearConfirm = createInlineConfirm({
  triggerId: "ai-clear-key",
  barId: "ai-clear-confirm",
  confirmId: "ai-clear-confirm-yes",
  cancelId: "ai-clear-confirm-cancel",
  onConfirm: () => saveAI(true),
});

function updateGHButtons() {
  $("save-credentials").disabled = inFlight.gh;
  $("connect-gh").disabled = inFlight.gh || !saved.gh.configured || dirty.gh;
  const disconnectDisabled = inFlight.gh || (!saved.gh.configured && !saved.gh.connected);
  $("disconnect-gh").disabled = disconnectDisabled;
  if (disconnectDisabled) disconnectConfirm.close();
}

function updateGoalsButtons() {
  $("save-goals").disabled = inFlight.goals;
}

function updateAIButtons() {
  const busy = inFlight.ai || aiTesting || aiModelsLoading;
  $("ai-save").disabled = busy;
  const clearDisabled = busy || !saved.ai.has_api_key;
  $("ai-clear-key").disabled = clearDisabled;
  if (clearDisabled) aiClearConfirm.close();
  $("ai-test").disabled = busy || aiConfigRevision !== aiSavedRevision;
  $("ai-models").disabled = busy || aiConfigRevision !== aiSavedRevision;
}

function updateSyncButtons() {
  $("save-sync").disabled = inFlight.sync;
}

function updateClearDataButton() {
  const confirmInput = $("clear-confirm");
  const ready = String(confirmInput?.value || "").trim() === "DELETE ALL DATA";
  $("clear-data").disabled = inFlight.clearData || !ready;
}

function syncGHDirty() {
  const isDirty =
    String($("gh-client-id").value || "").trim() !== saved.gh.client_id ||
    String($("gh-redirect-uri").value || "").trim() !== saved.gh.redirect_uri ||
    String($("gh-client-secret").value || "").trim().length > 0;
  setDirty("gh", isDirty);
  updateGHButtons();
}

function syncGoalsDirty() {
  const isDirty =
    String($("goal-steps").value || "").trim() !== saved.goals.steps ||
    String($("goal-sleep-hours").value || "").trim() !== saved.goals.sleepHours ||
    String($("goal-sleep-minutes").value || "").trim() !== saved.goals.sleepMinutes;
  setDirty("goals", isDirty);
}

function syncAIDirty() {
  const isDirty =
    Boolean($("ai-enabled").checked) !== saved.ai.enabled ||
    String($("ai-base-url").value || "") !== saved.ai.base_url ||
    String($("ai-model").value || "") !== saved.ai.model ||
    String($("ai-key").value || "").length > 0;
  setDirty("ai", isDirty);
  return isDirty;
}

function syncSyncDirty() {
  const isDirty = String($("sync-interval").value || "") !== saved.sync.interval;
  setDirty("sync", isDirty);
}

function clearAIModels() {
  $("ai-model-picker").hidden = true;
  $("ai-model-list").replaceChildren();
  $("ai-model-list").hidden = true;
  $("ai-model-list").dispatchEvent?.(new Event("ui:sync"));
  $("ai-models-note").textContent = t("web.settings.clearAIModels.0b2051ff8");
}

async function loadAIModels() {
  if (inFlight.ai || aiTesting || aiModelsLoading || aiConfigRevision !== aiSavedRevision) return;
  const revision = aiConfigRevision;
  aiModelsLoading = true;
  clearAIModels();
  $("ai-models-note").textContent = t("web.settings.loadAIModels.da19bfa8a");
  updateAIButtons();
  try {
    const result = await post("/ai/models", {});
    if (revision !== aiConfigRevision) return;
    $("ai-models-note").textContent = result.detail;
    if (!result.ok || !result.models.length) return;
    const list = $("ai-model-list");
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = t("web.settings.loadAIModels.2e8ff0603");
    list.appendChild(placeholder);
    for (const model of result.models) {
      const option = document.createElement("option");
      option.value = model.id;
      option.textContent = model.name || model.id;
      list.appendChild(option);
    }
    list.value = "";
    list.hidden = false;
    list.dispatchEvent?.(new Event("ui:sync"));
    $("ai-model-picker").hidden = false;
  } catch (error) {
    if (revision === aiConfigRevision) $("ai-models-note").textContent = t("web.settings.loadAIModels.122ec64da", {p1: error.message});
  } finally {
    aiModelsLoading = false;
    updateAIButtons();
  }
}

function selectAIModel() {
  const value = $("ai-model-list").value;
  if (!value) return;
  $("ai-model").value = value;
  markAIConfigDirty();
}

function aiTestNote(text, ok = null) {
  $("ai-test-result").textContent = text;
  $("ai-test-result").dataset.state = ok === null ? "" : (ok ? "ok" : "error");
}

function markAIConfigDirty() {
  aiConfigRevision += 1;
  const isDirty = syncAIDirty();
  if (!isDirty) {
    aiSavedRevision = aiConfigRevision;
    aiTestNote("");
  } else {
    aiTestNote(t("web.settings.markAIConfigDirty.9543ac646"));
  }
  updateAIDisclosure();
  updateAIButtons();
}

function chip(text, klass = "") {
  const span = document.createElement("span");
  span.className = `chip ${klass}`.trim();
  span.textContent = text;
  return span;
}

function clearGoalsError() {
  const errorEl = $("goals-error");
  if (errorEl) {
    errorEl.textContent = "";
    errorEl.hidden = true;
  }
  $("goal-steps")?.setCustomValidity?.("");
  $("goal-sleep-hours")?.setCustomValidity?.("");
  $("goal-sleep-minutes")?.setCustomValidity?.("");
}

function showGoalsError(message) {
  const errorEl = $("goals-error");
  if (errorEl) {
    errorEl.textContent = message;
    errorEl.hidden = false;
  }
}

function validateGoalsForm() {
  clearGoalsError();
  const stepsInput = $("goal-steps");
  const hoursInput = $("goal-sleep-hours");
  const minsInput = $("goal-sleep-minutes");
  const form = $("goals-form");

  const stepsRaw = String(stepsInput.value || "").trim();
  const hoursRaw = String(hoursInput.value || "").trim();
  const minsRaw = String(minsInput.value || "").trim();

  const steps = Number(stepsRaw);
  if (!stepsRaw || !Number.isFinite(steps) || !Number.isInteger(steps) || steps < 1) {
    const message = t("web.settings.validation.steps_min");
    stepsInput.setCustomValidity?.(message);
    showGoalsError(message);
    form?.reportValidity?.();
    return null;
  }

  const hours = Number(hoursRaw);
  const mins = Number(minsRaw);
  const hoursInvalid = !hoursRaw || !Number.isFinite(hours) || !Number.isInteger(hours) || hours < 0 || hours > 24;
  const minsInvalid = !minsRaw || !Number.isFinite(mins) || !Number.isInteger(mins) || mins < 0 || mins > 59;
  if (hoursInvalid || minsInvalid) {
    const message = t("web.settings.validation.sleep_units");
    (hoursInvalid ? hoursInput : minsInput).setCustomValidity?.(message);
    showGoalsError(message);
    form?.reportValidity?.();
    return null;
  }

  const totalSleepMinutes = hours * 60 + mins;
  if (totalSleepMinutes < 60 || totalSleepMinutes > 1440) {
    const message = t("web.settings.validation.sleep_range");
    hoursInput.setCustomValidity?.(message);
    showGoalsError(message);
    form?.reportValidity?.();
    return null;
  }

  if (form && typeof form.reportValidity === "function" && !form.reportValidity()) {
    return null;
  }

  return { steps, sleep_minutes: totalSleepMinutes };
}

// ---------- 分区渲染 ----------

function renderGoogleHealthSection(settings) {
  const gh = settings?.google_health || {};
  const clientId = gh.client_id || "";
  const redirectUri = gh.redirect_uri || settings?.default_redirect_uri || "";
  $("gh-client-id").value = clientId;
  $("gh-client-secret").value = "";
  $("gh-client-secret").placeholder = gh.has_client_secret
    ? t("web.settings.refresh.9ec71a349")
    : t("web.settings.refresh.3e9ba4222");
  $("gh-redirect-uri").value = redirectUri;

  const statusRow = $("gh-status");
  statusRow.replaceChildren(
    chip(gh.configured ? t("web.settings.refresh.99381639f") : t("web.settings.refresh.bbcaaa9e8"), gh.configured ? "ok" : ""),
    chip(gh.connected ? t("web.settings.refresh.5be0323e8") : t("web.settings.refresh.3d52574ce"), gh.connected ? "ok" : "warn"),
  );
  if (gh.needs_reconnect) statusRow.appendChild(chip(t("web.settings.refresh.cf234f87d"), "warn"));

  saved.gh = {
    client_id: clientId,
    redirect_uri: redirectUri,
    configured: Boolean(gh.configured),
    connected: Boolean(gh.connected),
    has_client_secret: Boolean(gh.has_client_secret),
  };
  disconnectConfirm.close();
  setDirty("gh", false);
  updateGHButtons();
}

function renderGoalsSection(goals) {
  const steps = goals?.steps ?? 8000;
  const sleepMinutes = goals?.sleep_minutes ?? 480;
  const sleepHours = Math.floor(sleepMinutes / 60);
  const sleepMins = sleepMinutes % 60;
  $("goal-steps").value = String(steps);
  $("goal-sleep-hours").value = String(sleepHours);
  $("goal-sleep-minutes").value = String(sleepMins);
  saved.goals = {
    steps: String(steps),
    sleepHours: String(sleepHours),
    sleepMinutes: String(sleepMins),
  };
  clearGoalsError();
  setDirty("goals", false);
  updateGoalsButtons();
}

function renderAISection(ai) {
  const data = ai || {};
  const enabled = Boolean(data.enabled);
  const baseUrl = data.base_url || "";
  const model = data.model || "";
  const hasKey = Boolean(data.has_api_key);
  $("ai-enabled").checked = enabled;
  $("ai-base-url").value = baseUrl;
  $("ai-model").value = model;
  $("ai-key").value = "";
  $("ai-key").placeholder = hasKey ? t("web.settings.refresh.5de5dc433") : t("web.settings.refresh.f4803be34");
  saved.ai = { enabled, base_url: baseUrl, model, has_api_key: hasKey };
  clearAIModels();
  aiSavedRevision = ++aiConfigRevision;
  aiTestNote("");
  aiClearConfirm.close();
  setDirty("ai", false);
  updateAIButtons();
  $("ai-settings-note").textContent = enabled
    ? (hasKey ? t("web.settings.refresh.a990f2327", {}) : t("web.settings.refresh.bf90960d4", {}))
    : (hasKey ? t("web.settings.refresh.c2147e5dc", {}) : t("web.settings.refresh.151ddca74", {}));
  updateAIDisclosure();
}

function renderSyncSection(syncIntervalMinutes) {
  const interval = String(syncIntervalMinutes ?? 360);
  $("sync-interval").value = interval;
  $("sync-interval").dispatchEvent?.(new Event("ui:sync"));
  saved.sync = { interval };
  setDirty("sync", false);
  updateSyncButtons();
}

// ---------- 加载 ----------

async function refresh() {
  const settings = await get("/settings");
  renderGoogleHealthSection(settings);
  renderGoalsSection(settings.goals);
  renderAISection(settings.ai);
  renderSyncSection(settings.sync_interval_minutes);
  $("about").textContent = t("web.settings.about", { version: settings.version || "" });
  updateClearDataButton();
  await loadRuns();
}

async function loadRuns() {
  try {
    const payload = await get("/sync/runs?limit=6");
    const runs = payload.runs || [];
    const container = $("sync-runs");
    if (!runs.length) { container.replaceChildren(); return; }
    const table = document.createElement("table");
    table.className = "runs-table";
    const head = document.createElement("thead");
    const headings = document.createElement("tr");
    for (const key of ["sync.column.time", "sync.column.date", "sync.column.status", "sync.column.coverage"]) {
      const cell = document.createElement("th"); cell.textContent = t(key); headings.appendChild(cell);
    }
    head.appendChild(headings); table.appendChild(head);
    const body = document.createElement("tbody");
    for (const run of runs) {
      const row = document.createElement("tr");
      const statusText = run.status === "ok" ? t("web.settings.loadRuns.053461ce8") : run.status === "partial" ? t("web.settings.loadRuns.553dc98d8") : t("web.settings.loadRuns.28384d7af");
      const cells = [
        [formatTimestampISO(run.finished_at || run.started_at), ""],
        [run.date || "—", ""],
        [statusText, t("sync.column.status")],
        [t("sync.cell.coverage", { ok: run.succeeded ?? "—", total: run.total ?? "—" }), t("sync.column.coverage")],
      ];
      for (const [text, label] of cells) {
        const cell = document.createElement("td");
        cell.textContent = text;
        if (label) cell.setAttribute("data-label", label);
        row.appendChild(cell);
      }
      body.appendChild(row);
    }
    table.appendChild(body);
    container.replaceChildren(table);
  } catch {
    /* 忽略：同步历史不是关键路径 */
  }
}

// ---------- 操作 ----------

function updateAIDisclosure() {
  const note = $("ai-disclosure");
  note.hidden = !$("ai-enabled").checked;
  let provider = t("web.settings.updateAIDisclosure.316bc4861");
  try { provider = new URL($("ai-base-url").value).host; } catch { /* 尚未填写完整 */ }
  note.textContent = t("web.settings.updateAIDisclosure.ca288d4e3", {provider: provider, p2: $("ai-model").value || t("web.settings.updateAIDisclosure.d07487a28")});
}

async function saveAI(clearKey = false) {
  if (inFlight.ai || aiTesting || aiModelsLoading) return;
  if (!clearKey) {
    const form = $("ai-form");
    if (form && typeof form.reportValidity === "function" && !form.reportValidity()) return;
  }
  inFlight.ai = true;
  updateAIButtons();
  try {
    const updated = await post("/settings/ai", clearKey ? { clear_api_key: true } : {
      ai_enabled: $("ai-enabled").checked, ai_base_url: $("ai-base-url").value,
      ai_model: $("ai-model").value, api_key: $("ai-key").value,
    });
    $("ai-key").value = "";
    renderAISection(updated?.ai || updated);
    toast(clearKey ? t("web.settings.saveAI.ae67bec42") : t("web.settings.saveAI.d38b33495"));
  } catch (error) { toast(error.message, true); }
  finally { inFlight.ai = false; updateAIButtons(); }
}

async function testAIConnection() {
  if (inFlight.ai || aiTesting || aiModelsLoading || aiConfigRevision !== aiSavedRevision) return;
  const revision = aiConfigRevision;
  aiTesting = true;
  updateAIButtons();
  aiTestNote(t("web.settings.testAIConnection.9c826c641"));
  try {
    const result = await post("/ai/test", {});
    if (revision !== aiConfigRevision) return;
    const elapsed = Number.isFinite(result.latency_ms) ? `${(result.latency_ms / 1000).toFixed(1)}s` : t("web.settings.testAIConnection.b953bdf9a");
    const status = !result.ok && typeof result.status === "number" ? t("web.settings.testAIConnection.http_status", { status: result.status }) : "";
    const warning = result.warning ? `${t("separator.period")}${result.warning}` : "";
    aiTestNote(`${result.detail}${status} · ${elapsed} · ${result.model}${warning}`, result.ok);
  } catch (error) {
    if (revision === aiConfigRevision) aiTestNote(error.message, false);
  } finally {
    aiTesting = false;
    updateAIButtons();
  }
}

async function saveGoals() {
  if (inFlight.goals) return;
  const goals = validateGoalsForm();
  if (!goals) return;
  inFlight.goals = true;
  updateGoalsButtons();
  try {
    const updated = await post("/settings", { goals });
    renderGoalsSection(updated?.goals || goals);
    toast(t("web.settings.bind.248101058"));
  } catch (error) {
    toast(error.message, true);
  } finally {
    inFlight.goals = false;
    updateGoalsButtons();
  }
}

async function saveSync() {
  if (inFlight.sync) return;
  const form = $("sync-form");
  if (form && typeof form.reportValidity === "function" && !form.reportValidity()) return;
  inFlight.sync = true;
  updateSyncButtons();
  const interval = Number($("sync-interval").value);
  try {
    const updated = await post("/settings", { sync_interval_minutes: interval });
    renderSyncSection(updated?.sync_interval_minutes ?? interval);
    toast(t("web.settings.bind.9a0e4c03c"));
  } catch (error) {
    toast(error.message, true);
  } finally {
    inFlight.sync = false;
    updateSyncButtons();
  }
}

async function saveCredentials() {
  if (inFlight.gh) return;
  const form = $("gh-form");
  if (form && typeof form.reportValidity === "function" && !form.reportValidity()) return;
  const body = {
    client_id: $("gh-client-id").value.trim(),
    redirect_uri: $("gh-redirect-uri").value.trim(),
  };
  const secret = $("gh-client-secret").value.trim();
  if (secret) body.client_secret = secret;
  inFlight.gh = true;
  updateGHButtons();
  try {
    const updated = await post("/settings/credentials", body);
    renderGoogleHealthSection(updated);
    toast(t("web.settings.saveCredentials.99ae58228"));
  } catch (error) {
    toast(error.message, true);
  } finally {
    inFlight.gh = false;
    updateGHButtons();
  }
}

async function disconnect() {
  if (inFlight.gh || (!saved.gh.configured && !saved.gh.connected)) return;
  inFlight.gh = true;
  updateGHButtons();
  try {
    const updated = await post("/disconnect");
    renderGoogleHealthSection(updated);
    toast(t("web.settings.disconnect.d928c2c62"));
  } catch (error) {
    toast(error.message, true);
  } finally {
    inFlight.gh = false;
    updateGHButtons();
  }
}

let syncPollTimer = null;

function pollSync() {
  if (syncPollTimer !== null) clearInterval(syncPollTimer);
  const syncBtn = $("sync-now");
  if (syncBtn) syncBtn.disabled = true;
  syncPollTimer = setInterval(async () => {
    try {
      const status = await get("/sync/status");
      const progress = status.progress || {};
      const note = $("sync-note");
      if (progress.running) {
        const done = progress.days_completed ?? progress.completed ?? 0;
        const total = progress.days_total ?? progress.total ?? 0;
        note.textContent = t("web.settings.pollSync.96fd6ed0e", {p1: done, p2: total});
        return;
      }
      clearInterval(syncPollTimer);
      syncPollTimer = null;
      if (syncBtn) syncBtn.disabled = false;
      note.textContent = status.last_result && status.last_result.status === "ok" ? t("web.settings.pollSync.17a06ecc2") : t("web.settings.pollSync.668d1f64e");
      await loadRuns();
    } catch {
      clearInterval(syncPollTimer);
      syncPollTimer = null;
      if (syncBtn) syncBtn.disabled = false;
    }
  }, 1000);
}

async function syncNow() {
  const syncBtn = $("sync-now");
  if (syncBtn) syncBtn.disabled = true;
  try {
    await post("/sync", { days: 2 });
    toast(t("web.settings.syncNow.e4fe33414"));
    pollSync();
  } catch (error) {
    if (syncBtn) syncBtn.disabled = false;
    toast(error.message, true);
  }
}

async function clearData() {
  if (inFlight.clearData) return;
  const confirmText = $("clear-confirm").value.trim();
  if (confirmText !== "DELETE ALL DATA") {
    toast(t("web.settings.clearData.5b931319d"), true);
    updateClearDataButton();
    return;
  }
  inFlight.clearData = true;
  updateClearDataButton();
  try {
    await post("/data/clear", { confirm: confirmText });
    $("clear-confirm").value = "";
    toast(t("web.settings.clearData.2b0476ef2"));
    await loadRuns();
  } catch (error) {
    toast(error.message, true);
  } finally {
    inFlight.clearData = false;
    updateClearDataButton();
  }
}

function handleOauthBanner() {
  const params = new URLSearchParams(window.location.search);
  const oauth = params.get("oauth");
  if (!oauth) return;
  const banner = $("oauth-banner");
  if (oauth === "ok") {
    banner.textContent = t("web.settings.handleOauthBanner.3b2f7c816");
    banner.className = "banner ok";
  } else {
    banner.textContent = t("web.settings.handleOauthBanner.57b7153aa", {p1: params.get("message") || t("web.settings.handleOauthBanner.13a46616e")});
    banner.className = "banner error";
  }
  banner.hidden = false;
  window.history.replaceState({}, "", "/settings");
}

async function copyRedirectUri() {
  const input = $("gh-redirect-uri");
  if (!input || !input.value) return;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(input.value);
    } else {
      input.focus();
      input.select();
      document.execCommand?.("copy");
    }
    toast(t("web.settings.copy_uri.ok"));
  } catch {
    toast(t("web.settings.copy_uri.fail"), true);
  }
}

function bind() {
  $("gh-form").addEventListener("submit", (event) => { event.preventDefault(); saveCredentials(); });
  $("goals-form").addEventListener("submit", (event) => { event.preventDefault(); saveGoals(); });
  $("ai-form").addEventListener("submit", (event) => { event.preventDefault(); saveAI(); });
  $("sync-form").addEventListener("submit", (event) => { event.preventDefault(); saveSync(); });

  $("gh-client-id").addEventListener("input", syncGHDirty);
  $("gh-client-secret").addEventListener("input", syncGHDirty);
  $("gh-redirect-uri").addEventListener("input", syncGHDirty);

  const onGoalInput = () => { clearGoalsError(); syncGoalsDirty(); };
  $("goal-steps").addEventListener("input", onGoalInput);
  $("goal-sleep-hours").addEventListener("input", onGoalInput);
  $("goal-sleep-minutes").addEventListener("input", onGoalInput);

  $("ai-enabled").addEventListener("change", markAIConfigDirty);
  $("ai-base-url").addEventListener("input", () => { clearAIModels(); markAIConfigDirty(); });
  $("ai-model").addEventListener("input", markAIConfigDirty);
  $("ai-key").addEventListener("input", () => { clearAIModels(); markAIConfigDirty(); });
  $("ai-models").addEventListener("click", loadAIModels);
  $("ai-model-list").addEventListener("change", selectAIModel);
  $("ai-test").addEventListener("click", testAIConnection);

  $("sync-interval").addEventListener("change", syncSyncDirty);
  $("sync-now").addEventListener("click", syncNow);

  $("copy-redirect-uri")?.addEventListener("click", copyRedirectUri);
  $("connect-gh").addEventListener("click", () => {
    if (inFlight.gh || !saved.gh.configured || dirty.gh) return;
    window.location.href = "/oauth/start";
  });

  disconnectConfirm.bind();
  aiClearConfirm.bind();

  $("clear-confirm").addEventListener("input", updateClearDataButton);
  $("clear-data").addEventListener("click", clearData);

  document?.addEventListener?.("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (disconnectConfirm.isOpen()) {
      event.preventDefault();
      disconnectConfirm.close(true);
    } else if (aiClearConfirm.isOpen()) {
      event.preventDefault();
      aiClearConfirm.close(true);
    }
  });

  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("beforeunload", (event) => {
      if (!hasAnyDirtySection()) return;
      event.preventDefault();
      event.returnValue = "";
    });
  }
}

async function init() {
  if (!ensureFreshDocument(".settings-block")) return;
  initTheme();
  initSelects();
  bind();
  handleOauthBanner();
  updateClearDataButton();
  try {
    await refresh();
  } catch (error) {
    toast(error.message, true);
  }
}

initLanguage();
init();
