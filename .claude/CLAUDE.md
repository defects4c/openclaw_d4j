# OpenClaw + DeepSeek-v4-flash → Defects4J Pipeline

Self-contained APR pipeline. The driver layer lives at the top of this
folder; the openclaw repo itself (cloned from github.com/openclaw/openclaw
on 2026-05-29) sits alongside it, untouched.

See `goal.md` for the pipeline mission, target metric, and run commands.

## Result (2026-05-31, model=deepseek-v4-flash, max_samples=10)

**Effective fix rate: 68/113 = 60.18%** (`d4j_results/deepseek-v4-flash_s10/result.json`).
- `trigger_pass=true`: 68 (genuine fixes that passed both trigger tests and full suite)
- `trigger_pass=null with candidates`: 45 (all 10 samples tried, none worked; `test_before.log` says `RESULT: FAIL` so no log-fallback rescue)
- `trigger_pass=null with 0 candidates`: 0 (clean — no crash artifacts left in final output)

Positions OpenClaw+DeepSeek between Agentless (46.9%) and SWE-Agent (63.2%); slightly above RepairAgent (57.5%). Not in the thesis table; ad-hoc reproducibility run.

## Key facts

- **Validation backend**: defects4j_docker_web Flask service, host port **8091**
  (the root `.claude/CLAUDE.md` still says 8090 — that's a stale note; the
  current `.env` ships D4J_PORT=8091). Endpoints used: `/health`, `/api/exec`,
  `/api/exec-shell`, `/api/upload`.
- **Workspace mount**:
  host `/data/wj/wj_code/defects4c_dirs/defects4j_docker_web/d4j-workspace`
  → container `/workspace`. **Do NOT trust `defects4j_docker_web/.env`** — it
  says `D4J_LOCAL_WORKSPACE=/data/wangjian/.../auto_gpt_workspace`, but the
  running container was started before that change and is still bound to the
  old `/data/wj/...` path (verified with `docker inspect defects4j1`). Until
  someone bounces the container, the driver must use the live mount path.
- **Model**: `deepseek-v4-flash` (DeepSeek reasoning model). Available models on
  the endpoint are only `deepseek-v4-flash` and `deepseek-v4-pro`; the literal
  string `deepseek-flash` (which the user originally requested) is rejected with
  HTTP 400.
- **Why not use openclaw's coding-agent skill**: it dispatches to claude/codex/
  opencode CLIs, none of which natively talk to DeepSeek's API. Driver calls
  DeepSeek directly via `requests`.

## Reasoning-model quirks

- `max_tokens` is shared between `reasoning_content` and `content`. The driver
  uses 16 384 tokens by default; less than ~8 000 risks the model burning the
  whole budget on reasoning and returning empty `content`.
- The driver falls back to `reasoning_content` if `content` is empty — DeepSeek
  sometimes emits the diff inline in its reasoning trace.

## Patch application

- defects4j `checkout` creates a git repo per project (HEAD = `D4J_<P>_<id>_BUGGY_VERSION`).
  We apply diffs with `git apply --whitespace=fix --ignore-whitespace --recount`,
  and revert with `git checkout -- .`. The Docker webapp blocks history-mutating
  git ops (`git add/commit/push/...`); navigation ops are allowed.
- Fallback path: dos2unix the target files in the diff, then `patch -p1 -l
  --ignore-whitespace`. Useful when LLM emits LF-only diffs against CRLF source
  files.

## Per-bug result schema (compatible with the effective-fix-rate metric)

```json
{
  "project_id": "Chart",
  "bug_id": 1,
  "model": "deepseek-v4-flash",
  "max_samples": 5,
  "trigger_pass": true | false | null,
  "plausible_sample": 2,                 // sample index that produced the fix
  "fix_diff": "<unified diff>",
  "candidates": [
    {"sample": 0, "applied": bool, "compile_ok": bool,
     "trigger_pass": bool, "test_pass": bool, "test_failing_count": int,
     "apply_err": "..."},
    ...
  ],
  "error": "",
  "started_at": "...",
  "finished_at": "..."
}
```

- `trigger_pass: true`  ⇔ at least one candidate compiled, passed trigger
  tests, AND passed the full suite.
- `trigger_pass: null`  ⇔ the bug bailed before any candidate could run
  (e.g. checkout failed, source files unreadable, all LLM calls errored).
  The aggregator then falls back to scanning `logs/test_before.log` for
  `RESULT: PASS` (matches what SWE-Agent / Agentless do).

## Finish-flag checklist

When reporting a fix rate from this pipeline:

1. Confirm `d4j_results/<model>_s<N>/per_bug/<P>_<id>/result.json` exists for
   every bug in `bugs_113.txt`. If a bug is missing, re-run with `--resume`.
2. Aggregate with `make summarize` → reads `effective_fix_rate` from the
   top-level `result.json`.
3. Cross-check against `trigger_pass_true + log_fallback_pass == effective_pass`.
4. If quoting in the thesis, divide by **113** (not 114 — that's Defects4C).

## Status & known limitations

- **Build of the openclaw Node tree is optional** — driver doesn't depend on it.
  If you want `./openclaw.mjs` to launch, run
  `PNPM_STORE_DIR=$HOME/.pnpm-store pnpm install && pnpm build`. (Direct env-var
  override may not propagate; use `pnpm config set store-dir ~/.pnpm-store`.)
- The D4J Docker service is single-threaded Flask; concurrent batch runs from
  multiple folders will queue up. Check `ps aux | grep run_d4j` before launching
  a heavy job, and prefer THREADS≤4 unless you're sure the service is idle.
- DeepSeek-v4-flash is a reasoning model: per-sample latency is 30–60 s plus
  any tool work. Budget ~10 min/bug at N=3 samples, ~30 min/bug at N=10.

## Workspace-collision gotcha (2026-05-30)

The `/data/wj/.../d4j-workspace/` mount is shared with other pipelines
(agentless, repairagent). Old runs leave per-bug checkout dirs like
`collections_7_buggy/` owned by foreign users (e.g. `lyujun:mawei`, 0755).
`d4j_client.checkout()` pre-rm's via `rm -rf` inside the container, but the
container's normal user can't traverse those 0755 subdirs, so the rm silently
fails and `defects4j checkout` then errors with rc=2:

    Directory exists but is not a previously used working directory: /workspace/<name>

Symptom: a batch run prints `[fail] <Bug> in 0s (sample None)` and writes
`result.json` with `error: "checkout failed rc=2"` (or rc=1) and no candidates.

**Recovery**: from the host (as `wangjian`), `shutil.rmtree` each stale dir;
anything that still hits `Permission denied` (foreign-owned read-only files),
clean from inside the container as root:

    docker exec defects4j1 bash -c 'cd /workspace && chmod -R u+w <dir> && rm -rf <dir>'

Then `rm -rf d4j_results/<model>_s<N>/per_bug/<Bug>` so `--resume` retries.

**Crash-artifact cleanup recipe** (for any batch killed mid-run): delete every
`per_bug/<X>/` where `result.json` shows `trigger_pass=null` AND
`len(candidates)==0`. These are stubs written by the runner's bail path; real
"all 10 candidates failed" results have 10 entries in `candidates` and are
worth keeping (the aggregator's log-fallback can still rescue them).
