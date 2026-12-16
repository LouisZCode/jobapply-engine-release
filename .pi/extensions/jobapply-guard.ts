// jobapply-guard — Pi adapter for the job-application routine's guard.
//
// "One brain, many mouths": the enforcement logic stays in the original, untouched
// script in claude_applicator/ — guard_hook.py (deny). This file is only a mouth: it
// translates Pi tool names into the Claude vocabulary the guard speaks, feeds it the
// same stdin JSON it gets from Claude Code, and maps its exit code onto Pi's
// tool_call verdict:
//
//   guard_hook.py  exit 2  →  { block: true, reason: <stderr> }   (deny reaches the model)
//
// Pacing is not ported: this product's routine paces on the model side (the sleeps in
// CLAUDE.md), so there is no pace handler here and no sleep anywhere. The ONE result
// handler on this branch is the BROWSER-002 click observer (see below) — it never
// sleeps, it only feeds browser_click results to the guard brain.
//
// Arming: JOBAPPLY_GUARD=1 — the SAME env var the wrappers (run_scheduled.sh,
// run_mail_agent.sh) export. Without it the handler below is a complete no-op, so
// interactive human sessions in this repo are never guarded.
//
// MCP servers: at load (session start) this extension registers the two servers the
// routine needs — playwright (attaches to the user's Chrome over CDP, writes into the
// user's output dir) and sqlite (the repo's applications.db) — from the JOBAPPLY_*
// environment, so nothing is hard-coded per user. Registered while the extension loads,
// they connect when the session starts, together with the mcp.json servers. Both are
// registered with exposure "direct" and a one-line description (BROWSER-001, Part A):
// the worker model must SEE mcp__playwright__browser_* and mcp__sqlite__* as declared
// tools — the codemode default would hide them, and a worker with no visible browser
// tool falls back to hand-rolled CDP scripts (exactly the TL-006/TL-011 accident).
//
// BROWSER-002 (2026-12-13, TL-016): the playwright server also gets --init-page — the
// bring-to-front script, so the tab the tool drives sits in Chrome's front and clicks
// see animation frames (a hidden tab gets none and every click times out). worker_lib.sh
// `_worker_argv` exports JOBAPPLY_INIT_PAGE (absolute) for BOTH branches: the claude
// branch expands the ${JOBAPPLY_INIT_PAGE:-browser_front_init.js} token in
// claude_applicator/.mcp.json (the ONE source of the pinned server versions — this file
// mirrors those pins inline and guard_ext_check.mjs pins the mirror); the pi branch reads
// the same env var here, fallback <engine dir>/browser_front_init.js. A MISSING file is
// fail-closed the way this adapter fails everything else: the server registers WITHOUT
// --init-page and, while armed, every mcp__playwright__* call denies with GUARD BLOCKED
// and the missing path — the round must not run hidden-tab-blind. (The wrapper-side
// self-test already refuses the round on a missing file; this is the in-session
// backstop.) Unarmed human sessions are never touched (arming contract).
//
// BROWSER-001 circuit breaker (Part C): a guard deny whose reason starts with
// "BROWSER-001:" (Chrome driven by script) blocks the call AND calls ctx.abort(), so
// the pi worker stops the run at once. Claude cannot be aborted from a hook; there the
// wrapper ends that round off the browser report instead (routine's part).
//
// BROWSER-002 (owner pick 2026-12-12, p1: "clicks must go through the Playwright tool;
// if the AI has to switch to scripts, the round stops"): the guard brain denies page
// actions inside browser_evaluate and browser_run_code_unsafe outright (PreToolUse,
// same path as every other deny). For the mechanical click-stop the adapter ALSO
// observes results: pi's tool_result event (fired after execution; a blocked call
// never reaches it) is translated into the same PostToolUse payload the Claude hook
// gets, so both runners share one per-round two-timeout counter in the guard. The
// handler is observe-only — it returns no patch, so the result the model sees is
// untouched — and never sleeps. When the guard trips, it denies every further
// browser_* call with "RED FLAG: BROWSER_CLICK ..." and writes one BLOCKED line into
// $JOBAPPLY_BROWSER_REPORT, which the wrappers grep to end the round even if the
// model ignores the instruction (browser_stop_reason, run_scheduled.sh/apply_one.sh).
//
// Install/load: this file lives at <repo>/.pi/extensions/, so Pi auto-loads it for any
// session started in the repo. Explicit: pi -ne -e .pi/extensions/jobapply-guard.ts
// (the worker_lib.sh pi branch does exactly that, keeping discovery off).
//
// Design rules (portable hooks, HOOKS-001): defensive stdin JSON, tool-name aliases in
// exactly one place, verdicts via exit code AND structured result, stdlib-only spawns.

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";

