"""
openclaw_repair.py — Per-bug APR driver for Defects4J using DeepSeek-v4-flash.

Pipeline:
  1. HTTP checkout of the buggy version via the Defects4J Docker web service.
  2. Pull the failing-test names, the `defects4j info` summary and the list of
     `classes.modified` to identify the small set of suspicious source files.
  3. Read each suspicious file from the HOST workspace mount.
  4. Build a single repair prompt and ask DeepSeek for N candidate unified-diff
     patches.
  5. For each candidate: apply with `patch -p1`, then `defects4j compile`, then
     `defects4j test`. The first candidate whose trigger tests pass *and* whose
     full test suite has zero failures is the plausible patch.
  6. Emit a `result.json` compatible with the effective-fix-rate metric defined
     in `/data/wangjian/wj_code/defects4c_dirs/.claude/CLAUDE.md`:
        - `trigger_pass: true`  ⇒ at least one candidate passed all tests.
        - `trigger_pass: null`  ⇒ no candidate passed; fall back to log scan.

The repair loop does NOT use openclaw's `coding-agent` skill — that skill only
dispatches to claude/codex/opencode CLIs, none of which natively call DeepSeek.
"""

import argparse
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple

import requests

import d4j_client
import fl_loader

logger = logging.getLogger("openclaw_d4j")

PATCH_OPEN = "<PATCH>"
PATCH_CLOSE = "</PATCH>"

DEFAULT_MAX_FILE_BYTES = 60_000  # cap per suspicious file to keep prompt sane
DEFAULT_API_BASE = "https://api.deepseek.com/v1"


# ──────────────────────────────────────────────────────────────────────
#  DeepSeek client (OpenAI-compatible)
# ──────────────────────────────────────────────────────────────────────

def deepseek_chat(messages: list, model: str, *, api_base: str, api_key: str,
                  max_tokens: int = 16384, temperature: float = 0.7,
                  timeout: int = 600, retries: int = 3) -> str:
    """Call DeepSeek's OpenAI-compatible chat endpoint.

    `deepseek-v4-flash` / `deepseek-v4-pro` are reasoning models — the response
    is split into `content` (the final answer) and `reasoning_content` (the
    chain-of-thought). max_tokens is shared between them, so we use a generous
    budget; if the model spends it all on reasoning, we fall back to scraping
    a diff out of reasoning_content as a safety net.
    """
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    last_err = None
    for attempt in range(retries):
        try:
            resp = requests.post(
                f"{api_base}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}",
                         "Content-Type": "application/json"},
                json=payload, timeout=timeout)
            if resp.status_code == 200:
                data = resp.json()
                msg = data["choices"][0]["message"]
                content = msg.get("content") or ""
                if content.strip():
                    return content
                reasoning = msg.get("reasoning_content") or ""
                if reasoning.strip():
                    logger.info("DeepSeek empty content; falling back to reasoning_content (%d chars)",
                                len(reasoning))
                    return reasoning
                last_err = "empty content + empty reasoning_content"
                logger.warning("DeepSeek attempt %d returned no text", attempt + 1)
            else:
                last_err = f"HTTP {resp.status_code}: {resp.text[:300]}"
                logger.warning("DeepSeek attempt %d failed: %s", attempt + 1, last_err)
        except Exception as e:
            last_err = repr(e)
            logger.warning("DeepSeek attempt %d exception: %s", attempt + 1, last_err)
        time.sleep(2 ** attempt)
    raise RuntimeError(f"DeepSeek call failed after {retries} retries: {last_err}")


# ──────────────────────────────────────────────────────────────────────
#  Bug context assembly
# ──────────────────────────────────────────────────────────────────────

def get_modified_sources(project: str, bug_id: int) -> List[str]:
    """Return fully-qualified class names listed by `defects4j info`."""
    info = d4j_client.get_bug_info(project, bug_id)
    parsed = fl_loader.parse_bug_info(info)
    return parsed.get("modified_sources", [])


def get_failing_test_block(project: str, bug_id: int) -> str:
    """Format the failing tests + root-cause messages into prompt-ready text."""
    info = d4j_client.get_bug_info(project, bug_id)
    parsed = fl_loader.parse_bug_info(info)
    tests = parsed.get("root_cause_tests") or []
    if not tests:
        trigger = d4j_client.get_trigger_tests(project, bug_id)
        return "\n".join(f"- {t}" for t in trigger) if trigger else "(no trigger tests reported)"
    lines = []
    for tc in tests:
        lines.append(f"- {tc['test']}")
        if tc.get("message"):
            msg = tc["message"]
            if len(msg) > 800:
                msg = msg[:800] + " …(truncated)"
            lines.append(f"    Error: {msg}")
    return "\n".join(lines)


