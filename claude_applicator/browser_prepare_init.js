// ANY-USER-001 — the hard Submit block of Prepare mode (owner, 2026-12-22).
//
// In Prepare mode nothing may be sent. Until now only the program text said so: a real
// browser_click carries just a reference ("f7e1432"), so guard_hook.py cannot see WHICH button
// is meant. The page can. worker_lib.sh hands this file to the Playwright MCP server as its
// --init-page whenever the run is not explicitly live (`MODE: live`, or the ONE job the user
// approved with "Submit for me"); a live run gets browser_front_init.js instead.
//
// How: listeners in the capture phase on every page and frame, before the site's own, swallow
// pointer, click, Enter/Space and submit events on a FINAL submit button. Playwright's clicks
// are real input events, so they pass here like a person's. The page then says that nothing was
// sent, and a line goes to <output>/submit_blocked.log.
//
// Fails closed: @playwright/mcp@0.0.80 awaits this per page and turns an error into a failed
// tool call, so a page without the block cannot be driven. It never blocks more than Prepare
// needs: "Easy Apply", "Next", "Review" and "Apply" on a job page stay free.
//
// The block lives in the open document: reloading the page removes it (the note says so), and
// browser_front_init.js switches it off when a later live run attaches to the same tab.
const fs = require('fs');
const path = require('path');

const MARKER = '[jobapply] submit blocked: ';

// Runs INSIDE the page: self-contained, no outside names.
function install(marker) {
  window.__jobapplyPrepare = true;
  if (window.__jobapplyPrepareInstalled) return;
  window.__jobapplyPrepareInstalled = true;

  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const THING = '(application|candidacy|candidature|resume|cv|form|bewerbung|unterlagen|formular|solicitud|candidatura|postulaci[oó]n|formulario|domanda|sollicitatie)';
  const SENDS = [
    /\bsubmit(ting)?\b/,
    new RegExp('\\b(send|finish|complete|finalize|finalise)\\b.*\\b' + THING + '\\b'),
    /^(send|send now|absenden|senden|jetzt (ab)?senden|abschicken|einreichen|enviar|envoyer|soumettre|invia|verzenden|versturen)$/,
    new RegExp('\\b' + THING + '\\b.*(absenden|senden|abschicken|einreichen|übermitteln|abschließen|versturen|verzenden)'),
    new RegExp('\\b(enviar|envoyer|soumettre|invia|inviare|verstuur|verzend)\\b.*\\b' + THING + '\\b'),
  ];
  const NOT_FINAL = /\b(feedback|search|preferences|choices|cookies?|rating|review and submit|review before)\b/;
  // "Apply" opens the form on a job page and sends it on the form itself.
  const APPLY = /^(apply|apply now|apply for this (job|position|role)|jetzt bewerben|bewerben|postular(me)?|postuler|candidarsi|candidati|solliciteer|solliciteren)$/;

  const labels = (el) => [
    el.getAttribute('aria-label'), el.innerText || el.textContent, el.value, el.title,
  ].map(norm).filter(Boolean);
  const isForm = (el) => {
    const form = el.form || el.closest('form');
    return !!form && !!form.querySelector(
      'input[type=file], input[type=email], input[type=tel], textarea, input[autocomplete*=name]');
  };
  const isFinal = (el) => {
    if (el.hasAttribute('data-live-test-easy-apply-submit-button')) return true;
    if (el.closest('[role=search]')) return false;
    // A link to another page sends nothing ("Submit your application" on a careers page).
    if (el.matches('a[href]') && !/^(#|javascript:)/i.test(el.getAttribute('href'))) return false;
    return labels(el).some((t) => t.length < 90 && !NOT_FINAL.test(t)
      && (SENDS.some((re) => re.test(t)) || (APPLY.test(t) && isForm(el))));
  };
  const CONTROL = 'button, input[type=submit], input[type=button], input[type=image], a, [role=button]';
  // A button we do not know that really sends an application form: stop there too, a person
  // looks at it. Only on the submit event itself, so "Yes"/"No" and date buttons stay free.
  const STEP = /\b(next|continue|proceed|save|review|back|previous|cancel|close|upload|attach|parse|autofill|choose|select|add|remove|delete|edit|update|search|filter|sign in|log ?in|verify|start|weiter|fortfahren|zurück|speichern|hinzufügen|hochladen|anmelden|siguiente|continuar|guardar|suivant|continuer|enregistrer|avanti|continua|salva|volgende|doorgaan|opslaan)\b/;
  const isUnknownSend = (el) => isForm(el) && !el.closest('[role=search]')
    && !labels(el).some((t) => STEP.test(t) || NOT_FINAL.test(t));
  const finalControl = (event) => {
    if (event.type === 'submit') {
      const by = event.submitter;
      return by && (isFinal(by) || isUnknownSend(by)) ? by : null;
    }
    for (const node of event.composedPath()) {
      if (node instanceof Element && node.matches(CONTROL)) return isFinal(node) ? node : null;
    }
    return null;
  };

  const say = () => {
    const root = document.body || document.documentElement;
    if (!root || document.getElementById('jobapply-prepare-note')) return;
    const note = document.createElement('div');
    note.id = 'jobapply-prepare-note';
    note.setAttribute('role', 'status');
    note.textContent = 'JobApply is in Prepare mode: nothing was sent. The application is ready. '
      + 'Do not press Submit again. To send it yourself, reload this page first.';
    note.style.cssText = 'position:fixed;left:16px;bottom:16px;z-index:2147483647;max-width:360px;'
      + 'padding:12px 16px;background:#1f2937;color:#fff;font:14px/1.4 sans-serif;border-radius:8px';
    root.appendChild(note);
  };
  const onEvent = (event) => {
    if (window.__jobapplyPrepare === false) return;
    if (event.type.startsWith('key') && event.key !== 'Enter' && event.key !== ' ') return;
    const el = finalControl(event);
    if (!el) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (event.type === 'click' || event.type === 'submit') {
      say();
      console.warn(marker + (labels(el)[0] || 'submit').slice(0, 80));
    }
  };
  for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'touchstart', 'touchend',
    'click', 'keydown', 'keyup', 'submit']) {
    window.addEventListener(type, onEvent, { capture: true, passive: false });
  }
}

