# Goal — OpenClaw on Defects4J (Java)

**Agent × Benchmark.** OpenClaw (github.com/openclaw/openclaw) on
**Defects4J 1.2/2.0**, denominator **113 bugs**. See the root index at
`/data/wangjian/wj_code/defects4c_dirs/.claude/CLAUDE.md` for the broader map.

**Status (2026-05-29).** New pipeline; no thesis number yet.

**About OpenClaw.** OpenClaw is *not* a program-repair tool — it is a
personal AI assistant for messaging channels (WhatsApp/Telegram/Slack/…).
The only coding hook is `skills/coding-agent/`, which dispatches to
`claude` / `codex` / `opencode` CLIs. None of those natively call DeepSeek,
so the driver here **bypasses openclaw's dispatcher** and calls the model
directly via the OpenAI-compatible API. The openclaw tree remains in this
folder for reference and to support a future dispatcher-based mode.

**Model.** `deepseek-v4-flash` via DeepSeek's OpenAI-compatible endpoint
(`https://api.deepseek.com/v1`). This is a reasoning model: `max_tokens` is
shared between `reasoning_content` and `content`, so the driver uses a
generous 16 384-token budget and falls back to scraping `reasoning_content`
when `content` comes back empty.

**Architecture.** Driver runs natively on the host, asks DeepSeek for N
candidate unified-diff patches per bug, applies each one inside the
**defects4j_docker_web** service container (host port **8091**) with
`git apply`, then drives `defects4j compile / test` through the same
HTTP API. The host-side workspace at
`/data/wangjian/wj_code/defects4c_dirs/agent_apr/repairagent_selfcontainedqwen/repair_agent/auto_gpt_workspace`
is volume-mounted into the container at `/workspace`.

**Metric.** Effective fix rate — raw `trigger_pass=true` plus rows where
`trigger_pass=null` AND `logs/test_before.log` contains `RESULT: PASS`.
Same definition as the SWE-Agent / Agentless pipelines so the resulting
fix rate is directly comparable.

**Files.**
- `deepseek.sh` — exports `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENCLAW_MODEL`.
- `openclaw_repair.py` — single-bug repair loop.
- `run_d4j.py` — batch driver + aggregator.
- `smoke_test.py` — 4-step connectivity check.
- `Makefile` — `smoke / run-single / run-batch / summarize / clean`.
- `bugs_113.txt` — canonical D4J benchmark list (Project:BugId).
- `bugs.txt` — 10-bug smoke subset.

**Run.**
```bash
source deepseek.sh
make smoke BUG=Chart:1               # connectivity check
make run-single BUG=Chart:1          # one bug, 5 samples by default
make run-batch BUGFILE=bugs_113.txt MAX_SAMPLES=10 THREADS=4
make summarize MAX_SAMPLES=10
```

**Output layout.** `d4j_results/<model>_s<MAX_SAMPLES>/per_bug/<Project>_<id>/`
contains `result.json`, the per-sample directories (`sample_0/`,
`sample_1/`, …) with the raw LLM response, the unified diff, and
patch/compile/test logs, plus the assembled repair prompt and a top-level
`logs/checkout.log`, `logs/test_before.log`. The run-level
`d4j_results/<model>_s<MAX_SAMPLES>/result.json` is the aggregated summary
(`effective_pass`, `effective_fix_rate`, per-bug rows).
