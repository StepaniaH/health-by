"""验证设置页分区表单隔离、睡眠时分校验、内联二次确认与前置按钮状态。"""

from __future__ import annotations

from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent.parent


def _run_node(script: str) -> None:
    result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_saving_goals_preserves_unsaved_ai_edits_and_converts_sleep_hours_minutes():
    _run_node(
        r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const nodes = new Map();
const node = () => {
  const item = {
    value: '', checked: false, hidden: false, disabled: false, textContent: '', dataset: {}, children: [], events: {},
    validityMessage: '', reportCalls: 0,
    setCustomValidity(msg) { this.validityMessage = String(msg || ''); },
    reportValidity() { this.reportCalls += 1; return !this.validityMessage; },
    replaceChildren(...items) { this.children = items; },
    appendChild(child) { this.children.push(child); },
    addEventListener(name, fn) { (this.events[name] ||= []).push(fn); },
    dispatch(name, event = {}) { for (const fn of (this.events[name] || [])) fn(event); },
    focus() {},
  };
  return item;
};
const docEvents = {};
const winEvents = {};
const document = {
  getElementById(id) { if (!nodes.has(id)) nodes.set(id, node()); return nodes.get(id); },
  createElement: node,
  querySelectorAll: () => [],
  addEventListener(name, fn) { (docEvents[name] ||= []).push(fn); },
};
const windowObj = {
  location: { search: '', href: 'http://127.0.0.1/settings' },
  addEventListener(name, fn) { (winEvents[name] ||= []).push(fn); },
};
let settingsState = {
  version: '1.0.0',
  default_redirect_uri: 'http://127.0.0.1:8765/oauth/callback',
  google_health: { configured: false, connected: false, needs_reconnect: false, client_id: '', has_client_secret: false, redirect_uri: 'http://127.0.0.1:8765/oauth/callback' },
  goals: { steps: 8000, sleep_minutes: 480 },
  sync_interval_minutes: 360,
  ai: { enabled: false, base_url: 'http://127.0.0.1:11434/v1', model: 'qwen2.5:3b', has_api_key: true },
};
const gets = [], posts = [];
const sandbox = {
  document, window: windowObj, URL, URLSearchParams, toast() {},
  get: async (path) => { gets.push(path); return path === '/settings' ? structuredClone(settingsState) : { runs: [] }; },
  post: async (path, body) => {
    posts.push({ path, body });
    if (path === '/settings' && body.goals) {
      settingsState.goals = { ...settingsState.goals, ...body.goals };
      return structuredClone(settingsState);
    }
    return structuredClone(settingsState);
  },
};
vm.createContext(sandbox);
for (const file of ['i18n-messages.js', 'i18n.js', 'settings.js']) {
  vm.runInContext(
    fs.readFileSync('health_by/web/js/' + file, 'utf8')
      .replace(/^import .*;$/gm, '').replace(/^export /gm, '')
      .replace(/^initLanguage\(\);$/gm, '').replace(/\ninit\(\);\s*$/, ''),
    sandbox,
  );
}
(async () => {
  sandbox.bind();
  await sandbox.refresh();
  assert.equal(gets.filter(p => p === '/settings').length, 1);
  assert.equal(nodes.get('goal-sleep-hours').value, '8');
  assert.equal(nodes.get('goal-sleep-minutes').value, '0');
  assert.equal(nodes.get('ai-dirty').hidden, true);
  assert.equal(nodes.get('goals-dirty').hidden, true);

  // Edit Section 03 (AI) without saving.
  nodes.get('ai-base-url').value = 'https://draft.example/v1';
  nodes.get('ai-base-url').dispatch('input');
  nodes.get('ai-model').value = 'draft-model';
  nodes.get('ai-model').dispatch('input');
  assert.equal(nodes.get('ai-dirty').hidden, false);

  // beforeunload guard should activate when any section is dirty.
  let prevented = false;
  const unloadEvent = { preventDefault() { prevented = true; }, returnValue: undefined };
  for (const fn of winEvents.beforeunload || []) fn(unloadEvent);
  assert.equal(prevented, true);

  // Edit Section 02 to 7 h 30 min and submit.
  nodes.get('goal-steps').value = '9500';
  nodes.get('goal-steps').dispatch('input');
  nodes.get('goal-sleep-hours').value = '7';
  nodes.get('goal-sleep-hours').dispatch('input');
  nodes.get('goal-sleep-minutes').value = '30';
  nodes.get('goal-sleep-minutes').dispatch('input');
  assert.equal(nodes.get('goals-dirty').hidden, false);

  await sandbox.saveGoals();

  // Only POST /settings was sent, no extra GET /settings refresh.
  assert.equal(gets.filter(p => p === '/settings').length, 1);
  assert.equal(posts.length, 1);
  assert.deepEqual(JSON.parse(JSON.stringify(posts[0])), { path: '/settings', body: { goals: { steps: 9500, sleep_minutes: 450 } } });

  // Section 02 is clean and shows 7h 30m; Section 03 kept its unsaved draft and dirty badge.
  assert.equal(nodes.get('goals-dirty').hidden, true);
  assert.equal(nodes.get('goal-sleep-hours').value, '7');
  assert.equal(nodes.get('goal-sleep-minutes').value, '30');
  assert.equal(nodes.get('ai-base-url').value, 'https://draft.example/v1');
  assert.equal(nodes.get('ai-model').value, 'draft-model');
  assert.equal(nodes.get('ai-dirty').hidden, false);

  // Reload restores 7h 30m from sleep_minutes: 450.
  await sandbox.refresh();
  assert.equal(nodes.get('goal-sleep-hours').value, '7');
  assert.equal(nodes.get('goal-sleep-minutes').value, '30');
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    )


def test_goal_validation_blocks_invalid_steps_and_sleep_before_posting():
    _run_node(
        r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const nodes = new Map();
const node = () => ({
  value: '', checked: false, hidden: true, disabled: false, textContent: '', dataset: {}, children: [], events: {},
  validityMessage: '', reportCalls: 0,
  setCustomValidity(msg) { this.validityMessage = String(msg || ''); },
  reportValidity() { this.reportCalls += 1; return !this.validityMessage; },
  replaceChildren(...items) { this.children = items; },
  appendChild(child) { this.children.push(child); },
  addEventListener(name, fn) { (this.events[name] ||= []).push(fn); },
  focus() {},
});
const document = {
  getElementById(id) { if (!nodes.has(id)) nodes.set(id, node()); return nodes.get(id); },
  createElement: node,
  querySelectorAll: () => [],
};
const posts = [];
const sandbox = {
  document, window: {}, URL, URLSearchParams, toast() {},
  get: async (path) => path === '/settings'
    ? { goals: { steps: 8000, sleep_minutes: 480 }, google_health: {}, ai: { enabled: false, base_url: '', model: '', has_api_key: false }, sync_interval_minutes: 360 }
    : { runs: [] },
  post: async (path, body) => { posts.push({ path, body }); return {}; },
};
vm.createContext(sandbox);
for (const file of ['i18n-messages.js', 'i18n.js', 'settings.js']) {
  vm.runInContext(
    fs.readFileSync('health_by/web/js/' + file, 'utf8')
      .replace(/^import .*;$/gm, '').replace(/^export /gm, '')
      .replace(/^initLanguage\(\);$/gm, '').replace(/\ninit\(\);\s*$/, ''),
    sandbox,
  );
}
(async () => {
  await sandbox.refresh();

  // Negative steps should be blocked with inline error and no POST.
  nodes.get('goal-steps').value = '-500';
  await sandbox.saveGoals();
  assert.equal(posts.length, 0);
  assert.equal(nodes.get('goals-error').hidden, false);
  assert.ok(nodes.get('goals-error').textContent.length > 0);
  assert.ok(nodes.get('goals-form').reportCalls >= 1);

  // 0 hours 0 minutes should be blocked with inline error and no POST.
  nodes.get('goal-steps').value = '8000';
  nodes.get('goal-sleep-hours').value = '0';
  nodes.get('goal-sleep-minutes').value = '0';
  await sandbox.saveGoals();
  assert.equal(posts.length, 0);
  assert.equal(nodes.get('goals-error').hidden, false);
  assert.ok(nodes.get('goals-error').textContent.length > 0);

  // 24 hours 15 minutes (> 1440 min) should also be blocked.
  nodes.get('goal-sleep-hours').value = '24';
  nodes.get('goal-sleep-minutes').value = '15';
  await sandbox.saveGoals();
  assert.equal(posts.length, 0);
  assert.equal(nodes.get('goals-error').hidden, false);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    )


def test_inline_confirmations_and_prerequisite_button_guards():
    _run_node(
        r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const nodes = new Map();
const node = () => ({
  value: '', checked: false, hidden: false, disabled: false, textContent: '', dataset: {}, children: [], events: {},
  focused: false,
  replaceChildren(...items) { this.children = items; },
  appendChild(child) { this.children.push(child); },
  addEventListener(name, fn) { (this.events[name] ||= []).push(fn); },
  async dispatch(name, event = {}) { for (const fn of (this.events[name] || [])) await fn(event); },
  focus() { this.focused = true; },
});
const docEvents = {};
const document = {
  getElementById(id) { if (!nodes.has(id)) nodes.set(id, node()); return nodes.get(id); },
  createElement: node,
  querySelectorAll: () => [],
  addEventListener(name, fn) { (docEvents[name] ||= []).push(fn); },
};
let confirmCalled = false;
const windowObj = {
  confirm() { confirmCalled = true; return true; },
  addEventListener() {},
};
let ghState = { configured: false, connected: false, needs_reconnect: false, client_id: '', has_client_secret: false, redirect_uri: 'http://127.0.0.1:8765/oauth/callback' };
let aiState = { enabled: true, base_url: 'http://127.0.0.1:11434/v1', model: 'qwen2.5:3b', has_api_key: true };
const posts = [];
const sandbox = {
  document, window: windowObj, URL, URLSearchParams, toast() {},
  get: async (path) => path === '/settings'
    ? { default_redirect_uri: ghState.redirect_uri, google_health: { ...ghState }, goals: { steps: 8000, sleep_minutes: 480 }, sync_interval_minutes: 360, ai: { ...aiState } }
    : { runs: [] },
  post: async (path, body) => {
    posts.push({ path, body });
    if (path === '/settings/credentials') {
      ghState = { ...ghState, configured: true, client_id: body.client_id, has_client_secret: true };
      return { default_redirect_uri: ghState.redirect_uri, google_health: { ...ghState } };
    }
    if (path === '/disconnect') {
      ghState = { ...ghState, configured: false, connected: false, client_id: '', has_client_secret: false };
      return { ok: true, default_redirect_uri: ghState.redirect_uri, google_health: { ...ghState } };
    }
    if (path === '/settings/ai' && body.clear_api_key) {
      aiState = { ...aiState, has_api_key: false };
      return { ...aiState };
    }
    return {};
  },
};
vm.createContext(sandbox);
for (const file of ['i18n-messages.js', 'i18n.js', 'settings.js']) {
  vm.runInContext(
    fs.readFileSync('health_by/web/js/' + file, 'utf8')
      .replace(/^import .*;$/gm, '').replace(/^export /gm, '')
      .replace(/^initLanguage\(\);$/gm, '').replace(/\ninit\(\);\s*$/, ''),
    sandbox,
  );
}
(async () => {
  document.getElementById('gh-disconnect-confirm').hidden = true;
  document.getElementById('ai-clear-confirm').hidden = true;
  sandbox.bind();
  await sandbox.refresh();

  // Prerequisite states when unconfigured & disconnected.
  assert.equal(nodes.get('connect-gh').disabled, true);
  assert.equal(nodes.get('disconnect-gh').disabled, true);
  assert.equal(nodes.get('clear-data').disabled, true);

  // Clear-data enables only on exact trimmed 'DELETE ALL DATA'.
  nodes.get('clear-confirm').value = 'DELETE ALL';
  await nodes.get('clear-confirm').dispatch('input');
  assert.equal(nodes.get('clear-data').disabled, true);
  nodes.get('clear-confirm').value = '  DELETE ALL DATA  ';
  await nodes.get('clear-confirm').dispatch('input');
  assert.equal(nodes.get('clear-data').disabled, false);

  // Saving credentials enables #connect-gh and #disconnect-gh.
  nodes.get('gh-client-id').value = 'client-123';
  nodes.get('gh-client-secret').value = 'secret-123';
  await nodes.get('gh-client-id').dispatch('input');
  assert.equal(nodes.get('connect-gh').disabled, true);
  await sandbox.saveCredentials();
  assert.equal(nodes.get('connect-gh').disabled, false);
  assert.equal(nodes.get('disconnect-gh').disabled, false);

  // Unsaved edits in Section 01 disable #connect-gh again.
  nodes.get('gh-client-id').value = 'client-edited';
  await nodes.get('gh-client-id').dispatch('input');
  assert.equal(nodes.get('connect-gh').disabled, true);

  // Clicking #disconnect-gh opens inline confirmation bar (no window.confirm, no immediate POST).
  const postsBeforeDisconnect = posts.length;
  await nodes.get('disconnect-gh').dispatch('click');
  assert.equal(confirmCalled, false);
  assert.equal(posts.length, postsBeforeDisconnect);
  assert.equal(nodes.get('gh-disconnect-confirm').hidden, false);
  assert.equal(nodes.get('disconnect-gh').hidden, true);

  // Pressing Escape dismisses without mutating data.
  for (const fn of docEvents.keydown || []) fn({ key: 'Escape', preventDefault() {} });
  assert.equal(nodes.get('gh-disconnect-confirm').hidden, true);
  assert.equal(nodes.get('disconnect-gh').hidden, false);
  assert.equal(posts.length, postsBeforeDisconnect);

  // Re-open and confirm disconnect executes POST /disconnect.
  await nodes.get('disconnect-gh').dispatch('click');
  await nodes.get('gh-disconnect-confirm-yes').dispatch('click');
  assert.equal(confirmCalled, false);
  assert.equal(posts.at(-1).path, '/disconnect');
  assert.equal(nodes.get('disconnect-gh').disabled, true);
  assert.equal(nodes.get('connect-gh').disabled, true);

  // Clicking #ai-clear-key opens inline confirm bar instead of immediate deletion.
  const postsBeforeClearAI = posts.length;
  await nodes.get('ai-clear-key').dispatch('click');
  assert.equal(posts.length, postsBeforeClearAI);
  assert.equal(nodes.get('ai-clear-confirm').hidden, false);
  // Cancel closes without POST.
  await nodes.get('ai-clear-confirm-cancel').dispatch('click');
  assert.equal(nodes.get('ai-clear-confirm').hidden, true);
  assert.equal(posts.length, postsBeforeClearAI);
  // Confirm executes POST /settings/ai with clear_api_key: true.
  await nodes.get('ai-clear-key').dispatch('click');
  await nodes.get('ai-clear-confirm-yes').dispatch('click');
  assert.deepEqual(JSON.parse(JSON.stringify(posts.at(-1))), { path: '/settings/ai', body: { clear_api_key: true } });
  assert.equal(nodes.get('ai-clear-key').disabled, true);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    )