def read_suspicious_file(project: str, bug_id: int, class_name: str,
                         host_dir: str, max_bytes: int) -> Tuple[Optional[str], Optional[str]]:
    """Resolve a class name to a source path under the HOST checkout and read it.
    Returns (relative_path_inside_project, file_text) or (None, None)."""
    rel = fl_loader.resolve_class_to_file(class_name, host_dir)
    if not rel:
        return None, None
    full = os.path.join(host_dir, rel)
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception as e:
        logger.warning("read failed for %s: %s", full, e)
        return rel, None
    if len(text) > max_bytes:
        text = text[:max_bytes] + f"\n\n// (truncated at {max_bytes} bytes)\n"
    return rel, text


# ──────────────────────────────────────────────────────────────────────
#  Prompt
# ──────────────────────────────────────────────────────────────────────

REPAIR_SYSTEM = (
    "You are an expert Java software engineer fixing a real bug from the "
    "Defects4J benchmark. Produce minimal, surgical edits. Do not reformat "
    "untouched code. Do not modify any test files. Output ONLY a unified diff."
)


def build_repair_prompt(project: str, bug_id: int, failing_tests: str,
                        bug_summary: str, source_blocks: List[Tuple[str, str]]) -> str:
    parts = [
        f"# Defects4J Bug — {project}:{bug_id}",
        "",
        "## Failing tests",
        failing_tests or "(no failing tests reported)",
        "",
    ]
    if bug_summary.strip():
        parts += ["## Bug summary", bug_summary, ""]
    parts.append("## Suspicious source file(s) — the fix is inside one of these")
    for rel, text in source_blocks:
        parts += [f"### `{rel}`", "```java", text or "// (file content unavailable)", "```", ""]

    parts += [
        "## Instructions",
        "Produce exactly ONE candidate fix as a unified diff (git format).",
        "Rules:",
        "  • The diff MUST apply with `patch -p1` from the project root.",
        "  • Modify ONLY files shown above.",
        "  • Use minimal, targeted edits.",
        "  • Do NOT include any prose, explanation, or markdown fences.",
        f"Wrap the diff between {PATCH_OPEN} and {PATCH_CLOSE} markers.",
        "",
        "Example:",
        PATCH_OPEN,
        "--- a/src/Foo.java",
        "+++ b/src/Foo.java",
        "@@ -10,3 +10,3 @@",
        "-    return x;",
        "+    return x == null ? -1 : x;",
        PATCH_CLOSE,
    ]
    return "\n".join(parts)


PATCH_RE = re.compile(r"<PATCH>(.*?)</PATCH>", re.DOTALL)
FENCE_RE = re.compile(r"```(?:diff|patch)?\s*(.*?)```", re.DOTALL)


def extract_diff(text: str) -> Optional[str]:
    m = PATCH_RE.search(text)
    if m:
        return m.group(1).strip()
    # Fallback: bare fenced block or whole response if it looks like a diff.
    m = FENCE_RE.search(text)
    if m and "---" in m.group(1) and "+++" in m.group(1):
        return m.group(1).strip()
    if "--- a/" in text and "+++ b/" in text:
        return text.strip()
    return None


# ──────────────────────────────────────────────────────────────────────
#  Apply + verify a candidate patch
# ──────────────────────────────────────────────────────────────────────

