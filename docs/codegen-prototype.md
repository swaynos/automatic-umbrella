# Playwright Codegen prototype status

**Status:** Experimental parser/session adapter only. The Stage 1 integration
gate has **not** passed. Keep the Selenium/Chrome DevTools recorder as the
baseline.

## Implemented

- Uses the public `playwright codegen` CLI with its documented `--output`,
  `--target`, `--channel`, and `--user-data-dir` options.
- Uses the Python async output and parses it with Python's AST. It never
  executes generated Python.
- Keeps the raw generated source in a temporary file under the private local
  state directory. The file is created owner-only and removed after parsing.
- Omits values passed to `fill`, `select_option`, assertions, and unsafe keys.
  It retains only a conservative subset of semantic locators and structural
  CSS. It records a capture gap when an action or locator form is unsupported
  or privacy-redacted.
- Writes only `manifest.json`, `flow.json`, and `summary.md`. Output directories
  are mode `0700`; output files are mode `0600`. The Codegen profile is separate
  from the Selenium profile and is not seeded with Selenium cookies.
- Requires the initial URL's origin to exactly match at least one
  `--allow-origin` argument and be a loopback origin.

`status: captured` means that Codegen exited normally and the supported,
sanitized action/locator subset passed local validation. It does **not** mean
that page outcomes were observed or that the user's task succeeded.

## Stage 1 capability check

| Capability | Result |
| --- | --- |
| Installed Playwright CLI | Pass: version `1.63.0` is available in the managed browser package. |
| Public Codegen entry point | Pass: `playwright codegen --help` exposes `--output`, Python targets, `--channel`, and `--user-data-dir`. |
| Automated tests | Pass: all 73 tests pass, including 14 new Codegen parser/session/validator tests. |
| Lint and CLI help | Pass: Python error/import lint scores 10.00/10; `record_flow.py --help` exposes the opt-in commands. |
| Real Codegen browser capture on the fixture | Not verified. The browser tools could not operate the Codegen Inspector window. |
| Same context as the managed browser | Not supported by the exposed browser tools; the prototype launches its own Chrome/Codegen context. |
| Action timestamps and observed outcomes | Not provided by Codegen output; explicitly marked unavailable in each step. |
| Pause state shared with microphone capture | Not implemented or verified. |
| Popup/frame runtime attribution | Parser preserves generated page names and frame locator syntax, but no live validation was performed. |
| Authentication reuse/conversion | Not verified. No Selenium cookies are imported. |

These results do not satisfy the plan's full integration gate. This prototype
must not replace the existing recorder.

## Blind local-fixture recall check

The fixture was a disposable local page only. One agent operated it through the
managed browser tools without inspecting a saved capture. A second agent
received the visible action/outcome transcript, but not the task prompt, and
reconstructed the flow.

The reviewer scored the simulation **8/10**:

- **Ordered actions: 2/3.** The main sequence was recalled. Earlier arrow-key
  events had no supported target or exact placement.
- **Targets: 2/2.** Visible control names were recovered, but literal selectors
  and element attributes were not available.
- **Page/frame context: 1/2.** The initial fixture page was known; later
  per-action route and frame details were not.
- **Observed outcomes: 3/3.** The reviewer distinguished the confirmed final
  status from the unconfirmed checkbox and saved-note state.

The result is useful evidence for the recall rubric, **not** an actual Codegen
capture test. More complete recall needs timestamped target attributes,
before/after checkbox state, and URL/frame context. The note and notification
outcomes also need independent fixture evidence.

## Installed Playwright CLI recorder probe

A separate probe used the installed Playwright CLI's `recording-start` and
`recording-stop` commands in a named session. This is distinct from the
`playwright codegen --output` adapter above.

- A one-click probe confirmed that a CLI-issued click appears in recorder output
  as a generated semantic locator.
- In a fresh two-agent fixture run, the recorder captured five ordered actions:
  opening the request, selecting a status, checking a checkbox, filling a note,
  and saving. The selection and typed value were replaced before recall.
- A post-save snapshot showed the request status as Done, an “Update saved”
  message, and the dialog closed.
- A fresh blind reviewer scored the sanitized actions plus that snapshot **8/10**:
  ordered actions 3/3, targets 2/2, page/frame context 1/2, and outcomes 2/3.
- The reviewer correctly left note persistence and notification delivery
  unverified. The recorder code alone did not contain action outcomes; the
  separate snapshot supplied only the final visible state.

This demonstrates that the installed CLI recorder captures CLI-issued actions;
it does not establish capture of physical human input. The recorder-stop output
also contains entered values before sanitization. Temporary CLI snapshots and
logs were removed after the test. This probe does not pass the standalone
Codegen adapter's integration gate or establish timing, pause/resume, popup, or
frame behavior.

## Limits and safe use

- Codegen can hold typed values in its generated source while the session is
  open. The adapter removes the raw source after parsing, but this is not a
  zero-memory capture mechanism. Do not enter secrets or private information.
- `--allow-origin` checks only the initial URL and only accepts loopback
  origins. It is not a network or navigation sandbox. Use only the disposable
  local fixture during evaluation.
- The prototype does not capture screenshots, DOM snapshots, microphone audio,
  narration, pause intervals, or action success.
- The Codegen profile is private local state, but it can retain browser state
  between runs. It is separate from and does not convert the existing EA login.
- Unsupported syntax and privacy-redacted locator values produce partial output
  and make the command fail validation rather than silently claiming complete
  coverage.

The blind browser-tool simulation and parser unit tests must not be reported as
proof of physical Codegen action capture. Revisit the gate only after a person
can operate the actual Codegen window on the local fixture and verify its
sanitized export end to end.
