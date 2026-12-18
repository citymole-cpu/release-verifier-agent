# Release Verifier Agent

A small AI agent that verifies a DevToolBox release the way I already do it
by hand every 8 hours: read the task-queue result, check the commit on
GitHub, run the build, curl the live pages, and write a verdict — with every
model call, tool call and token counted by
[Sentry Agent Tracing](https://docs.sentry.io/product/explore/ai-monitoring/).

Built for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)
on DEV (Dec 9–27, 2026). DevToolBox is a collection of 354 browser tools at
https://zapbits.xyz/tools/ (as of 2026-12-18). The agent is real: it makes
real LLM calls, real GitHub API calls, runs a real `npm run build`, and hits
the real live site. Nothing is faked — a skipped check is reported as
skipped, never as a pass.

## What it does

Given a task-queue task id (e.g. `148`) or a commit SHA, the agent:

1. **Reads the task result file** from a local queue copy
   (`agents/antigravity/results/<id>-*.md`) and extracts the claimed
   commit SHA, changed files and tool URLs.
2. **Verifies the commit** via the GitHub API (public repo, no token
   needed) and compares the API's changed-file list with the claimed one.
3. **Asks the LLM** to assess the diff and the deployment risk.
4. **Runs `npm run build`** in a local DevToolBox checkout (skipped
   with a clear note if the checkout or `node_modules` is missing).
5. **Curl-verifies the live pages**: homepage, the new tool page and the
   sitemap — and checks the tool URL actually appears in the sitemap.
6. **Asks the LLM** to write the final verdict text, then combines it
   with the deterministic checks into a verdict: `PASS`, `FAIL` or
   `NEEDS HUMAN REVIEW`.
7. **Prints and saves** a verdict JSON (`verdicts/verdict-<task>-<time>.json`).

Verdict JSON files are gitignored: a run records local paths from the
machine that produced it, so they stay local.

## Tracing

One Sentry transaction per run (`agent.run` / `release-verifier`,
`traces_sample_rate=1.0`):

- `gen_ai.chat` spans for the two LLM calls (diff assessment, verdict),
  with model name and prompt/completion/total tokens as span attributes.
  The Sentry OpenAI integration also captures the model calls automatically.
- `tool.github` / `tool.shell` / `tool.http` / `tool.fs` spans for every
  tool call, with status codes, exit codes and elapsed time.
- The verdict JSON records `sentry_trace_id` so a trace can be found in
  the Sentry dashboard.

## Real runs (2026-12-10)

| Task | Tool | Verdict | Tokens | Duration | Trace ID |
|------|------|---------|--------|----------|----------|
| 148 | [CSV to JSON](https://zapbits.xyz/tools/text/csv-to-json) | PASS | 2,771 | 101.3 s | `85ee2e6ef8e5440ebd40ebcbe24811b8` |
| 149 | [HTML to Markdown](https://zapbits.xyz/tools/text/html-to-markdown) | PASS | 2,877 | 92.8 s | `a7c8f35b29a1421893db63869e49d93e` |
| 150 | [Stopwatch](https://zapbits.xyz/tools/misc/stopwatch) | PASS | 2,460 | 86.2 s | `b8e8d06ce4fd49cba553d1ae87868021` |

Each run matched GitHub's changed-file list exactly (9/9 files), passed the
real build, and got HTTP 200 on the homepage, the tool page and the sitemap.
8,108 tokens in total, $0 cost.

## Model

The code default is a free OpenRouter model
(`google/gemma-4-31b-it:free`); the challenge runs above were executed with
`VERIFIER_MODEL=openrouter/free`, so OpenRouter routed each call to whichever
free model was available. Override with the `VERIFIER_MODEL` env var.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # then fill in your own values
```

`.env` needs:

```env
SENTRY_DSN=https://...@o0.ingest.sentry.io/...
OPENROUTER_API_KEY=YOUR_OPENROUTER_KEY
```

- Sentry: free Developer plan at https://sentry.io (no card). Create a
  Python project and copy its DSN.
- OpenRouter: free tier at https://openrouter.ai (no card). Create an API
  key; this agent only calls free models.
- Optional: `DEVQUEUE_RESULTS_DIR` and `DEVTOOLBOX_REPO_DIR` point the agent
  at your own queue copy and DevToolBox checkout. Without a queue copy, use
  the `--sha` mode below.

The real `.env` is gitignored and must never be committed.

## Run

```bash
# verify a commit directly (no queue copy needed)
.venv/bin/python verifier.py --sha 0a7ed3126429fd0cc3f23b1c1076f72e974402da \
    --tool-url https://zapbits.xyz/tools/text/csv-to-json

# verify a queue task (needs DEVQUEUE_RESULTS_DIR)
.venv/bin/python verifier.py --task 148

# dry run: traces still go to Sentry, but LLM calls are stubbed
.venv/bin/python verifier.py --sha 0a7ed3126429fd0cc3f23b1c1076f72e974402da \
    --tool-url https://zapbits.xyz/tools/text/csv-to-json --dry-run
```

Exit code: `0` for `PASS` / `NEEDS HUMAN REVIEW`, `1` for `FAIL`,
`2` for a run error (bad input, missing result file, ...).

## Notes

- The LLM verdict text is advisory. The `verdict` field is computed
  deterministically from the checks: a failed commit check or build is a
  `FAIL`; a file-list mismatch or a skipped build is `NEEDS HUMAN REVIEW`.
- The agent only reads a local queue copy and the public GitHub API. It
  never touches the production server — deploying is a separate step, same
  as in the real workflow.
- Free-tier OpenRouter models are rate-limited; if a call is throttled the
  run fails loudly instead of inventing an assessment.
## Hire me

I build custom web tools, Telegram bots, and Chrome extensions — including the verification and deployment workflow behind [DevToolBox](https://zapbits.xyz/tools/). You can hire me on Fiverr: [fiverr.com/citymole](https://www.fiverr.com/citymole)

- [Fast online tool website or landing page](https://www.fiverr.com/citymole/build-a-fast-online-tool-website-or-landing-page-with-seo-basics)
- [Custom Telegram bot](https://www.fiverr.com/citymole/build-a-custom-telegram-bot-for-your-group-or-business)
- [Chrome extension development](https://www.fiverr.com/citymole/develop-a-chrome-extension-with-popup-content-script-and-options-page)
