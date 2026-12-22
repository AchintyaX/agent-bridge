// Bridge guard for Pi workers (loaded last with `pi -ne -e builtin:mcp -e bridge-guard.ts`).
//
// Pi has no permission system, so this extension is the prod-protection layer for Pi workers. It
// holds no rules of its own: Bridge compiles them from its deny lists into the policy file named by
// `--bridge-policy` (format: bridge/protection.py, "Pi"). This file only matches.
//
// - Proves it loaded: on session_start it appends a "bridge-guard" entry with the policy's SHA-256.
//   Bridge stops the worker at agent_start when the entry is missing, says loaded:false, or names a
//   policy other than the one Bridge wrote.
// - Fails closed: a missing, unreadable or malformed policy, or an unknown version, blocks every
//   tool call; so does any error while deciding.
// - Blocks, doesn't stop: a blocked call returns `{ block: true, reason }`, so the model reads why
//   and carries on.
// - Records the provider's HTTP error status ("bridge-provider-status") for Bridge's error
//   classification.
//
// Only Node built-ins are imported, never Pi's own packages (the extension API changes often), so
// `node --test` can load this file with a fake `pi` object. Type annotations stay erasable.

import { readFileSync, realpathSync } from "node:fs";
import { createHash } from "node:crypto";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

export const GUARD_VERSION = 1;
export const POLICY_VERSION = 1;
export const GUARD_ENTRY = "bridge-guard";
export const PROVIDER_STATUS_ENTRY = "bridge-provider-status";
const FLAG = "bridge-policy";
const MAX_STRIP_PASSES = 32;

type Rule = { regex: RegExp; reason: string; source: string };

export type Policy = {
  reasons: Record<string, string>;
  shellTools: Set<string>;
  continuation: RegExp;
  splits: RegExp[];
  strip: RegExp[];
  shellRules: Rule[];
  toolRules: Rule[];
  writeTools: Set<string>;
  writeRoots: string[];
  writeProtected: string[];
};

type Decision = { block: true; reason: string } | undefined;

