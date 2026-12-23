#!/usr/bin/env bash
# refresh_program.sh — RENDER-001 Proposal-1 (owner pick "p1", 2026-12-13): every round
# refreshes the user's rendered program when it is older than what it is rendered from.
#
# TL-050 (2026-12-13): template changes never reached existing users' programs — the
# rendered <data>/claude_applicator/CLAUDE.md is rewritten only on a Profile save /
# onboarding, so `luis` ran for days on a program that still had the removed
# evaluate-dispatch click rule. Sourced by run_scheduled.sh and apply_one.sh right BEFORE
# bind_user.sh's missing-check: when the rendered CLAUDE.md is missing, or older than any
# template it is rendered from, or older than the user's profile.yaml, this re-runs
# setup/render_templates.py (which also rewrites user.env and user_mail.json). A failed
# render stops the round — never a worker on a stale or foreign program.
#
# What render_templates.py renders (its TEMPLATE_TARGETS + generated files):
#   claude_applicator/CLAUDE.template.md                  -> claude_applicator/CLAUDE.md
#   claude_applicator/writer/WRITER.template.md           -> claude_applicator/writer/WRITER.md
#   claude_applicator/inbox_reader/MAIL_AGENT.template.md -> claude_applicator/inbox_reader/MAIL_AGENT.md
#   .claude/skills/cv-builder/SKILL.template.md           -> .claude/skills/cv-builder/SKILL.md
#   + user.env and inbox_reader/user_mail.json from profile.yaml
# All outputs are rewritten in ONE render, so the rendered CLAUDE.md's mtime is the
# freshness gate for the whole set. A template file that does not exist is skipped here
# exactly as render_templates.py itself skips it ("MISSING template — skipped").
#
# Python (PyYAML is required to read profile.yaml): prefer <engine repo>/app/.venv/bin/python3
# — app/run_app.sh creates that venv with PyYAML pinned, on this Mac AND on an installed
# engine (~/JobApply/engine, where the tower runs app/run_app.sh on first launch); else
# python3 on PATH (setup.sh's by-hand fallback — system python3 may lack PyYAML, in which
# case the render fails loudly below and the wrapper stops with the plain line).
#
# Legacy single-user layout (JOBAPPLY_DATA unset): NO refresh, quietly. render_templates.py
# would write into the repo itself (its shadow() falls back to REPO_ROOT paths when
# JOBAPPLY_DATA is unset); a run started that way keeps today's behavior byte-for-byte.
#
# Test-only knobs (never on a user machine):
#   JOBAPPLY_RENDER_SCRIPT  — override the render script path (the suite points it at a
#                             fake; the scratch test repo has no setup/ tree).
#   JOBAPPLY_RENDER_DEBUG=1 — print the quiet lines too (up to date / legacy skip).

# Private: the staleness reason for THIS user's rendered program — "" | missing |
# template | profile. $1 = repo root, $2 = data root. Echoed; no other output.
_render_stale_reason() {
  local repo_root="$1" data_root="$2"
  local claude_md="$data_root/claude_applicator/CLAUDE.md"
  if [[ ! -f "$claude_md" ]]; then
    printf 'missing'
    return 0
  fi
  local cm t rel
  cm="$(stat -f %m "$claude_md" 2>/dev/null || echo 0)"
  # render_templates.py's TEMPLATE_TARGETS — the four doc templates. A missing one is
  # skipped by the render script itself, so it cannot make the program stale here either.
  for rel in \
    "claude_applicator/CLAUDE.template.md" \
    "claude_applicator/writer/WRITER.template.md" \
    "claude_applicator/inbox_reader/MAIL_AGENT.template.md" \
    ".claude/skills/cv-builder/SKILL.template.md"; do
    t="$repo_root/$rel"
    if [[ -f "$t" ]] && (( $(stat -f %m "$t" 2>/dev/null || echo 0) > cm )); then
      printf 'template'
      return 0
    fi
  done
  # The user's profile.yaml lives at the flattened data-root spot (MULTI-001 — the same
  # path render_templates.py's DEFAULT_PROFILE and bind_user.sh both use). Missing
  # profile = nothing new to render from; the render would only fail.
  local profile_yaml="$data_root/profile.yaml"
  if [[ -f "$profile_yaml" ]] && (( $(stat -f %m "$profile_yaml" 2>/dev/null || echo 0) > cm )); then
    printf 'profile'
    return 0
  fi
  printf ''
}

