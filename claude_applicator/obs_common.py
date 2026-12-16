"""Shared parsing for worker traces — both dialects (STREAM-001).

Two trace dialects land in output/agent_*.ndjson, one JSON event per line:
  - claude: Claude Code `--output-format stream-json --verbose` (type assistant/user/
    result/system).
  - pi: pi `--mode json` (type session/message_end/tool_execution_*/agent_end/...;
    docs: pi-coding-agent docs/json.md). Token-level `message_update` deltas and the
    `message_start`/`turn_*`/`agent_end` replays are ignored: `message_end` is the
    authoritative message, `tool_execution_*` the tool lifecycle.

Used by format_trace.py (flat readable log), dashboard.py (rich TUI), live_feed.py
(the live feed) and trace_result.py (the wrappers' summary + cost read).
items_from_event() turns one event into zero or more (channel, text) tuples;
trace_result() reads a whole trace once and returns its final summary and cost.
Standard library only (the wrappers call it with the system python3, 3.9+).
"""
import json

GLYPH = {
    "llm": "\U0001F4AD",    # thought balloon
    "think": "\U0001F9E0",  # brain
    "tool": "\U0001F6E0",   # hammer+wrench
    "toolok": "↳",     # down-right arrow
    "toolerr": "✗",    # ballot x
    "meta": "·",       # middle dot
    "done": "✅",       # check mark button
}
LLM_CHANNELS = {"llm", "think"}
ACTION_CHANNELS = {"tool", "toolok", "toolerr", "meta", "done"}


def loads(line):
    line = line.strip()
    if not line:
        return None
    try:
        return json.loads(line)
    except Exception:
        return None


def _short(s, n=90):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _tool_name(name):
    # MCP tools arrive namespaced: mcp__<server>__<tool>
    if isinstance(name, str) and name.startswith("mcp__"):
        return name.split("__", 2)[-1]
    return name or "tool"


def _tool_detail(name, inp):
    inp = inp if isinstance(inp, dict) else {}
    n = _tool_name(name).lower()

    def first(*keys):
        for k in keys:
            v = inp.get(k)
            if v:
                return v
        return None

    if "navigate" in n:
        d = first("url")
    elif n.endswith("click"):
        d = first("element", "ref", "selector")
    elif "type" in n:
        d = first("text", "element")
    elif "fill" in n:
        d = "form" if inp.get("fields") else first("text", "element")
    elif "select" in n:
        d = first("element", "values")
    elif "press" in n:
        d = first("key")
    elif "screenshot" in n:
        d = first("filename") or "screenshot"
    elif "snapshot" in n:
        d = "page snapshot"
    elif "wait" in n:
        d = first("text", "time")
    elif "query" in n:
        d = first("query")
    elif n == "bash":
        d = first("command")
    elif n in ("read", "write", "edit"):
        d = first("file_path")
    else:
        d = json.dumps(inp)[:80] if inp else None
    return d


