"""
run_d4j.py — Batch driver: run openclaw_repair on every bug in a bugs.txt list.

Reads `Project:BugId` lines (blank/`#` lines are ignored), runs the per-bug
repair in a thread pool, then aggregates a top-level result.json next to the
`per_bug/` directory using the effective fix-rate metric:

    effective = #{trigger_pass == true} + #{trigger_pass == null AND
                                            logs/test_before.log contains 'RESULT: PASS'}

(The log-fallback half handles bugs where the docker side already reports the
buggy snapshot as passing — same convention as the SWE-Agent / Agentless pipes.)
"""

import argparse
import concurrent.futures as cf
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import List, Tuple

import d4j_client
import openclaw_repair

logger = logging.getLogger("openclaw_d4j_batch")


def read_bug_list(path: str) -> List[Tuple[str, int]]:
    bugs: List[Tuple[str, int]] = []
    with open(path) as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if ":" not in line:
                logger.warning("skipping malformed bug line: %r", line)
                continue
            proj, bid = line.split(":", 1)
            try:
                bugs.append((proj.strip(), int(bid.strip())))
            except ValueError:
                logger.warning("skipping malformed bug id: %r", line)
    return bugs


def aggregate(out_dir: Path) -> dict:
    per_bug = out_dir / "per_bug"
    rows = []
    pass_true = 0
    pass_log_fallback = 0
    total = 0
    if per_bug.exists():
        for bug_dir in sorted(per_bug.iterdir()):
            rj = bug_dir / "result.json"
            if not rj.exists():
                continue
            total += 1
            try:
                data = json.loads(rj.read_text())
            except Exception as e:
                logger.warning("could not parse %s: %s", rj, e)
                continue
            tp = data.get("trigger_pass")
            log_pass = False
            tbl = bug_dir / "logs" / "test_before.log"
            if tbl.exists():
                log_pass = "RESULT: PASS" in tbl.read_text(errors="replace")
            if tp is True:
                pass_true += 1
            elif tp is None and log_pass:
                pass_log_fallback += 1
            rows.append({
                "bug": bug_dir.name,
                "trigger_pass": tp,
                "log_fallback_pass": log_pass,
                "plausible_sample": data.get("plausible_sample"),
                "candidates_run": len(data.get("candidates", [])),
                "error": data.get("error", ""),
            })
    effective = pass_true + pass_log_fallback
    fix_rate = (effective / total) if total else 0.0
    return {
        "total": total,
        "trigger_pass_true": pass_true,
        "log_fallback_pass": pass_log_fallback,
        "effective_pass": effective,
        "effective_fix_rate": fix_rate,
        "rows": rows,
    }


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--bug-list", required=True)
    p.add_argument("--d4j-url", default="http://127.0.0.1:8091")
    p.add_argument("--workspace", default=os.environ.get(
        "D4J_LOCAL_WORKSPACE",
        "/data/wj/wj_code/defects4c_dirs/defects4j_docker_web/d4j-workspace"))
    p.add_argument("--output-dir", default="./d4j_results")
    p.add_argument("--run-name", default="", help="override output sub-folder name")
    p.add_argument("--model", default=os.environ.get("OPENCLAW_MODEL", "deepseek-v4-flash"))
    p.add_argument("--api-base", default=os.environ.get("OPENAI_BASE_URL", openclaw_repair.DEFAULT_API_BASE))
    p.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY", ""))
    p.add_argument("--max-samples", type=int, default=5)
    p.add_argument("--temperature", type=float, default=0.7)
    p.add_argument("--max-file-bytes", type=int, default=openclaw_repair.DEFAULT_MAX_FILE_BYTES)
    p.add_argument("--threads", type=int, default=4)
    p.add_argument("--max-instances", type=int, default=10_000)
    p.add_argument("--resume", action="store_true",
                   help="skip bugs that already have a result.json")
    p.add_argument("--verbose", action="store_true")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not args.api_key:
        print("ERROR: --api-key (or OPENAI_API_KEY env var) is required", file=sys.stderr)
        return 2

    d4j_client.set_url(args.d4j_url)
    d4j_client.set_host_workspace(args.workspace)
    if not d4j_client.health_check():
        print(f"ERROR: D4J docker not reachable at {args.d4j_url}", file=sys.stderr)
        return 2

    bugs = read_bug_list(args.bug_list)[: args.max_instances]
    run_name = args.run_name or f"{args.model.replace('/', '_')}_s{args.max_samples}"
    out_dir = Path(args.output_dir) / run_name
    out_dir.mkdir(parents=True, exist_ok=True)

    def worker(item):
        proj, bid = item
        bug_key = f"{proj}_{bid}"
        existing = out_dir / "per_bug" / bug_key / "result.json"
        if args.resume and existing.exists():
            logger.info("[skip-existing] %s", bug_key)
            return bug_key, "skipped"
        t0 = time.time()
        try:
            r = openclaw_repair.repair_bug(
                proj, bid,
                model=args.model, api_base=args.api_base, api_key=args.api_key,
                max_samples=args.max_samples, temperature=args.temperature,
                max_file_bytes=args.max_file_bytes, out_dir=out_dir)
            tag = "PASS" if r.get("trigger_pass") else "fail"
            logger.info("[%s] %s in %.0fs (sample %s)", tag, bug_key,
                        time.time() - t0, r.get("plausible_sample"))
            return bug_key, tag
        except Exception as e:
            logger.exception("[crash] %s: %s", bug_key, e)
            return bug_key, f"crash: {e!r}"

    logger.info("running %d bugs with %d threads → %s", len(bugs), args.threads, out_dir)
    with cf.ThreadPoolExecutor(max_workers=args.threads) as ex:
        list(ex.map(worker, bugs))

    summary = aggregate(out_dir)
    (out_dir / "result.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps({k: v for k, v in summary.items() if k != "rows"}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