// Resolve the brains (and the repo's engine directory) relative to THIS file, so the
// adapter is location-independent and the brains stay script-relative (they resolve
// their own config/db paths).
const GUARD = new URL("../../claude_applicator/guard_hook.py", import.meta.url).pathname;
const ENGINE_DIR = new URL("../../claude_applicator", import.meta.url).pathname;

// Per-user paths from the environment — the wrappers export these before launching the
// worker (MULTI-001/MULTI-002b); defaults keep a repo-relative session working.
const DATA_ROOT = process.env.JOBAPPLY_DATA ?? ENGINE_DIR;
const CDP_PORT = process.env.JOBAPPLY_CDP_PORT ?? "9222";
const OUTPUT_DIR = `${DATA_ROOT}/output`;
const DB_PATH = `${ENGINE_DIR}/applications.db`;

// Pi tool name → Claude Code tool name the brains expect.
// mcp__sqlite__* and mcp__playwright__browser_* pass through unchanged — Pi uses the
// same mcp__<server>__<tool> naming Claude Code does.
const TOOL_ALIASES: Record<string, string> = {
	bash: "Bash",
	edit: "Edit",
	write: "Write",
};

// Pi's edit/write input uses `path`; the brains read `file_path`/`notebook_path`.
// Augment a copy — never mutate the caller's input object.
function toHookInput(piToolName: string, input: unknown): Record<string, unknown> {
	const tin: Record<string, unknown> = { ...(input as Record<string, unknown> ?? {}) };
	if (tin.path !== undefined && tin.file_path === undefined) {
		tin.file_path = tin.path;
	}
	return tin;
}

function runHook(script: string, payload: unknown, timeoutMs: number) {
	return spawnSync("python3", [script], {
		input: JSON.stringify(payload),
		encoding: "utf8",
		timeout: timeoutMs,
		// JOBAPPLY_GUARD + optional JOBAPPLY_* path overrides pass straight through.
		env: process.env,
	});
}

