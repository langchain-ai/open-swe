const assert = require("node:assert/strict");
const { mkdtempSync, rmSync } = require("node:fs");
const { tmpdir } = require("node:os");
const { join } = require("node:path");
const { test } = require("node:test");

const { KeyboardShortcuts } = require("../build/keyboard-shortcuts.cjs");

function settings(t: import("node:test").TestContext) {
  const directory = mkdtempSync(join(tmpdir(), "robin-shortcuts-"));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const filename = join(directory, "shortcuts.json");
  return { filename, shortcuts: new KeyboardShortcuts(filename) };
}

test("a shortcut replaces its defaults and survives relaunch until reset", (t) => {
  const { filename, shortcuts } = settings(t);
  assert.equal(shortcuts.set("native:reload", "shift+mod+f8").ok, true);
  assert.equal(shortcuts.accelerators("reload")[0], "CmdOrCtrl+Shift+F8");
  assert.equal(shortcuts.isNativeAccelerator("CmdOrCtrl+R"), false);

  const restarted = new KeyboardShortcuts(filename);
  assert.deepEqual(restarted.snapshot().bindings, {
    "native:reload": "mod+shift+f8",
  });
  assert.equal(restarted.set("native:reload", null).ok, true);
  assert.equal(
    new KeyboardShortcuts(filename).isNativeAccelerator("CmdOrCtrl+R"),
    true,
  );
});

test("a moved shortcut stays valid after restart and cannot be reset onto another action", (t) => {
  const { filename, shortcuts } = settings(t);
  assert.equal(shortcuts.set("review-next-file", "shift+k").ok, true);
  assert.equal(shortcuts.set("native:reload", "mod+shift+f8").ok, true);
  assert.equal(shortcuts.set("review-next-file", "mod+r").ok, true);
  assert.equal(shortcuts.set("native:reload", null).ok, false);
  assert.deepEqual(new KeyboardShortcuts(filename).snapshot().bindings, {
    "review-next-file": "mod+r",
    "native:reload": "mod+shift+f8",
  });
});

test("rejects unknown actions, invalid accelerators and reserved shortcuts", (t) => {
  const { shortcuts } = settings(t);
  assert.equal(shortcuts.set("__proto__", "mod+f1").ok, false);
  assert.equal(shortcuts.set("native:reload", "j").ok, false);
  assert.equal(shortcuts.set("native:reload", "mod+q").ok, false);
  assert.equal(shortcuts.set("native:reload", "mod+mod+f1").ok, false);
  assert.equal(shortcuts.set("review-next-file", "mod+c").ok, false);
  assert.equal(shortcuts.set("submit-comment", "alt+backspace").ok, false);
  assert.equal(shortcuts.set("review-find-next", "e").ok, false);
  if (process.platform !== "darwin") {
    assert.equal(shortcuts.set("native:reload", "ctrl+q").ok, false);
    assert.equal(shortcuts.set("review-next-file", "f11").ok, false);
  }
  assert.deepEqual(shortcuts.snapshot().bindings, {});
});

test("separate inputs can share a saved shortcut without dropping it on relaunch", (t) => {
  const { filename, shortcuts } = settings(t);
  assert.equal(shortcuts.set("composer-send", "mod+shift+enter").ok, true);
  assert.equal(shortcuts.set("submit-comment", "mod+shift+enter").ok, true);
  assert.equal(shortcuts.set("composer-new-line", "mod+shift+enter").ok, false);
  assert.deepEqual(new KeyboardShortcuts(filename).snapshot().bindings, {
    "composer-send": "mod+shift+enter",
    "submit-comment": "mod+shift+enter",
  });
});

test("tab shortcuts are active only when enabled without discarding bindings", (t) => {
  const { filename, shortcuts } = settings(t);
  assert.equal(shortcuts.isNativeAccelerator("CmdOrCtrl+T"), false);
  assert.equal(shortcuts.isNativeAccelerator("CmdOrCtrl+W"), true);
  assert.equal(shortcuts.set("native:new-tab", "mod+f8").ok, false);

  const enabled = new KeyboardShortcuts(filename, true);
  assert.equal(enabled.isNativeAccelerator("CmdOrCtrl+T"), true);
  assert.equal(enabled.set("native:new-tab", "mod+f8").ok, true);

  const disabled = new KeyboardShortcuts(filename);
  assert.equal(disabled.isNativeAccelerator("CmdOrCtrl+F8"), false);
  assert.equal(disabled.set("native:reload", "mod+f9").ok, true);
  assert.deepEqual(
    new KeyboardShortcuts(filename, true).accelerators("new-tab"),
    ["CmdOrCtrl+F8"],
  );
});

test("a shortcut that collides with tab keys is kept until tabs are off again", (t) => {
  const { filename, shortcuts } = settings(t);
  assert.equal(shortcuts.set("native:reload", "mod+t").ok, true);
  assert.equal(shortcuts.set("composer-send", "mod+1").ok, true);

  const enabled = new KeyboardShortcuts(filename, true);
  assert.deepEqual(enabled.snapshot().bindings, {});
  assert.deepEqual(enabled.accelerators("new-tab"), ["CmdOrCtrl+T"]);
  assert.equal(enabled.set("native:developer-tools", "mod+f9").ok, true);

  const disabled = new KeyboardShortcuts(filename);
  assert.deepEqual(disabled.snapshot().bindings, {
    "native:reload": "mod+t",
    "composer-send": "mod+1",
    "native:developer-tools": "mod+f9",
  });
});

test("a newer choice replaces a stored shortcut that is waiting on tab keys", (t) => {
  const { filename, shortcuts } = settings(t);
  assert.equal(shortcuts.set("native:reload", "mod+t").ok, true);

  const enabled = new KeyboardShortcuts(filename, true);
  assert.equal(enabled.set("native:new-tab", "mod+f8").ok, true);
  assert.equal(enabled.set("review-next-file", "mod+t").ok, true);
  assert.equal(enabled.set("native:reload", null).ok, true);

  assert.deepEqual(new KeyboardShortcuts(filename).snapshot().bindings, {
    "review-next-file": "mod+t",
  });
});