def apply_and_verify(project: str, bug_id: int, diff_text: str, sample_dir: Path) -> dict:
    """Apply a diff, compile, then run trigger and full tests.
    Returns a candidate-result dict; never raises."""
    out = {
        "applied": False,
        "apply_err": "",
        "compile_ok": False,
        "compile_log_path": "",
        "trigger_pass": False,
        "test_pass": False,
        "test_failing_count": -1,
        "test_log_path": "",
    }
    cdir = d4j_client.container_project_dir(project, bug_id)
    sample_dir.mkdir(parents=True, exist_ok=True)

    # Ensure trailing newline (LLMs often omit it, which breaks `patch`/`git apply`).
    if not diff_text.endswith("\n"):
        diff_text = diff_text + "\n"
    patch_path = sample_dir / "candidate.diff"
    patch_path.write_text(diff_text)

    # Upload patch into container then apply with `git apply`. defects4j
    # checkout already initialises a git repo (BUGGY_VERSION at HEAD), so we
    # can use git apply directly and revert with `git checkout -- .`.
    container_patch = f"{cdir}/.openclaw_candidate.diff"
    up = d4j_client.d4j_upload(str(patch_path), container_patch)
    if up.get("error"):
        out["apply_err"] = f"upload: {up['error']}"
        return out
    rc, sout, serr = d4j_client.d4j_shell(
        f"cd {cdir} && "
        f"git apply --whitespace=fix --ignore-whitespace --recount "
        f"  .openclaw_candidate.diff 2>&1; echo __EXIT__$?")
    combined = (sout or "") + (serr or "")
    (sample_dir / "patch_apply.log").write_text(combined)
    if "__EXIT__0" not in combined:
        # Retry with extra leniency: dos2unix the patched files first, then plain
        # `patch -l` (loose context). This handles the LLM-produced LF-only diffs
        # against CRLF source files that some Defects4J versions ship with.
        rc2, sout2, serr2 = d4j_client.d4j_shell(
            f"cd {cdir} && "
            f"grep -E '^\\+\\+\\+ b/' .openclaw_candidate.diff | sed 's|^+++ b/||' "
            f"  | xargs -r -I {{}} sh -c 'test -f \"{{}}\" && dos2unix -q \"{{}}\" 2>/dev/null || true'; "
            f"patch -p1 --no-backup-if-mismatch --ignore-whitespace -l "
            f"  < .openclaw_candidate.diff 2>&1; echo __EXIT__$?")
        combined2 = (sout2 or "") + (serr2 or "")
        (sample_dir / "patch_apply.log").write_text(combined + "\n--- fallback `patch -l` ---\n" + combined2)
        if "__EXIT__0" not in combined2:
            out["apply_err"] = (combined + "\n--- fallback ---\n" + combined2)[-2000:]
            return out
    out["applied"] = True

    try:
        # Compile.
        compile_ok, compile_log = d4j_client.compile_project(project, bug_id)
        (sample_dir / "compile.log").write_text(compile_log)
        out["compile_ok"] = compile_ok
        out["compile_log_path"] = "compile.log"
        if not compile_ok:
            return out

        # Trigger tests first (cheaper).
        trigger = d4j_client.get_trigger_tests(project, bug_id)
        trigger_ok = True
        trigger_log = ""
        for tname in trigger:
            rc, sout, serr = d4j_client.d4j_shell(
                f"cd {cdir} && defects4j test -t {tname}")
            trigger_log += f"\n# defects4j test -t {tname}\n{sout}{serr}\n"
            m = re.search(r"Failing tests:\s*(\d+)", sout or "")
            if not m or int(m.group(1)) != 0:
                trigger_ok = False
                break
        (sample_dir / "trigger_tests.log").write_text(trigger_log or "(no trigger tests)")
        out["trigger_pass"] = trigger_ok
        if not trigger_ok:
            return out

        # Full test suite — only when trigger passed.
        all_ok, test_log, num_fail = d4j_client.run_tests(project, bug_id)
        (sample_dir / "test.log").write_text(test_log)
        out["test_pass"] = all_ok
        out["test_failing_count"] = num_fail
        out["test_log_path"] = "test.log"
    finally:
        # Always revert so the next candidate starts from buggy. We initialised
        # a git repo on first apply, so `git checkout -- .` restores the working
        # tree cleanly (resilient to whitespace fixes etc.).
        d4j_client.d4j_shell(
            f"cd {cdir} && "
            f"(git checkout -q -- . 2>/dev/null || "
            f"  patch -R -p1 < .openclaw_candidate.diff 2>&1 || true)")
    return out


# ──────────────────────────────────────────────────────────────────────
#  Per-bug orchestration
# ──────────────────────────────────────────────────────────────────────