export default function (pi: ExtensionAPI) {
	// ---- MCP servers the routine needs, from the environment (session start) ----
	// BROWSER-002: resolved HERE (not at module top) so a re-registration picks up a
	// changed JOBAPPLY_INIT_PAGE — the wrapper exports it right before launching pi.
	const INIT_PAGE = process.env.JOBAPPLY_INIT_PAGE ?? `${ENGINE_DIR}/browser_front_init.js`;
	const INIT_PAGE_MISSING = !existsSync(INIT_PAGE);
	pi.registerMcpServer("playwright", {
		command: "npx",
		args: [
			"-y",
			"@playwright/mcp@0.0.80",
			"--cdp-endpoint",
			`http://127.0.0.1:${CDP_PORT}`,
			"--output-dir",
			OUTPUT_DIR,
			// Bring-to-front init page — only when the script is really there; a
			// missing file is fail-closed in the armed tool_call handler below.
			...(INIT_PAGE_MISSING ? [] : ["--init-page", INIT_PAGE]),
		],
		// BROWSER-001: direct — declared to the model like a built-in tool, not buried
		// behind codemode tool search.
		exposure: "direct",
		description:
			"The application's browser: drive the user's Chrome (navigate, fill forms, click, read pages) via mcp__playwright__browser_* — never by script.",
	});
	pi.registerMcpServer("sqlite", {
		command: "uvx",
		// pydantic pinned too: unpinned, uvx pulls pydantic 2.14 and mcp 1.6.0 dies on import
		// (ImportError eval_type_backport) — the worker then had no sqlite tools (TL-013).
		// --python 3.12 (FRESHMAC-001, TL-074): unpinned, uvx takes the newest Python on the Mac
		// (Homebrew 3.15); pydantic-core 2.33.2 has no wheel for it, the source build needs Rust
		// and fails — a fresh account had no database tool. uv downloads 3.12 when missing.
		args: ["--python", "3.12", "--with", "mcp==1.6.0", "--with", "pydantic==2.11.9", "mcp-server-sqlite", "--db-path", DB_PATH],
		exposure: "direct",
		description: "The applications database: SELECT and plain INSERT via mcp__sqlite__*.",
	});

	// ---- PreToolUse: guard verdict (no sleep — pacing is model-side in this product) ----
	pi.on("tool_call", async (event, ctx) => {
		if (process.env.JOBAPPLY_GUARD !== "1") return; // unarmed: full pass-through

		// BROWSER-002 fail-closed backstop: no init-page script → no bring-to-front →
		// a hidden tab would time out every click. Deny the browser server outright;
		// plain deny (no BROWSER-001: prefix — this must not abort, the model reports).
		if (INIT_PAGE_MISSING && event.toolName.startsWith("mcp__playwright__")) {
			return {
				block: true,
				reason:
					`GUARD BLOCKED: the BROWSER-002 init-page script is missing at ${INIT_PAGE} — ` +
					"the browser tab cannot be brought to front, and a hidden tab times out every click, " +
					"so the round must not run. Per the contract, do not retry another way - write an " +
					"'ISSUE:' line describing the problem to your run log and continue.",
			};
		}

		const tool = TOOL_ALIASES[event.toolName] ?? event.toolName;
		const payload = {
			hook_event_name: "PreToolUse",
			tool_name: tool,
			tool_input: toHookInput(event.toolName, event.input),
		};

		// 1) The gate. exit 2 = deny; stderr is the reason the model sees and logs.
		const guard = runHook(GUARD, payload, 30_000);
		if (guard.status === 2) {
			const reason = (guard.stderr || "").trim() || "blocked by jobapply guard";
			// BROWSER-001 circuit breaker: block the call AND stop the run at once.
			if (reason.startsWith("BROWSER-001:") && ctx && typeof ctx.abort === "function") {
				ctx.abort();
			}
			return { block: true, reason };
		}
		if (guard.status !== 0) {
			// Guard broke on itself: its documented posture is fail-open for internal
			// errors (accident-guard, not a sandbox). Surface loudly, never block.
			console.error(`[jobapply-guard] guard exited ${guard.status}: ${(guard.stderr || "").trim()}`);
		}
		return; // proceed
	});

	// ---- tool_result: BROWSER-002 click-timeout observer (the ONLY result handler) ----
	// Feeds browser_click results to the same guard brain the Claude PostToolUse hook
	// uses, so the two runners count timeouts in one place (per-round state file next
	// to the browser report). Blocked calls never fire this event (pi skips tool_result
	// for them), so guard denies cannot disturb the counter. Observe-only: no sleep, no
	// returned patch — the model's result is never modified here.
	pi.on("tool_result", async (event) => {
		if (process.env.JOBAPPLY_GUARD !== "1") return; // unarmed: full pass-through
		if (event.toolName !== "mcp__playwright__browser_click") return; // non-click results never count
		const text = (event.content ?? [])
			.map((c) => (c && c.type === "text" && typeof c.text === "string" ? c.text : ""))
			.join("\n");
		runHook(GUARD, {
			hook_event_name: "PostToolUse",
			tool_name: event.toolName,
			tool_input: event.input ?? {},
			tool_response: { content: [{ type: "text", text }] },
		}, 30_000);
		return; // observe only — the verdict lands on the NEXT browser_* tool_call
	});

}