function fail(message: string): never {
  throw new Error(message);
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function stringList(value: unknown, where: string): string[] {
  if (!Array.isArray(value) || !value.every((v) => typeof v === "string")) fail(`${where} must be a list of strings`);
  return value as string[];
}

function compile(pattern: string, where: string, flags = "i"): RegExp {
  try {
    return new RegExp(pattern, flags);
  } catch (e) {
    return fail(`${where}: invalid regex ${JSON.stringify(pattern)}`);
  }
}

function rules(value: unknown, where: string, reasons: Record<string, string>): Rule[] {
  if (!Array.isArray(value)) fail(`${where} must be a list`);
  return (value as unknown[]).map((r, i) => {
    if (!isObject(r) || typeof r.regex !== "string" || typeof r.reason !== "string") {
      fail(`${where}[${i}] needs "regex" and "reason"`);
    }
    if (typeof reasons[r.reason as string] !== "string") fail(`${where}[${i}] names an unknown reason`);
    return {
      regex: compile(r.regex as string, `${where}[${i}]`),
      reason: r.reason as string,
      source: typeof r.source === "string" ? r.source : "",
    };
  });
}

function absolutePaths(value: unknown, where: string): string[] {
  const list = stringList(value, where);
  if (!list.every((p) => isAbsolute(p))) fail(`${where} must hold absolute paths`);
  return list.map((p) => resolve(p));
}

/** Parse and check a policy document. Throws on anything unexpected (the caller fails closed). */
export function parsePolicy(raw: string): Policy {
  const doc: unknown = JSON.parse(raw);
  if (!isObject(doc)) fail("policy is not a JSON object");
  if (doc.version !== POLICY_VERSION) fail(`unsupported policy version ${JSON.stringify(doc.version)}`);
  const { reasons, shell, tools, writes } = doc;
  if (!isObject(reasons) || !Object.values(reasons).every((v) => typeof v === "string")) {
    fail("reasons must map names to messages");
  }
  if (!isObject(shell) || !isObject(tools) || !isObject(writes)) fail("policy needs shell, tools and writes");
  const why = reasons as Record<string, string>;
  for (const key of ["write_outside", "write_protected"]) {
    if (typeof why[key] !== "string") fail(`reasons.${key} is missing`);
  }
  if (typeof shell.continuation !== "string") fail("shell.continuation must be a regex");
  const policy: Policy = {
    reasons: why,
    shellTools: new Set(stringList(shell.tools, "shell.tools")),
    continuation: compile(shell.continuation, "shell.continuation", "g"),
    splits: stringList(shell.splits, "shell.splits").map((p, i) => compile(p, `shell.splits[${i}]`, "")),
    strip: stringList(shell.strip, "shell.strip").map((p, i) => compile(p, `shell.strip[${i}]`)),
    shellRules: rules(shell.rules, "shell.rules", why),
    toolRules: rules(tools.rules, "tools.rules", why),
    writeTools: new Set(stringList(writes.tools, "writes.tools")),
    writeRoots: absolutePaths(writes.roots, "writes.roots"),
    writeProtected: absolutePaths(writes.protected, "writes.protected"),
  };
  if (policy.splits.length === 0) fail("shell.splits is empty");
  if (policy.shellRules.length === 0 || policy.toolRules.length === 0) fail("policy has no shell or no tool rules");
  if (policy.writeRoots.length === 0) fail("writes.roots is empty");
  return policy;
}

function blocked(policy: Policy, rule: Rule): Decision {
  const reason = policy.reasons[rule.reason];
  return { block: true, reason: rule.source ? `${reason} (Bridge rule: ${rule.source})` : reason };
}

/** The simple commands a shell command may run, normalised the way the policy says. */
export function shellSegments(policy: Policy, command: string): string[] {
  const text = command.replace(policy.continuation, " ");
  const out = new Set<string>();
  for (const split of policy.splits) {
    for (const piece of text.split(split)) {
      let seg = piece.replace(/\s+/g, " ").trim();
      for (let pass = 0; pass < MAX_STRIP_PASSES; pass++) {
        const before = seg;
        for (const re of policy.strip) seg = seg.replace(re, "").trim();
        if (seg === before) break;
      }
      if (seg) out.add(seg);
    }
  }
  return [...out];
}

function checkShell(policy: Policy, input: Record<string, unknown>): Decision {
  if (typeof input.command !== "string") return { block: true, reason: "Bridge: shell call without a command string." };
  for (const seg of shellSegments(policy, input.command)) {
    for (const rule of policy.shellRules) if (rule.regex.test(seg)) return blocked(policy, rule);
  }
  return undefined;
}

/** Where a write tool would write, as Pi resolves it (`~`, file:// URLs, relative to cwd). */
export function writeTarget(path: string, cwd: string): string {
  let p = path;
  if (p === "~") p = homedir();
  else if (p.startsWith("~/")) p = join(homedir(), p.slice(2));
  if (/^file:\/\//i.test(p)) p = fileURLToPath(p);
  return isAbsolute(p) ? resolve(p) : resolve(cwd, p);
}

/** The real path of p: symlinks resolved in the deepest part that exists, the rest appended. */
export function realPath(p: string): string {
  const rest: string[] = [];
  let cur = p;
  for (;;) {
    try {
      const real = realpathSync(cur);
      return rest.length ? join(real, ...rest.reverse()) : real;
    } catch {
      const parent = dirname(cur);
      if (parent === cur) return p;
      rest.push(basename(cur));
      cur = parent;
    }
  }
}

function within(root: string, p: string): boolean {
  return p === root || p.startsWith(root.endsWith(sep) ? root : root + sep);
}

function checkWrite(policy: Policy, input: Record<string, unknown>, cwd: string): Decision {
  if (typeof input.path !== "string" || !input.path) {
    return { block: true, reason: "Bridge: write call without a path." };
  }
  const target = realPath(writeTarget(input.path, cwd));
  if (policy.writeProtected.some((p) => within(p, target))) {
    return { block: true, reason: `${policy.reasons.write_protected} (${target})` };
  }
  if (!policy.writeRoots.some((root) => within(root, target))) {
    return { block: true, reason: `${policy.reasons.write_outside} (${target})` };
  }
  return undefined;
}

/** The guard's decision for one tool call: undefined to allow, or a block with its reason. */
export function decide(policy: Policy, toolName: string, input: unknown, cwd: string): Decision {
  const args = isObject(input) ? input : {};
  for (const rule of policy.toolRules) if (rule.regex.test(toolName)) return blocked(policy, rule);
  if (policy.shellTools.has(toolName)) return checkShell(policy, args);
  if (policy.writeTools.has(toolName)) return checkWrite(policy, args, cwd);
  return undefined;
}

export default function bridgeGuard(pi: any) {
  pi.registerFlag(FLAG, { description: "Bridge guard policy file (written by Bridge)", type: "string", default: "" });
  let policy: Policy | null = null;
  let loadError = "the policy was never loaded";

  pi.on("session_start", () => {
    let sha = "";
    policy = null;
    try {
      const path = String(pi.getFlag(FLAG) ?? "");
      if (!path) fail(`no --${FLAG} file given`);
      const raw = readFileSync(path);
      sha = createHash("sha256").update(raw).digest("hex");
      policy = parsePolicy(raw.toString("utf8"));
      loadError = "";
    } catch (e: any) {
      policy = null;
      loadError = String(e?.message ?? e) || "unknown error";
    }
    pi.appendEntry(GUARD_ENTRY, { version: GUARD_VERSION, policy_sha256: sha, loaded: policy !== null, error: loadError });
  });

  pi.on("tool_call", (event: any, ctx: any) => {
    if (policy === null) {
      return { block: true, reason: `Bridge: the guard could not load its policy (${loadError}), so every tool call is blocked.` };
    }
    try {
      const cwd = typeof ctx?.cwd === "string" && ctx.cwd ? ctx.cwd : process.cwd();
      return decide(policy, String(event?.toolName ?? ""), event?.input, cwd);
    } catch (e: any) {
      return { block: true, reason: `Bridge: the guard failed while checking this call (${String(e?.message ?? e)}), so it is blocked.` };
    }
  });

  pi.on("after_provider_response", (event: any) => {
    const status = Number(event?.status);
    if (!Number.isInteger(status) || status < 400) return;
    const headers = isObject(event?.headers) ? event.headers : {};
    const retryAfter = headers["retry-after"] ?? headers["Retry-After"];
    pi.appendEntry(PROVIDER_STATUS_ENTRY, { status, retryAfter: typeof retryAfter === "string" ? retryAfter : null });
  });
}
