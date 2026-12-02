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
  assert.equal(shortcuts.set("native:next-tab", "shift+mod+f8").ok, true);
  assert.equal(shortcuts.accelerators("next-tab")[0], "CmdOrCtrl+Shift+F8");
  assert.equal(shortcuts.isNativeAccelerator("Ctrl+Tab"), false);

  const restarted = new KeyboardShortcuts(filename);
  assert.deepEqual(restarted.snapshot().bindings, {
    "native:next-tab": "mod+shift+f8",
  });
  assert.equal(restarted.set("native:next-tab", null).ok, true);
  assert.equal(
    new KeyboardShortcuts(filename).isNativeAccelerator("Ctrl+Tab"),
    true,
  );
});

test("a moved shortcut stays valid after restart and cannot be reset onto another action", (t) => {
  const { filename, shortcuts } = settings(t);
  assert.equal(shortcuts.set("review-next-file", "shift+k").ok, true);
  assert.equal(shortcuts.set("native:next-tab", "mod+shift+f8").ok, true);
  assert.equal(shortcuts.set("review-next-file", "ctrl+tab").ok, true);
  assert.equal(shortcuts.set("native:next-tab", null).ok, false);
  assert.deepEqual(new KeyboardShortcuts(filename).snapshot().bindings, {
    "review-next-file": "ctrl+tab",
    "native:next-tab": "mod+shift+f8",
  });
});

test("rejects unknown actions, invalid accelerators and reserved shortcuts", (t) => {
  const { shortcuts } = settings(t);
  assert.equal(shortcuts.set("__proto__", "mod+f1").ok, false);
  assert.equal(shortcuts.set("native:next-tab", "j").ok, false);
  assert.equal(shortcuts.set("native:next-tab", "mod+q").ok, false);
  assert.equal(shortcuts.set("native:next-tab", "mod+mod+f1").ok, false);
  assert.equal(shortcuts.set("review-next-file", "mod+c").ok, false);
  assert.equal(shortcuts.set("submit-comment", "alt+backspace").ok, false);
  assert.equal(shortcuts.set("review-find-next", "e").ok, false);
  if (process.platform !== "darwin") {
    assert.equal(shortcuts.set("native:next-tab", "ctrl+q").ok, false);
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
