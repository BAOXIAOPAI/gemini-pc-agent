const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const root = path.resolve(__dirname, "..");
const source = fs.readFileSync(path.join(root, "web/i18n.js"), "utf8");
const isolatedSource = source.replace(/\}\)\(\);\s*$/, "window.__DICT = DICT;\n})();");
assert.notEqual(isolatedSource, source, "i18n module must expose its dictionaries in the isolated test context");
const window = { addEventListener() {}, dispatchEvent() {} };
const document = { addEventListener() {}, documentElement: {}, querySelectorAll() { return []; } };
const localStorage = { getItem() { return null; }, setItem() {} };
vm.runInNewContext(isolatedSource, {
  window,
  document,
  localStorage,
  navigator: { language: "en" },
  CustomEvent: function CustomEvent() {},
});

const { en, zh } = window.__DICT;
assert.deepEqual(Object.keys(en).sort(), Object.keys(zh).sort(), "English and Simplified Chinese key sets must match");

const html = fs.readFileSync(path.join(root, "web/index.html"), "utf8");
const app = fs.readFileSync(path.join(root, "web/app.js"), "utf8");
const used = new Set();
for (const match of html.matchAll(/data-i18n(?:-html|-placeholder|-title|-aria-label|-ph)?="([\w]+)"/g)) used.add(match[1]);
for (const match of app.matchAll(/\bi18n(?:Or)?\("([\w]+)"/g)) used.add(match[1]);
for (const key of used) {
  assert.ok(Object.hasOwn(en, key), `missing English key: ${key}`);
  assert.ok(Object.hasOwn(zh, key), `missing Simplified Chinese key: ${key}`);
  const vars = (value) => [...String(value).matchAll(/\{([\w]+)\}/g)].map((item) => item[1]).sort();
  assert.deepEqual(vars(en[key]), vars(zh[key]), `placeholder mismatch: ${key}`);
}

for (const key of ["nav_workspace", "tab_workspace_title", "tab_logs_title", "log_live_interval", "log_auto_scroll", "log_paused"]) {
  assert.ok(Object.hasOwn(en, key) && Object.hasOwn(zh, key), `translated upstream Dashboard key missing: ${key}`);
}
assert.equal(zh.card_autostart, "自启与访问范围");
for (const key of ["status_online", "status_down", "status_active", "status_stale", "status_healthy", "status_check", "status_off", "status_public", "status_private", "status_auto_on", "status_auto_off"]) {
  assert.equal(en[key], zh[key], `KPI status label must stay concise and English: ${key}`);
}
console.log(`English/Chinese Dashboard localization passed (${used.size} referenced keys, ${Object.keys(en).length} matched dictionary keys).`);
