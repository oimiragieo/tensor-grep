import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, "../..");
const LAUNCHER_PATH = path.join(REPO_ROOT, "npm/bin/tg.js");

class ExitSignal extends Error {
  constructor(code) {
    super(`process.exit(${code})`);
    this.code = code;
  }
}

function loadLauncher({ hasBinary = true } = {}) {
  const rawSource = fs.readFileSync(LAUNCHER_PATH, "utf8");
  const source = rawSource.replace(/^#![^\r\n]*\r?\n/, "");

  const exitCodes = [];
  const killCalls = [];
  const stderrMessages = [];
  const spawnCalls = [];
  const handlers = {};

  const childMock = {
    on(event, handler) {
      handlers[event] = handler;
    },
  };

  const fakeRequire = (id) => {
    if (id === "fs") {
      return {
        existsSync: () => hasBinary,
      };
    }
    if (id === "path") {
      return path;
    }
    if (id === "child_process") {
      return {
        spawn(command, args, options) {
          spawnCalls.push({ command, args, options });
          return childMock;
        },
      };
    }
    throw new Error(`Unexpected require: ${id}`);
  };

  fakeRequire.resolve = (id) => {
    if (!hasBinary) {
      const err = new Error(`Cannot find module '${id}'`);
      err.code = "MODULE_NOT_FOUND";
      throw err;
    }
    return path.join(REPO_ROOT, "fake-pkg", "package.json");
  };

  const processStub = {
    platform: "linux",
    arch: "x64",
    pid: 42424,
    argv: ["node", LAUNCHER_PATH, "pattern", "src"],
    exit(code) {
      exitCodes.push(code);
      throw new ExitSignal(code);
    },
    kill(pid, signal) {
      killCalls.push({ pid, signal });
    },
  };

  const context = {
    require: fakeRequire,
    __dirname: path.join(REPO_ROOT, "npm/bin"),
    __filename: LAUNCHER_PATH,
    process: processStub,
    console: {
      error(...args) {
        stderrMessages.push(args.join(" "));
      },
    },
  };

  try {
    vm.runInNewContext(source, context, { filename: LAUNCHER_PATH });
  } catch (err) {
    if (!(err instanceof ExitSignal)) {
      throw err;
    }
  }

  function emitChild(event, ...args) {
    const handler = handlers[event];
    assert.ok(handler, `expected child '${event}' handler to be registered`);
    try {
      handler(...args);
    } catch (err) {
      if (!(err instanceof ExitSignal)) {
        throw err;
      }
    }
  }

  return { exitCodes, killCalls, stderrMessages, spawnCalls, emitChild };
}

test("missing native binary exits with code 2 and emits stderr diagnostic", () => {
  const run = loadLauncher({ hasBinary: false });
  assert.deepEqual(run.exitCodes, [2]);
  assert.equal(run.spawnCalls.length, 0);
  assert.equal(run.stderrMessages.length, 1);
  assert.match(run.stderrMessages[0], /native binary is missing/);
});

test("spawn error event exits with code 2 and emits stderr diagnostic", () => {
  const run = loadLauncher({ hasBinary: true });
  assert.equal(run.spawnCalls.length, 1);
  run.emitChild("error", new Error("ENOENT"));
  assert.deepEqual(run.exitCodes, [2]);
  assert.equal(run.stderrMessages.length, 1);
  assert.match(run.stderrMessages[0], /Failed to launch tensor-grep native binary: ENOENT/);
});

test("child exit with (null, null) exits with code 2", () => {
  const run = loadLauncher({ hasBinary: true });
  run.emitChild("exit", null, null);
  assert.deepEqual(run.exitCodes, [2]);
  assert.equal(run.killCalls.length, 0);
});

test("child exit with (1, null) preserves genuine no-match exit code 1", () => {
  const run = loadLauncher({ hasBinary: true });
  run.emitChild("exit", 1, null);
  assert.deepEqual(run.exitCodes, [1]);
  assert.equal(run.killCalls.length, 0);
});

test("child exit with (0, null) preserves exit code 0", () => {
  const run = loadLauncher({ hasBinary: true });
  run.emitChild("exit", 0, null);
  assert.deepEqual(run.exitCodes, [0]);
  assert.equal(run.killCalls.length, 0);
});

test("child exit with (null, SIGTERM) forwards signal via process.kill", () => {
  const run = loadLauncher({ hasBinary: true });
  run.emitChild("exit", null, "SIGTERM");
  assert.deepEqual(run.exitCodes, []);
  assert.deepEqual(run.killCalls, [{ pid: 42424, signal: "SIGTERM" }]);
});
