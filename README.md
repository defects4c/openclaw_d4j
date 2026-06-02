# openclaw_d4j

OpenClaw + DeepSeek-v4-flash → Defects4J automated program repair pipeline.

**Result: 68 / 113 bugs fixed (60.18% effective fix rate)** — `max_samples=10`, `threads=2`, `temperature=0.7`.

For context, on the same 113-bug Defects4J set:

| Agent                                | Model                  | Fix rate    | Source                              |
|--------------------------------------|------------------------|-------------|-------------------------------------|
| SWE-Agent (c80)                      | Qwen2.5-Coder          | 63.2%       | thesis baseline                     |
| **OpenClaw + DeepSeek-v4-flash (s10)** | deepseek-v4-flash      | **60.18%**  | **this repo**                       |
| RepairAgent (c40)                    | Qwen2.5-Coder          | 57.5%       | thesis baseline                     |
| Agentless (s250)                     | Qwen2.5-Coder          | 46.9%       | thesis baseline                     |
| ReAct                                | —                      | 41.6%       | thesis baseline                     |

## What this is (and isn't)

[OpenClaw](https://github.com/openclaw/openclaw) is a personal AI assistant for messaging channels — *not* a program-repair tool. Its only coding hook is `skills/coding-agent/`, which dispatches to the `claude` / `codex` / `opencode` CLIs. None of those natively call DeepSeek, so the driver here **bypasses OpenClaw's dispatcher** and calls the model directly via the OpenAI-compatible API. The OpenClaw tree is intentionally not vendored into this repo — clone it yourself if you want the dispatcher path.

## How it works

For each Defects4J bug:

1. **Checkout** the buggy revision into a Docker container via the [`defects4j_docker_web`](https://github.com/defects4c/defects4j_docker_web) Flask service.
2. **Read** the modified source files + failing-test names; assemble a single-shot repair prompt.
3. **Sample** `N` candidate unified-diff patches from DeepSeek (default `N=10`).
4. **Apply** each candidate with `git apply --whitespace=fix --ignore-whitespace --recount` (falls back to `patch -p1` after `dos2unix` if `git apply` rejects).
5. **Validate** with `defects4j compile` → trigger tests → full test suite. The first candidate that passes everything wins.

The aggregator uses the *effective fix rate* metric: `trigger_pass=true` rows, plus rows where `trigger_pass=null` AND `logs/test_before.log` contains `RESULT: PASS`. Same definition as the SWE-Agent / Agentless reference pipelines, so the number is directly comparable.

## Requirements

- Python 3.9+ with `requests`.
- A running [`defects4j_docker_web`](https://github.com/defects4c/defects4j_docker_web) instance (default: `http://127.0.0.1:8091`) with the host workspace volume-mounted at `/workspace`.
- A DeepSeek API key (https://platform.deepseek.com).
- Available models on the endpoint: `deepseek-v4-flash`, `deepseek-v4-pro`. The literal string `deepseek-flash` is rejected.

## Quickstart

```bash
git clone https://github.com/defects4c/openclaw_d4j.git
cd openclaw_d4j

# 1. Set up your API key
cp deepseek.sh.example deepseek.sh
$EDITOR deepseek.sh             # paste your sk-... key
source ./deepseek.sh

# 2. Sanity-check D4J + DeepSeek connectivity
make smoke BUG=Chart:1

# 3. Reproduce the 60.18% headline number
make run-batch BUGFILE=bugs_113.txt MAX_SAMPLES=10 THREADS=2

# 4. Re-aggregate at any time (safe to interrupt run-batch and resume)
make summarize MAX_SAMPLES=10
```

`run-batch` supports `--resume`: kill it at any time, fix the issue, run again — completed bugs are skipped. Bugs whose `result.json` was never written (or written with `trigger_pass=null` AND 0 candidates) are retried.

## Configuration

Override any variable on the make command line:

| Variable      | Default                    | Meaning                                         |
|---------------|----------------------------|-------------------------------------------------|
| `D4J_URL`     | `http://127.0.0.1:8091`    | defects4j_docker_web Flask endpoint             |
| `WORKSPACE`   | host path of `/workspace`  | mount point for per-bug checkouts               |
| `MODEL`       | `deepseek-v4-flash`        | OpenAI-compatible model id                      |
| `MAX_SAMPLES` | `5`                        | candidate patches per bug                       |
| `TEMPERATURE` | `0.7`                      | sampling temperature                            |
| `THREADS`     | `4`                        | parallel bug workers (Flask is single-threaded; keep ≤4) |
| `BUGFILE`     | `bugs_113.txt`             | one `Project:BugId` per line                    |
| `OUTPUT_DIR`  | `./d4j_results`            | top-level results directory                     |

## Output layout

```
d4j_results/<model>_s<MAX_SAMPLES>/
├── result.json            # aggregated summary (effective_pass, fix_rate, per-bug rows)
└── per_bug/<Project>_<id>/
    ├── result.json        # this bug's terminal state
    ├── prompt.txt         # exact prompt sent to the model
    ├── logs/
    │   ├── checkout.log
    │   └── test_before.log
    └── sample_0/ sample_1/ ...
        ├── response.txt       # raw LLM response
        ├── patch.diff         # extracted unified diff
        ├── patch_apply.log
        ├── compile.log
        ├── trigger_tests.log
        └── test.log
```

Per-bug `result.json` schema:

```json
{
  "project_id": "Chart",
  "bug_id": 1,
  "model": "deepseek-v4-flash",
  "max_samples": 10,
  "trigger_pass": true,
  "plausible_sample": 2,
  "fix_diff": "<unified diff that fixed the bug>",
  "candidates": [
    {"sample": 0, "applied": true, "compile_ok": true,
     "trigger_pass": false, "test_pass": false, "test_failing_count": 3,
     "apply_err": ""},
    "..."
  ],
  "started_at": "2026-05-30T01:25:24Z",
  "finished_at": "2026-05-30T01:35:18Z",
  "error": ""
}
```

## Known limitations / gotchas

- **`defects4j_docker_web` Flask is single-threaded** — concurrent batch runs from other pipelines on the same host will queue up. Check `ps aux | grep run_d4j` before launching a heavy job.
- **DeepSeek-v4-flash is a reasoning model.** `max_tokens` (default 16,384) is shared between `reasoning_content` and `content`; budgets below ~8k risk empty replies. The driver scrapes `reasoning_content` as a fallback.
- **Workspace collisions.** Old per-bug checkouts left by other pipelines (or earlier runs) can be owned by foreign users and block `defects4j checkout`. The driver pre-`rm`s from the container, but if the rm silently fails the bug logs `checkout failed rc=2`. Recovery: `docker exec <container> bash -c 'chmod -R u+w /workspace/<dir>; rm -rf /workspace/<dir>'`, then `rm -rf d4j_results/.../per_bug/<Bug>` and re-run with `--resume`.
- **Container restarts.** `d4j_client.py` retries `ConnectionResetError` 5× with exponential backoff (4 → 6 → 9 → 13.5 → 20 s) so a single Flask wobble doesn't burn an in-flight bug. Transient checkout failures aren't persisted to `result.json` so `--resume` retries them.
- **Per-sample latency** with DeepSeek-v4-flash is 30–60 s. Budget ~30 min/bug at `MAX_SAMPLES=10`. The full 113-bug run takes ~6–8 h at `THREADS=2`.

## License

MIT — see `LICENSE`.
