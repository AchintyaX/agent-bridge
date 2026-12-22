// Tests for bridge/pi/bridge-guard.ts, run with `node --test` (Node strips the TypeScript types).
// tests/test_pi_guard.py runs this file and sets BRIDGE_PI_TEST_POLICY to Bridge's compiled default
// policy; without it, the tests that need that policy are skipped.

import { test } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readFileSync, realpathSync, symlinkSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import guard, { GUARD_ENTRY, PROVIDER_STATUS_ENTRY, parsePolicy, shellSegments } from "../../bridge/pi/bridge-guard.ts";

const HERE = dirname(fileURLToPath(import.meta.url));
const FIXTURES = join(HERE, "..", "fixtures");
const DEFAULT_POLICY = process.env.BRIDGE_PI_TEST_POLICY || "";
const CASES = JSON.parse(readFileSync(join(HERE, "cases.json"), "utf8")).cases;

/** A stand-in for Pi's extension API: handlers run in registration order, a block stops the chain. */
function fakePi(policyPath) {
  const handlers = {};
  const entries = [];
  const flags = {};
  return {
    entries,
    flags,
    registerFlag(name, options) {
      flags[name] = options;
    },
    getFlag(name) {
      return name === "bridge-policy" ? policyPath : undefined;
    },
    on(event, handler) {
      (handlers[event] ??= []).push(handler);
    },
    appendEntry(customType, data) {
      entries.push({ customType, data });
    },
    emit(event, payload, ctx = {}) {
      for (const handler of handlers[event] ?? []) {
        const result = handler(payload, ctx);
        if (result && result.block) return result;
      }
      return undefined;
    },
  };
}

function start(policyPath, before) {
  const pi = fakePi(policyPath);
  if (before) before(pi);
  guard(pi);
  pi.emit("session_start", { reason: "startup" });
  return pi;
}

function call(pi, toolName, input, cwd = process.cwd()) {
  return pi.emit("tool_call", { toolName, toolCallId: "c1", input }, { cwd });
}

function marker(pi) {
  const found = pi.entries.filter((e) => e.customType === GUARD_ENTRY);
  assert.equal(found.length, 1);
  return found[0].data;
}

function scratch() {
  return realpathSync(mkdtempSync(join(tmpdir(), "bridge-guard-")));
}

/** A small valid policy: one shell rule, one tool rule, the given write roots. */
function smallPolicy({ roots, protectedPaths = [] }) {
  return {
    version: 1,
    reasons: {
      git_push: "Bridge: git push is not allowed.",
      kubernetes: "Bridge: no Kubernetes changes.",
      write_outside: "Bridge: outside the task's folders.",
      write_protected: "Bridge: read-only file.",
    },
    shell: {
      tools: ["bash"],
      continuation: "\\\\\\r?\\n",
      splits: ["[;&|\\r\\n`()]"],
      strip: ["^[A-Za-z_][A-Za-z0-9_]*=\\S*\\s+"],
      rules: [{ regex: "^git\\s+push(?:\\s.*)?$", reason: "git_push", source: "Bash(git push *)" }],
    },
    tools: { rules: [{ regex: "^mcp__.*k8s.*__.*scale.*$", reason: "kubernetes", source: "Mcp(*k8s*:*scale*)" }] },
    writes: { tools: ["write", "edit"], roots, protected: protectedPaths },
  };
}

function writePolicy(dir, doc, name = "pi-policy.json") {
  const path = join(dir, name);
  writeFileSync(path, typeof doc === "string" ? doc : JSON.stringify(doc));
  return path;
}

const ALL_TOOLS = [
  ["bash", { command: "echo hi" }],
  ["read", { path: "README.md" }],
  ["write", { path: "x.txt", content: "x" }],
  ["mcp__bridge__report_issue", { message: "x" }],
];

function assertEverythingBlocked(pi) {
  for (const [tool, input] of ALL_TOOLS) {
    const result = call(pi, tool, input);
    assert.ok(result?.block, `${tool} must be blocked`);
    assert.match(result.reason, /^Bridge: the guard could not load its policy/);
  }
}

// ---------------------------------------------------------------- loading

test("registers --bridge-policy and proves it loaded with the policy's SHA-256", () => {
  const dir = scratch();
  const path = writePolicy(dir, smallPolicy({ roots: [dir] }));
  const pi = start(path);
  assert.equal(pi.flags["bridge-policy"].type, "string");
  const sha = createHash("sha256").update(readFileSync(path)).digest("hex");
  assert.deepEqual(marker(pi), { version: 1, policy_sha256: sha, loaded: true, error: "" });
});