// The MCP server gets no JOBAPPLY_* environment for sure; its own --output-dir is on its argv.
function logFile() {
  const i = process.argv.indexOf('--output-dir');
  return i > 0 && process.argv[i + 1] ? path.join(process.argv[i + 1], 'submit_blocked.log') : null;
}

const withTimeout = (promise, ms) => Promise.race([
  promise,
  new Promise((_, reject) => setTimeout(() => reject(new Error('the page did not answer')), ms).unref()),
]);

const prepared = new WeakSet();

exports.default = async ({ page }) => {
  const context = page.context();
  if (page === context.pages()[0]) await page.bringToFront();
  if (!prepared.has(context)) {
    await context.addInitScript(install, MARKER);   // every later page, popup and frame
    prepared.add(context);
  }
  page.on('console', (message) => {
    const text = message.text();
    const file = text.startsWith(MARKER) && logFile();
    if (!file) return;
    try {
      const url = page.url().split(/[?#]/)[0];
      fs.appendFileSync(file, `${new Date().toISOString()} ${text.slice(MARKER.length)} | ${url}\n`);
    } catch (e) { /* the block itself does not depend on the log */ }
  });
  // The documents that are open already. The page itself must take it; an unreachable
  // third-party frame (an ad) must not stop the round.
  await withTimeout(page.mainFrame().evaluate(install, MARKER), 10000);
  await Promise.all(page.frames().filter((f) => f !== page.mainFrame())
    .map((f) => withTimeout(f.evaluate(install, MARKER), 3000).catch(() => {})));
};
exports.install = install;
exports.MARKER = MARKER;
