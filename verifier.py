#!/usr/bin/env python3
"""Release Verifier Agent — verify an Antigravity queue result and decide
whether the DevToolBox change is safe to deploy.

Mirrors the manual 8-hour queue-check flow: read the task result file from
the local dev-queue copy, verify the claimed commit SHA against the GitHub
API, compare the changed-file lists, run the local build, curl-verify the
live pages, and ask an LLM (via OpenRouter, free open-weight model) to
assess the diff and write the final verdict.

Every model call, tool call and token count is traced with Sentry
(traces_sample_rate=1.0). The whole run is one transaction; tool calls are
manual spans; the OpenAI integration captures the model calls.

Secrets (SENTRY_DSN, OPENROUTER_API_KEY) come from a local .env file only
— never committed, never printed. Run with --dry-run to exercise everything
except the LLM calls (they are stubbed and clearly marked) when no API key
is configured.

Usage:
    python verifier.py --task 148 [--dry-run] [--out verdicts/]
    python verifier.py --sha 0a7ed31... [--tool-url https://zapbits.xyz/tools/text/csv-to-json]
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

# ---------------------------------------------------------------- config ---

AGENT_DIR = Path(__file__).resolve().parent
# Prefer ./.env (standalone clone); fall back to ../.env (original layout).
DEFAULT_ENV_FILE = (
    AGENT_DIR / ".env" if (AGENT_DIR / ".env").exists() else AGENT_DIR.parent / ".env"
)

MODEL = os.environ.get(
    "VERIFIER_MODEL", "google/gemma-4-31b-it:free"
)  # free open-weight model on OpenRouter (2026-12-10: $0 prompt/completion)
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

DEVQUEUE_RESULTS = Path(
    os.environ.get(
        "DEVQUEUE_RESULTS_DIR",
        os.path.expanduser("~/workspace/dev-queue/repo/agents/antigravity/results"),
    )
)
DEVTOOLBOX_REPO = Path(
    os.environ.get(
        "DEVTOOLBOX_REPO_DIR", os.path.expanduser("~/workspace/devtoolbox/repo")
    )
)
DEVTOOLBOX_REPO_SLUG = "citymole-cpu/devtoolbox"
SITE_BASE = "https://zapbits.xyz/tools"
HOMEPAGE = f"{SITE_BASE}/"
SITEMAP_URL = f"{SITE_BASE}/sitemap.xml"

GITHUB_API = "https://api.github.com"

# ------------------------------------------------------------- secrets ----


def load_env() -> dict[str, str]:
    """Load the local .env (or $SENTRY_ENV_FILE) into os.environ without ever
    printing values. Returns only whether each key is set."""
    env_file = Path(os.environ.get("SENTRY_ENV_FILE", DEFAULT_ENV_FILE))
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())
    return {
        "SENTRY_DSN": bool(os.environ.get("SENTRY_DSN")),
        "OPENROUTER_API_KEY": bool(os.environ.get("OPENROUTER_API_KEY")),
    }


# -------------------------------------------------------------- sentry ----

sentry_sdk = None  # imported lazily so --help works without deps


def init_sentry() -> bool:
    """Initialise Sentry tracing. Returns True if tracing is active."""
    global sentry_sdk
    try:
        import sentry_sdk as _sdk
        from sentry_sdk.integrations.openai import OpenAIIntegration
    except ImportError as exc:  # pragma: no cover - missing dep
        print(f"[warn] sentry_sdk unavailable ({exc}); running untraced", file=sys.stderr)
        return False
    sentry_sdk = _sdk
    dsn = os.environ.get("SENTRY_DSN")
    if not dsn:
        print("[warn] SENTRY_DSN not set; running untraced", file=sys.stderr)
        return False
    sentry_sdk.init(
        dsn=dsn,
        traces_sample_rate=1.0,
        integrations=[OpenAIIntegration()],
        environment="sentry-challenge",
        release="release-verifier-agent@0.1.0",
        debug=os.environ.get("SENTRY_DEBUG") == "1",
    )
    return True


class _NoopSpan:
    """Stand-in for a Sentry span when tracing is off; swallows calls."""

    trace_id = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def set_attribute(self, *args, **kwargs):
        pass

    def set_data(self, *args, **kwargs):
        pass


def span(op: str, name: str):
    """Start a child span if Sentry is active, else a no-op context.

    sentry-sdk 3.x dropped the ``op=`` kwarg: the operation is now the
    ``sentry.op`` attribute on the span.
    """
    if sentry_sdk is not None:
        return sentry_sdk.start_span(name=name, attributes={"sentry.op": op})
    return _NoopSpan()


# -------------------------------------------------------- result parsing --

SHA_RE = re.compile(r"Commit SHA.*?`([0-9a-f]{40})`", re.S)
TOOL_URL_RE = re.compile(r"https://zapbits\.xyz/tools/[^\s\)\"'<>`]+")


def find_result_file(task_id: str) -> Path:
    matches = sorted(DEVQUEUE_RESULTS.glob(f"{task_id}-*.md"))
    if not matches:
        raise FileNotFoundError(
            f"no result file for task {task_id} in {DEVQUEUE_RESULTS}"
        )
    return matches[0]


def parse_result(path: Path) -> dict:
    """Parse an Antigravity result markdown file. Returns task metadata,
    the claimed commit SHA, the claimed changed files and any tool URLs."""
    text = path.read_text(encoding="utf-8")
    title = ""
    m = re.search(r"^#\s+(.+)$", text, re.M)
    if m:
        title = m.group(1).strip()
    status = ""
    m = re.search(r"\*\*状态\*\*[:：]\s*(\S+)", text)
    if m:
        status = m.group(1).strip()
    sha = ""
    m = SHA_RE.search(text)
    if m:
        sha = m.group(1)
    # Changed files: backticked paths under the "改了哪些文件" section.
    # Keep only file-like paths (with an extension): result files also
    # backtick routes ("/text/csv-to-json") and the repo slug, which are
    # not files.
    files: list[str] = []
    sec = re.search(r"## 改了哪些文件(.*?)(?:\n## |\Z)", text, re.S)
    if sec:
        candidates = sorted(set(re.findall(r"`([^`]+)`", sec.group(1))))
        files = [
            f
            for f in candidates
            if re.match(r"^[\w.\-/]+\.[A-Za-z0-9]{1,10}$", f)
        ]
    urls = sorted(set(TOOL_URL_RE.findall(text)))
    # Summary excerpt: the "做了什么" section, truncated for the LLM.
    summary = ""
    sec = re.search(r"## 做了什么(.*?)(?:\n## |\Z)", text, re.S)
    if sec:
        summary = sec.group(1).strip()[:3000]
    return {
        "task_id": path.name.split("-")[0],
        "title": title,
        "status": status,
        "commit_sha": sha,
        "claimed_files": files,
        "tool_urls": urls,
        "summary": summary,
        "result_file": str(path),
    }


# ------------------------------------------------------------ tool calls --

def verify_commit(sha: str) -> dict:
    """Check the commit exists on GitHub and list its real changed files."""
    with span("tool.github", "github.verify_commit") as s:
        url = f"{GITHUB_API}/repos/{DEVTOOLBOX_REPO_SLUG}/commits/{sha}"
        t0 = time.monotonic()
        try:
            resp = requests.get(
                url,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "release-verifier-agent",
                },
                timeout=20,
            )
        except requests.RequestException as exc:
            return {"ok": False, "error": f"request failed: {exc}"}
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if s is not None:
            s.set_attribute("http.status_code", resp.status_code)
            s.set_attribute("http.url", url)
        if resp.status_code == 404:
            return {"ok": False, "error": "commit not found on GitHub (404)"}
        if resp.status_code != 200:
            return {
                "ok": False,
                "error": f"GitHub API returned {resp.status_code}",
            }
        data = resp.json()
        files = sorted(f["filename"] for f in data.get("files", []))
        commit = data.get("commit", {})
        return {
            "ok": True,
            "sha": data.get("sha", ""),
            "message": (commit.get("message") or "").splitlines()[0][:200],
            "author": (commit.get("author") or {}).get("name", ""),
            "date": (commit.get("author") or {}).get("date", ""),
            "api_files": files,
            "elapsed_ms": elapsed_ms,
        }


def run_build() -> dict:
    """Run `npm run build` in the local devtoolbox checkout. Never fakes a
    result: if the checkout is absent/stale the step is skipped with a note."""
    with span("tool.shell", "shell.npm_build") as s:
        pkg = DEVTOOLBOX_REPO / "package.json"
        if not DEVTOOLBOX_REPO.is_dir() or not pkg.exists():
            return {
                "ok": False,
                "skipped": True,
                "note": f"checkout missing at {DEVTOOLBOX_REPO}; build not attempted",
            }
        if not (DEVTOOLBOX_REPO / "node_modules").is_dir():
            return {
                "ok": False,
                "skipped": True,
                "note": "node_modules missing; run npm install first, build not attempted",
            }
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                ["npm", "run", "build"],
                cwd=DEVTOOLBOX_REPO,
                capture_output=True,
                text=True,
                timeout=600,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "build timed out after 600s"}
        except OSError as exc:
            return {"ok": False, "error": f"could not run npm: {exc}"}
        elapsed_s = round(time.monotonic() - t0, 1)
        tail = (proc.stdout + proc.stderr).strip().splitlines()[-30:]
        if s is not None:
            s.set_attribute("build.exit_code", proc.returncode)
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "elapsed_s": elapsed_s,
            "output_tail": tail,
        }


def http_check(url: str, label: str) -> dict:
    with span("tool.http", f"http.check:{label}") as s:
        t0 = time.monotonic()
        try:
            resp = requests.get(
                url,
                headers={"User-Agent": "release-verifier-agent"},
                timeout=15,
            )
            status = resp.status_code
            body = resp.text
        except requests.RequestException as exc:
            return {"label": label, "url": url, "ok": False, "error": str(exc)}
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if s is not None:
            s.set_attribute("http.status_code", status)
            s.set_attribute("http.url", url)
        return {
            "label": label,
            "url": url,
            "ok": status == 200,
            "status": status,
            "elapsed_ms": elapsed_ms,
            "body": body,
        }


def check_live_pages(tool_urls: list[str]) -> dict:
    """Verify homepage, the new tool page (if any) and the sitemap."""
    results = {}
    results["homepage"] = http_check(HOMEPAGE, "homepage")
    tool_page = next((u for u in tool_urls if u.rstrip("/") != SITE_BASE), None)
    if tool_page:
        results["tool_page"] = http_check(tool_page, "tool_page")
    else:
        results["tool_page"] = {
            "label": "tool_page",
            "ok": False,
            "skipped": True,
            "note": "no tool page URL found in the result file",
        }
    sm = http_check(SITEMAP_URL, "sitemap")
    if sm.get("ok"):
        sm["tool_url_in_sitemap"] = bool(
            tool_page and tool_page in sm.get("body", "")
        )
    sm.pop("body", None)
    results["sitemap"] = sm
    results["homepage"].pop("body", None)
    if "tool_page" in results and "body" in results["tool_page"]:
        results["tool_page"].pop("body")
    return results


# -------------------------------------------------------------- LLM calls --

def llm_client():
    from openai import OpenAI

    return OpenAI(
        base_url=OPENROUTER_BASE_URL,
        api_key=os.environ.get("OPENROUTER_API_KEY", ""),
        default_headers={
            "HTTP-Referer": "https://zapbits.xyz/tools/",
            "X-Title": "release-verifier-agent",
        },
    )


def llm_call(prompt: str, span_name: str, dry_run: bool) -> dict:
    """One chat completion. Returns text + token usage. In dry-run mode the
    call is stubbed and clearly labelled — no fabricated model output."""
    with span("gen_ai.chat", span_name) as s:
        if dry_run or not os.environ.get("OPENROUTER_API_KEY"):
            return {
                "text": "[DRY RUN — LLM call stubbed: no OPENROUTER_API_KEY configured]",
                "model": MODEL,
                "stubbed": True,
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        client = llm_client()
        resp = client.chat.completions.create(
            model=MODEL,
            messages=[
                {
                    "role": "system",
                    "content": "You are a careful release reviewer for a static web-tool "
                    "site. Be concise, concrete and honest about uncertainty.",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_tokens=800,
        )
        usage = resp.usage
        result = {
            "text": (resp.choices[0].message.content or "").strip(),
            "model": resp.model or MODEL,
            "stubbed": False,
            "usage": {
                "prompt_tokens": usage.prompt_tokens if usage else 0,
                "completion_tokens": usage.completion_tokens if usage else 0,
                "total_tokens": usage.total_tokens if usage else 0,
            },
        }
        if s is not None:
            s.set_attribute("gen_ai.model", result["model"])
            s.set_attribute("gen_ai.usage.prompt_tokens", result["usage"]["prompt_tokens"])
            s.set_attribute(
                "gen_ai.usage.completion_tokens", result["usage"]["completion_tokens"]
            )
        return result


def assess_diff(meta: dict, api_files: list[str], dry_run: bool) -> dict:
    prompt = (
        "A contributor submitted this change to the DevToolBox site "
        "(a static collection of browser tools). Assess the risk of "
        "deploying it.\n\n"
        f"Task: {meta.get('title', '')}\n"
        f"Claimed changed files ({len(meta.get('claimed_files', []))}):\n"
        + "\n".join(f"- {f}" for f in meta.get("claimed_files", []))
        + "\n\nFiles GitHub reports for the commit:\n"
        + "\n".join(f"- {f}" for f in api_files)
        + "\n\nWhat the contributor says they did (excerpt):\n"
        + meta.get("summary", "")[:2000]
        + "\n\nReply in 3 short sections: 1) Risk level (Low/Medium/High) "
        "with one reason. 2) Anything that looks off (file list mismatch, "
        "suspicious paths, missing tests). 3) One thing to double-check "
        "before deploying."
    )
    return llm_call(prompt, "llm.assess_diff", dry_run)


def write_verdict_text(checks: dict, dry_run: bool) -> dict:
    prompt = (
        "You are writing the final verdict for a release verification run. "
        "Here are the check results as JSON:\n\n"
        + json.dumps(checks, ensure_ascii=False, indent=2)[:4000]
        + "\n\nWrite 3-5 sentences: what passed, what (if anything) failed "
        "or was skipped, and your recommendation: DEPLOY, HOLD, or NEEDS "
        "HUMAN REVIEW. Be honest — a skipped check is not a pass."
    )
    return llm_call(prompt, "llm.write_verdict", dry_run)


# ------------------------------------------------------------------ main ---

def decide(meta: dict, commit: dict, build: dict, pages: dict) -> str:
    """Deterministic verdict from the checks (the LLM text is advisory)."""
    if not commit.get("ok"):
        return "FAIL"
    if commit.get("api_files") is not None and meta.get("claimed_files"):
        if set(commit["api_files"]) != set(meta["claimed_files"]):
            return "NEEDS HUMAN REVIEW"
    if not build.get("ok"):
        if build.get("skipped"):
            return "NEEDS HUMAN REVIEW"
        return "FAIL"
    for key in ("homepage", "tool_page", "sitemap"):
        if not pages.get(key, {}).get("ok"):
            return "FAIL"
    if pages.get("sitemap", {}).get("tool_url_in_sitemap") is False:
        return "NEEDS HUMAN REVIEW"
    return "PASS"


def run(task_id: str | None, sha: str | None, tool_url: str | None, dry_run: bool, out_dir: Path) -> dict:
    started = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat()
    meta: dict = {"task_id": task_id, "commit_sha": sha or "", "tool_urls": []}
    if task_id:
        with span("tool.fs", "fs.read_result"):
            meta = parse_result(find_result_file(task_id))
        sha = meta["commit_sha"]
    if tool_url:
        meta["tool_urls"] = [tool_url] + meta["tool_urls"]
    if not sha:
        raise ValueError("no commit SHA: pass --task <id> (with a result file) or --sha <sha>")

    commit = verify_commit(sha)
    api_files = commit.get("api_files", []) if commit.get("ok") else []
    assessment = assess_diff(meta, api_files, dry_run)
    build = run_build()
    pages = check_live_pages(meta["tool_urls"])
    checks_summary = {
        "commit_verified": bool(commit.get("ok")),
        "file_lists_match": (
            set(api_files) == set(meta["claimed_files"])
            if commit.get("ok") and meta.get("claimed_files")
            else None
        ),
        "file_diff": (
            {
                "missing_from_claimed": sorted(
                    set(api_files) - set(meta["claimed_files"])
                ),
                "extra_in_claimed": sorted(
                    set(meta["claimed_files"]) - set(api_files)
                ),
            }
            if commit.get("ok") and meta.get("claimed_files")
            else None
        ),
        "build_ok": build.get("ok"),
        "build_skipped": build.get("skipped", False),
        "pages_ok": all(p.get("ok") for p in pages.values()),
    }
    verdict_text = write_verdict_text(
        {"commit": {k: v for k, v in commit.items() if k != "api_files"},
         "build": {k: v for k, v in build.items() if k != "output_tail"},
         "pages": {k: {kk: vv for kk, vv in v.items()} for k, v in pages.items()},
         "checks_summary": checks_summary},
        dry_run,
    )
    verdict = decide(meta, commit, build, pages)
    total_tokens = (
        assessment["usage"]["total_tokens"] + verdict_text["usage"]["total_tokens"]
    )

    trace_id = None
    if sentry_sdk is not None:
        # All nested spans have exited by now, so the current span is the
        # root transaction span for this run.
        current = sentry_sdk.get_current_span()
        trace_id = getattr(current, "trace_id", None)

    result = {
        "agent": "release-verifier-agent",
        "model": MODEL,
        "dry_run": dry_run,
        "llm_stubbed": assessment.get("stubbed", False),
        "started_at_utc": started_at,
        "duration_s": round(time.monotonic() - started, 1),
        "task": meta,
        "commit": commit,
        "assessment": assessment,
        "build": build,
        "pages": pages,
        "checks_summary": checks_summary,
        "verdict": verdict,
        "verdict_text": verdict_text["text"],
        "token_usage_total": total_tokens,
        "sentry_trace_id": trace_id,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out_path = out_dir / f"verdict-{task_id or sha[:7]}-{stamp}.json"
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    result["verdict_file"] = str(out_path)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--task", help="dev-queue task id, e.g. 148")
    ap.add_argument("--sha", help="commit SHA to verify directly")
    ap.add_argument("--tool-url", help="live tool page URL (with --sha)")
    ap.add_argument("--dry-run", action="store_true",
                    help="stub LLM calls (used when no API key is configured)")
    ap.add_argument("--out", default=str(AGENT_DIR / "verdicts"),
                    help="directory for verdict JSON files")
    args = ap.parse_args()
    if not args.task and not args.sha:
        ap.error("pass --task <id> or --sha <sha>")

    flags = load_env()
    tracing = init_sentry()
    dry_run = args.dry_run or not flags["OPENROUTER_API_KEY"]
    if dry_run and not args.dry_run:
        print("[info] OPENROUTER_API_KEY not set — running in dry-run mode "
              "(LLM calls stubbed)", file=sys.stderr)

    with span("agent.run", "release-verifier") as root:
        if root is not None:
            root.set_attribute("task_id", args.task or "")
            root.set_attribute("model", MODEL)
            root.set_attribute("dry_run", dry_run)
        try:
            result = run(args.task, args.sha, args.tool_url, dry_run, Path(args.out))
        except Exception as exc:
            print(f"[error] {exc}", file=sys.stderr)
            if sentry_sdk is not None:
                sentry_sdk.capture_exception(exc)
                sentry_sdk.flush(timeout=10)
            return 2

    if sentry_sdk is not None:
        sentry_sdk.flush(timeout=10)

    print(f"task:        {result['task'].get('title') or result['task'].get('task_id')}")
    print(f"commit:      {result['commit'].get('sha', '')[:12]} "
          f"verified={result['commit'].get('ok')}")
    print(f"build:       ok={result['build'].get('ok')} "
          f"skipped={result['build'].get('skipped', False)}")
    print(f"pages:       " + ", ".join(
        f"{k}={'OK' if v.get('ok') else 'FAIL'}" for k, v in result['pages'].items()))
    print(f"llm:         model={result['model']} stubbed={result['llm_stubbed']} "
          f"tokens={result['token_usage_total']}")
    print(f"verdict:     {result['verdict']}")
    print(f"trace id:    {result['sentry_trace_id']}")
    print(f"verdict file: {result['verdict_file']}")
    print(f"tracing:     {'on' if tracing else 'off (no DSN)'}")
    return 0 if result["verdict"] in ("PASS", "NEEDS HUMAN REVIEW") else 1


if __name__ == "__main__":
    raise SystemExit(main())