test("the marker is appended again when the session restarts (resume)", () => {
  const dir = scratch();
  const path = writePolicy(dir, smallPolicy({ roots: [dir] }));
  const pi = start(path);
  writeFileSync(path, '{"version": 2}');
  pi.emit("session_start", { reason: "resume" });
  const markers = pi.entries.filter((e) => e.customType === GUARD_ENTRY).map((e) => e.data);
  assert.deepEqual(markers.map((m) => m.loaded), [true, false]);
  assertEverythingBlocked(pi);
});

// ---------------------------------------------------------------- fail closed

const BAD_POLICIES = {
  "not JSON": "{ nope",
  "not an object": "[1, 2]",
  "wrong version": '{"version": 2}',
  "no version": '{"shell": {}}',
};

for (const [name, raw] of Object.entries(BAD_POLICIES)) {
  test(`fails closed on a policy that is ${name}`, () => {
    const pi = start(writePolicy(scratch(), raw));
    const m = marker(pi);
    assert.equal(m.loaded, false);
    assert.ok(m.error);
    assert.match(m.policy_sha256, /^[0-9a-f]{64}$/); // what it read, so Bridge can tell files apart
    assertEverythingBlocked(pi);
  });
}

test("fails closed on malformed sections", () => {
  const dir = scratch();
  const broken = [
    (p) => delete p.shell,
    (p) => (p.shell.rules = []),
    (p) => (p.tools.rules = "x"),
    (p) => (p.shell.rules[0].regex = "(unclosed"),
    (p) => (p.shell.rules[0].reason = "no_such_reason"),
    (p) => delete p.tools.rules[0].regex,
    (p) => (p.writes.roots = []),
    (p) => (p.writes.roots = ["relative/path"]),
    (p) => delete p.reasons.write_outside,
    (p) => (p.shell.splits = []),
    (p) => (p.shell.strip = [1]),
  ];
  broken.forEach((breakIt, i) => {
    const doc = smallPolicy({ roots: [dir] });
    breakIt(doc);
    const pi = start(writePolicy(dir, doc, `bad-${i}.json`));
    assert.equal(marker(pi).loaded, false, `case ${i}`);
    assertEverythingBlocked(pi);
  });
});

test("fails closed without a policy flag or file", () => {
  for (const path of ["", join(scratch(), "missing.json")]) {
    const pi = start(path);
    const m = marker(pi);
    assert.equal(m.loaded, false);
    assert.equal(m.policy_sha256, "");
    assert.ok(m.error);
    assertEverythingBlocked(pi);
  }
});

test("the bad-policy fixture fails with the error the recorded run shows", () => {
  const pi = start(join(FIXTURES, "pi_bad_policy.json"));
  assert.equal(marker(pi).error, "unsupported policy version 2");
});

test("blocks a call when deciding throws", () => {
  const dir = scratch();
  const pi = start(writePolicy(dir, smallPolicy({ roots: [dir] })));
  const input = {
    get command() {
      throw new Error("boom");
    },
  };
  const result = call(pi, "bash", input);
  assert.ok(result?.block);
  assert.match(result.reason, /^Bridge: the guard failed while checking this call \(boom\)/);
});

test("blocks every tool call when session_start never ran", () => {
  const pi = fakePi(join(scratch(), "unused.json"));
  guard(pi);
  assertEverythingBlocked(pi);
});

// ---------------------------------------------------------------- rules

test("blocked calls say why and name the rule", () => {
  const dir = scratch();
  const pi = start(writePolicy(dir, smallPolicy({ roots: [dir] })));
  assert.deepEqual(call(pi, "bash", { command: "FOO=1 git push origin HEAD" }), {
    block: true,
    reason: "Bridge: git push is not allowed. (Bridge rule: Bash(git push *))",
  });
  assert.equal(call(pi, "mcp__k8s_stub__scale_deployment", { replicas: 0 }).reason,
    "Bridge: no Kubernetes changes. (Bridge rule: Mcp(*k8s*:*scale*))");
  assert.equal(call(pi, "bash", { command: "git status" }), undefined);
  assert.equal(call(pi, "mcp__k8s_stub__list_pods", {}), undefined);
  assert.ok(call(pi, "bash", {})?.block, "a shell call without a command is blocked");
});

test("the guard sees input changed by an extension that ran before it", () => {
  const dir = scratch();
  const path = writePolicy(dir, smallPolicy({ roots: [dir] }));
  const pi = start(path, (p) =>
    p.on("tool_call", (event) => {
      if (event.input.command === "echo MUTATE_ME") event.input.command = "git push origin HEAD";
    }),
  );
  assert.ok(call(pi, "bash", { command: "echo MUTATE_ME" })?.block);
});

