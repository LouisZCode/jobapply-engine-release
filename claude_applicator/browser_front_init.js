// BROWSER-002 Proposal-1 (owner pick 2026-12-12, "p1") — the bring-to-front fix from
// TL-016. A `browser_click` times out whenever the page the Playwright MCP server
// drives is HIDDEN: Chrome sends no animation frames to a hidden page, so
// Playwright's "stable" check never passes (typing and evaluate do not need frames —
// that is why TL-015 fell back to page scripts). The server picks
// `context.pages()[0]` as its current tab at attach, and that order is NOT stable —
// a parked tab can be first and hidden. This script runs once per page as it
// attaches (`const { default: func } = require(path); await func({ page })` inside
// @playwright/mcp@0.0.80 — it needs `exports.default`, plain JavaScript) and brings
// THAT first page — the tab the browser_* tools will drive — to Chrome's front, so
// it is visible and clicks work. Measured in TL-016: current tab visible 4/4,
// `browser_click` ok in 0.5 s.
//
// Wired through claude_applicator/.mcp.json:
//   "--init-page", "${JOBAPPLY_INIT_PAGE:-browser_front_init.js}"
// (the same ${VAR:-default} mechanism as the CDP port / output dir). worker_lib.sh
// exports JOBAPPLY_INIT_PAGE (absolute) for both worker branches; the self-test and
// the system check substitute the token through mcp_probe; the pi guard extension
// reads the same env var (rails). browser_selftest.py fails the round when the tab
// the AI would use is still hidden after this script ran.
exports.default = async ({ page }) => {
  if (page === page.context().pages()[0]) await page.bringToFront();
  // ANY-USER-001: this file means "not Prepare". A tab still open from a Prepare run carries
  // that run's Submit block (browser_prepare_init.js) in its document: switch it off.
  for (const frame of page.frames()) {
    frame.evaluate(() => {
      if (!window.__jobapplyPrepare) return;
      window.__jobapplyPrepare = false;
      const note = document.getElementById('jobapply-prepare-note');
      if (note) note.remove();   // "nothing was sent" would be untrue from here on
    }).catch(() => {});
  }
};