def repair_bug(project: str, bug_id: int, *, model: str, api_base: str, api_key: str,
               max_samples: int, temperature: float, max_file_bytes: int,
               out_dir: Path) -> dict:
    bug_dir = out_dir / "per_bug" / f"{project}_{bug_id}"
    bug_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = bug_dir / "logs"
    logs_dir.mkdir(exist_ok=True)

    result = {
        "project_id": project,
        "bug_id": bug_id,
        "model": model,
        "max_samples": max_samples,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "candidates": [],
        "trigger_pass": None,
        "plausible_sample": None,
        "fix_diff": "",
        "error": "",
    }

    try:
        host_dir = d4j_client.host_project_dir(project, bug_id)
        rc, sout, serr = d4j_client.checkout(project, bug_id)
        (logs_dir / "checkout.log").write_text(f"rc={rc}\n{sout}\n{serr}\n")
        if rc != 0:
            combined = f"{sout}\n{serr}".lower()
            transient = ("connreset" in combined or "connection reset" in combined
                          or "connection aborted" in combined or "connection refused" in combined
                          or "timed out" in combined)
            result["error"] = f"checkout failed rc={rc}"
            if transient:
                # Don't persist result.json — let --resume retry once the service recovers.
                result["error"] += " (transient — not persisted)"
                return result
            (bug_dir / "result.json").write_text(json.dumps(result, indent=2))
            return result

        # ── Verify "buggy" state has failing tests, for the log-fallback metric.
        before_ok, before_log, before_fail = d4j_client.run_tests(project, bug_id)
        before_marker = "RESULT: PASS" if (before_fail == 0) else f"RESULT: FAIL ({before_fail} failing)"
        (logs_dir / "test_before.log").write_text(f"{before_marker}\n\n{before_log}")

        # ── Build prompt.
        modified = get_modified_sources(project, bug_id)
        failing_tests = get_failing_test_block(project, bug_id)
        bug_summary = d4j_client.get_bug_info(project, bug_id)
        source_blocks = []
        for cls in modified[:5]:  # cap to keep prompt size bounded
            rel, text = read_suspicious_file(project, bug_id, cls, host_dir, max_file_bytes)
            if rel:
                source_blocks.append((rel, text))
        if not source_blocks:
            result["error"] = "no suspicious source files could be read"
            (bug_dir / "result.json").write_text(json.dumps(result, indent=2))
            return result
        user_prompt = build_repair_prompt(project, bug_id, failing_tests, bug_summary, source_blocks)
        (bug_dir / "prompt.txt").write_text(user_prompt)

        # ── Sample N candidates.
        for i in range(max_samples):
            sample_dir = bug_dir / f"sample_{i}"
            sample_dir.mkdir(exist_ok=True)
            try:
                response = deepseek_chat(
                    [{"role": "system", "content": REPAIR_SYSTEM},
                     {"role": "user", "content": user_prompt}],
                    model=model, api_base=api_base, api_key=api_key,
                    temperature=temperature)
            except Exception as e:
                cand = {"sample": i, "error": f"LLM call: {e}"}
                result["candidates"].append(cand)
                continue
            (sample_dir / "response.txt").write_text(response)
            diff = extract_diff(response)
            if not diff:
                result["candidates"].append({"sample": i, "error": "no diff extracted"})
                continue
            cand = {"sample": i, **apply_and_verify(project, bug_id, diff, sample_dir)}
            result["candidates"].append(cand)
            if cand.get("trigger_pass") and cand.get("test_pass"):
                result["trigger_pass"] = True
                result["plausible_sample"] = i
                result["fix_diff"] = diff
                break
    except Exception as e:
        result["error"] = f"unhandled: {e!r}"
        logger.exception("repair_bug crashed")

    result["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    (bug_dir / "result.json").write_text(json.dumps(result, indent=2))
    return result


# ──────────────────────────────────────────────────────────────────────
#  CLI
# ──────────────────────────────────────────────────────────────────────

def main(argv=None):
    p = argparse.ArgumentParser(description="openclaw + DeepSeek-v4-flash APR for Defects4J")
    p.add_argument("--bug", required=True, help="Project:BugId, e.g. Chart:1")
    p.add_argument("--d4j-url", default="http://127.0.0.1:8091")
    p.add_argument("--workspace", default=os.environ.get(
        "D4J_LOCAL_WORKSPACE",
        "/data/wj/wj_code/defects4c_dirs/defects4j_docker_web/d4j-workspace"))
    p.add_argument("--output-dir", default="./d4j_results")
    p.add_argument("--model", default=os.environ.get("OPENCLAW_MODEL", "deepseek-v4-flash"))
    p.add_argument("--api-base", default=os.environ.get("OPENAI_BASE_URL", DEFAULT_API_BASE))
    p.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY", ""))
    p.add_argument("--max-samples", type=int, default=5)
    p.add_argument("--temperature", type=float, default=0.7)
    p.add_argument("--max-file-bytes", type=int, default=DEFAULT_MAX_FILE_BYTES)
    p.add_argument("--verbose", action="store_true")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not args.api_key:
        print("ERROR: --api-key (or OPENAI_API_KEY env var) is required", file=sys.stderr)
        return 2
    if ":" not in args.bug:
        print(f"ERROR: --bug must be Project:BugId, got {args.bug!r}", file=sys.stderr)
        return 2
    project, bug_id = args.bug.split(":", 1)
    bug_id = int(bug_id)

    d4j_client.set_url(args.d4j_url)
    d4j_client.set_host_workspace(args.workspace)
    if not d4j_client.health_check():
        print(f"ERROR: D4J docker not reachable at {args.d4j_url}", file=sys.stderr)
        return 2

    out_dir = Path(args.output_dir) / f"{args.model.replace('/', '_')}_s{args.max_samples}"
    out_dir.mkdir(parents=True, exist_ok=True)
    result = repair_bug(project, bug_id,
                        model=args.model, api_base=args.api_base, api_key=args.api_key,
                        max_samples=args.max_samples, temperature=args.temperature,
                        max_file_bytes=args.max_file_bytes, out_dir=out_dir)
    print(json.dumps({k: v for k, v in result.items() if k != "candidates"}, indent=2))
    return 0 if result.get("trigger_pass") else 1


if __name__ == "__main__":
    sys.exit(main())