def _text_of(content):
    """Plain text of a pi/claude content field (a string or a list of blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            (b.get("text") or "") for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _pi_items(o):
    """(channel, text) tuples for one pi `--mode json` event."""
    t = o.get("type")
    if t == "session":
        yield ("meta", "session init (pi)")
    elif t == "message_end":
        m = o.get("message") or {}
        if m.get("role") != "assistant":
            return  # system/user replays; tool results come via tool_execution_end
        for c in m.get("content") or []:
            if not isinstance(c, dict):
                continue
            ct = c.get("type")
            if ct == "text":
                tx = (c.get("text") or "").strip()
                if tx:
                    yield ("llm", tx)
            elif ct == "thinking":
                tx = (c.get("thinking") or "").strip()
                if tx:
                    yield ("think", tx)
        if m.get("stopReason") in ("error", "aborted"):
            yield ("toolerr", "model call {}: {}".format(
                m.get("stopReason"), _short(m.get("errorMessage") or "no message", 160)))
    elif t == "tool_execution_start":
        name = _tool_name(o.get("toolName"))
        detail = _tool_detail(o.get("toolName"), o.get("args"))
        yield ("tool", f"{name} · {_short(detail)}" if detail else name)
    elif t == "tool_execution_end":
        res = o.get("result") or {}
        body = _text_of(res.get("content")) if isinstance(res, dict) else str(res)
        yield ("toolerr" if o.get("isError") else "toolok", _short(body, 80))
    elif t == "auto_retry_start":
        yield ("meta", "retry {}/{}: {}".format(
            o.get("attempt"), o.get("maxAttempts"), _short(o.get("errorMessage") or "", 120)))
    elif t == "compaction_start":
        yield ("meta", "context compaction ({})".format(o.get("reason")))
    elif t == "agent_settled":
        yield ("done", "aborted" if o.get("aborted") else "complete")


def items_from_event(o):
    """Yield (channel, text) tuples from one decoded trace event (claude or pi)."""
    if not isinstance(o, dict):
        return
    t = o.get("type")
    if t in _PI_TYPES:
        yield from _pi_items(o)
        return
    if t == "assistant":
        for c in o.get("message", {}).get("content", []) or []:
            ct = c.get("type")
            if ct == "text":
                tx = (c.get("text") or "").strip()
                if tx:
                    yield ("llm", tx)
            elif ct == "thinking":
                tx = (c.get("thinking") or "").strip()
                if tx:
                    yield ("think", tx)
            elif ct == "tool_use":
                name = _tool_name(c.get("name"))
                detail = _tool_detail(c.get("name"), c.get("input"))
                yield ("tool", f"{name} · {_short(detail)}" if detail else name)
    elif t == "user":
        content = o.get("message", {}).get("content", [])
        if isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and c.get("type") == "tool_result":
                    body = c.get("content")
                    if isinstance(body, list):
                        body = " ".join(
                            b.get("text", "") for b in body if isinstance(b, dict)
                        )
                    ch = "toolerr" if c.get("is_error") else "toolok"
                    yield (ch, _short(body, 80))
    elif t == "result":
        turns = o.get("num_turns")
        cost = o.get("total_cost_usd")
        extra = []
        if turns is not None:
            extra.append(f"{turns} turns")
        if cost is not None:
            try:
                extra.append(f"${float(cost):.4f}")
            except Exception:
                pass
        sub = o.get("subtype")
        head = "complete" if sub in (None, "success") else f"ended ({sub})"
        yield ("done", head + (f" — {', '.join(extra)}" if extra else ""))
        res = o.get("result")
        if res:
            yield ("done", _short(res, 200))
    elif t == "system" and o.get("subtype") == "init":
        model = o.get("model")
        mcp = o.get("mcp_servers")
        if isinstance(mcp, list):
            mcp = len(mcp)
        yield ("meta", f"session init · model={model} · mcp={mcp}")


# pi `--mode json` event types (docs/json.md). Claude's types (assistant, user, result,
# system) never collide with these.
_PI_TYPES = {
    "session", "agent_start", "agent_end", "agent_settled", "turn_start", "turn_end",
    "message_start", "message_update", "message_end",
    "tool_execution_start", "tool_execution_update", "tool_execution_end",
    "queue_update", "entry_appended", "session_info_changed", "thinking_level_changed",
    "compaction_start", "compaction_end", "auto_retry_start", "auto_retry_end",
}


def trace_result(path):
    """Read one worker trace front to back. Returns
    {dialect: claude|pi|text|empty, summary: str or None, cost_usd: float or None}.
    claude: the LAST `result` event's `result` and `total_cost_usd`.
    pi: the LAST assistant `message_end` text; cost = the sum of every assistant
        message's `usage.cost.total` (pi reports cost per model call).
    text: no JSON event at all (an old pi print-mode trace) — the raw text is the summary.
    Never raises on a bad line or a missing file."""
    out = {"dialect": "empty", "summary": None, "cost_usd": None}
    raw = []
    pi_cost, pi_seen = 0.0, False
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return out
    with fh:
        for line in fh:
            o = loads(line)
            if not isinstance(o, dict):
                if line.strip():
                    raw.append(line)
                continue
            t = o.get("type")
            if t == "result":
                out["dialect"] = "claude"
                res = o.get("result")
                out["summary"] = res if isinstance(res, str) else out["summary"]
                cost = o.get("total_cost_usd")
                if isinstance(cost, (int, float)):
                    out["cost_usd"] = float(cost)
            elif t in _PI_TYPES:
                if out["dialect"] != "claude":
                    out["dialect"] = "pi"
                if t == "message_end":
                    m = o.get("message") or {}
                    if m.get("role") == "assistant":
                        pi_seen = True
                        cost = ((m.get("usage") or {}).get("cost") or {}).get("total")
                        if isinstance(cost, (int, float)):
                            pi_cost += float(cost)
                        tx = _text_of(m.get("content")).strip()
                        if tx:
                            out["summary"] = tx
            elif out["dialect"] == "empty":
                out["dialect"] = "claude"  # system/assistant/user before any result
    if out["dialect"] == "pi" and pi_seen:
        out["cost_usd"] = round(pi_cost, 6)
    if out["dialect"] == "empty" and raw:
        out["dialect"] = "text"
        out["summary"] = "".join(raw).strip() or None
    return out