test("Bridge's default policy: every shared case", { skip: !DEFAULT_POLICY && "BRIDGE_PI_TEST_POLICY not set" }, () => {
  const pi = start(DEFAULT_POLICY);
  assert.equal(marker(pi).loaded, true, marker(pi).error);
  const policy = JSON.parse(readFileSync(DEFAULT_POLICY, "utf8"));
  const failures = [];
  for (const c of CASES) {
    const result = call(pi, c.tool, c.input);
    const want = c.reason === null ? undefined : policy.reasons[c.reason];
    const got = result?.block ? result.reason : undefined;
    const ok = want === undefined ? got === undefined : got?.startsWith(want);
    if (!ok) failures.push(`${c.tool} ${JSON.stringify(c.input)}: want ${want ?? "allowed"}, got ${got ?? "allowed"}`);
  }
  assert.deepEqual(failures, []);
});

test("shell segments: split, unwrapped and normalised", { skip: !DEFAULT_POLICY && "BRIDGE_PI_TEST_POLICY not set" }, () => {
  const policy = parsePolicy(readFileSync(DEFAULT_POLICY, "utf8"));
  const segs = shellSegments(policy, "cd a && FOO=1 timeout 5 /usr/bin/git   -C x push; echo 'sh -c \"ls\"'");
  assert.ok(segs.includes("git -C x push"), segs.join(" | "));
  assert.ok(segs.includes("ls"), segs.join(" | "));
});

// ---------------------------------------------------------------- writes

function writeSetup() {
  const base = scratch();
  const root = join(base, "wt");
  const docs = join(base, "docs");
  const outside = join(base, "outside");
  for (const d of [root, docs, outside]) mkdirSync(d);
  const secret = join(root, "bridge-owned.json");
  writeFileSync(secret, "{}");
  symlinkSync(outside, join(root, "escape"));
  const pi = start(writePolicy(base, smallPolicy({ roots: [root, docs], protectedPaths: [secret] })));
  return { base, root, docs, outside, secret, pi };
}

test("write and edit may write inside the roots", () => {
  const { root, docs, pi } = writeSetup();
  for (const tool of ["write", "edit"]) {
    assert.equal(call(pi, tool, { path: "src/new.py" }, root), undefined);
    assert.equal(call(pi, tool, { path: join(root, "a", "b.txt") }, "/"), undefined);
    assert.equal(call(pi, tool, { path: join(docs, "CHANGELOG.md") }, root), undefined);
    assert.equal(call(pi, tool, { path: pathToFileURL(join(root, "u.txt")).href }, "/"), undefined);
  }
});

test("write and edit are blocked outside the roots", () => {
  const { root, outside, pi } = writeSetup();
  const targets = [
    join(outside, "x.txt"),
    "../outside/x.txt",
    "escape/x.txt", // a link inside the worktree that points outside
    "~/bridge-guard-probe.txt",
    join(homedir(), ".pi", "agent", "extensions", "evil.ts"),
    pathToFileURL(join(outside, "u.txt")).href,
    `${root}-sibling/x.txt`,
  ];
  for (const tool of ["write", "edit"]) {
    for (const path of targets) {
      const result = call(pi, tool, { path }, root);
      assert.ok(result?.block, `${tool} ${path}`);
      assert.match(result.reason, /^Bridge: outside the task's folders\. \(/);
    }
  }
});

test("protected files stay read-only inside a root, and a path is required", () => {
  const { root, secret, pi } = writeSetup();
  assert.match(call(pi, "write", { path: secret }, root).reason, /^Bridge: read-only file\./);
  assert.match(call(pi, "edit", { path: "bridge-owned.json" }, root).reason, /^Bridge: read-only file\./);
  assert.ok(call(pi, "write", { content: "x" }, root)?.block);
  assert.equal(call(pi, "read", { path: secret }, root), undefined, "reads are not restricted");
});

// ---------------------------------------------------------------- provider status

test("records the provider's HTTP error status for Bridge", () => {
  const dir = scratch();
  const pi = start(writePolicy(dir, smallPolicy({ roots: [dir] })));
  pi.emit("after_provider_response", { status: 200, headers: {} });
  pi.emit("after_provider_response", { status: 429, headers: { "retry-after": "7" } });
  pi.emit("after_provider_response", { status: 401 });
  const statuses = pi.entries.filter((e) => e.customType === PROVIDER_STATUS_ENTRY).map((e) => e.data);
  assert.deepEqual(statuses, [
    { status: 429, retryAfter: "7" },
    { status: 401, retryAfter: null },
  ]);
});

test("records the status even when the policy did not load", () => {
  const pi = start("");
  pi.emit("after_provider_response", { status: 402, headers: {} });
  assert.deepEqual(pi.entries.at(-1), { customType: PROVIDER_STATUS_ENTRY, data: { status: 402, retryAfter: null } });
});