# refresh_program — rc 0 = up to date or refreshed (continue the preflight); rc 1 =
# refresh failed (the caller stops: plain line above is already printed, no worker runs).
refresh_program() {
  # Legacy single-user layout: never render into the repo (see header).
  if [[ -z "${JOBAPPLY_DATA:-}" ]]; then
    [[ -n "${JOBAPPLY_RENDER_DEBUG:-}" ]] && \
      echo "[render] debug: JOBAPPLY_DATA unset (legacy single-user layout) — refresh skipped"
    return 0
  fi
  local repo_root
  repo_root="$(cd "$DIR/.." && pwd)"
  local reason
  reason="$(_render_stale_reason "$repo_root" "$DATA_ROOT")"
  if [[ -z "$reason" ]]; then
    [[ -n "${JOBAPPLY_RENDER_DEBUG:-}" ]] && echo "[render] debug: program up to date — no refresh"
    return 0
  fi

  # Interpreter: the app's venv first (PyYAML pinned there), else python3 on PATH. The
  # PATH is widened inside a subshell only — launchd hands this script a minimal PATH
  # and the wrappers add their own dirs later (STEP 0a).
  # Each must really run and have PyYAML: a venv dies when its base Python is removed (Xcode,
  # 2026-12-23), and Homebrew's python3 has no PyYAML while /usr/bin's may.
  local py="$repo_root/app/.venv/bin/python3" try
  if ! "$py" -c "import yaml" >/dev/null 2>&1; then
    py="$( { PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; command -v python3; } 2>/dev/null || true )"
    # Apple's stub opens an install window when the command line tools are missing.
    local apple=""
    xcode-select -p >/dev/null 2>&1 && apple=/usr/bin/python3
    for try in "$py" "$apple"; do
      if [[ -n "$try" ]] && "$try" -c "import yaml" >/dev/null 2>&1; then py="$try"; break; fi
    done
    if [[ -z "$py" ]]; then
      echo "[render] FAILED: Your saved program could not be refreshed — open Profile and press Save, then try again."
      echo "[render] reason: no interpreter found (no app/.venv/bin/python3, no python3 on PATH)"
      return 1
    fi
  fi

  local render_script="${JOBAPPLY_RENDER_SCRIPT:-$repo_root/setup/render_templates.py}"
  local err_file
  err_file="$(mktemp 2>/dev/null)" || err_file="${TMPDIR:-/tmp}/jobapply_render_err.$$"
  local rc=0
  JOBAPPLY_DATA="$DATA_ROOT" "$py" "$render_script" >/dev/null 2>"$err_file" || rc=$?

  # Post-check: rc 0 is not enough — the rendered CLAUDE.md must actually exist and no
  # longer be stale (a script that "succeeds" without writing is still a broken refresh).
  local still=""
  if (( rc == 0 )); then
    still="$(_render_stale_reason "$repo_root" "$DATA_ROOT")"
    [[ -n "$still" ]] && still="the rendered program is still $still after the render"
  else
    still="render_templates.py exited rc=$rc"
  fi
  if [[ -n "$still" ]]; then
    echo "[render] FAILED: Your saved program could not be refreshed — open Profile and press Save, then try again."
    echo "[render] reason: $still (interpreter: $py)"
    # Key-scrubbed, capped render stderr — this log is shared, it must never carry a key.
    # Case-proof word match (BSD sed has no I flag), then a sk- prefix and any long
    # token-shaped run; each line capped at 200 chars, at most 15 lines.
    if [[ -s "$err_file" ]]; then
      echo "[render] render stderr (scrubbed, first 15 lines):"
      sed -E \
        -e 's/([Kk][Ee][Yy]|[Tt][Oo][Kk][Ee][Nn]|[Ss][Ee][Cc][Rr][Ee][Tt]|[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd]|[Cc][Rr][Ee][Dd][Ee][Nn][Tt][Ii][Aa][Ll]|[Aa][Uu][Tt][Hh][Oo][Rr][Ii][Zz][Aa][Tt][Ii][Oo][Nn]|[Bb][Ee][Aa][Rr][Ee][Rr])[A-Za-z0-9_.-]*[:=][[:space:]]*[^[:space:]]+/\1=<redacted>/g' \
        -e 's/[Ss][Kk]-[A-Za-z0-9_-]{8,}/<redacted-key>/g' \
        -e 's/[A-Za-z0-9_-]{40,}/<redacted-long-token>/g' \
        "$err_file" | cut -c1-200 | head -15 | sed 's/^/  > /'
    fi
    rm -f "$err_file"
    return 1
  fi
  rm -f "$err_file"
  # The task's exact log lines: (template newer) / (profile newer) / (missing).
  [[ "$reason" == "missing" ]] && label="missing" || label="$reason newer"
  echo "[render] refreshed the program ($label)"
  return 0
}
