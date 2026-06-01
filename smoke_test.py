"""smoke_test.py — Verify Docker + DeepSeek + workspace connectivity.

Usage:
    source deepseek.sh
    python3 smoke_test.py --bug Chart:1
"""

import argparse
import os
import sys

import d4j_client
import openclaw_repair


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--bug", default="Chart:1")
    p.add_argument("--d4j-url", default="http://127.0.0.1:8091")
    p.add_argument("--workspace", default=os.environ.get(
        "D4J_LOCAL_WORKSPACE",
        "/data/wj/wj_code/defects4c_dirs/defects4j_docker_web/d4j-workspace"))
    p.add_argument("--model", default=os.environ.get("OPENCLAW_MODEL", "deepseek-v4-flash"))
    p.add_argument("--api-base", default=os.environ.get("OPENAI_BASE_URL", openclaw_repair.DEFAULT_API_BASE))
    p.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY", ""))
    args = p.parse_args()

    print(f"[1/4] D4J docker health @ {args.d4j_url} …")
    d4j_client.set_url(args.d4j_url)
    d4j_client.set_host_workspace(args.workspace)
    if not d4j_client.health_check():
        print("    FAIL"); return 2
    print("    OK")

    print(f"[2/4] DeepSeek ping ({args.model}) …")
    if not args.api_key:
        print("    FAIL (no api key)"); return 2
    try:
        reply = openclaw_repair.deepseek_chat(
            [{"role": "user", "content": "Reply with the literal word PONG."}],
            model=args.model, api_base=args.api_base, api_key=args.api_key,
            max_tokens=16, temperature=0.0, retries=1, timeout=30)
        print(f"    OK (reply: {reply.strip()[:40]!r})")
    except Exception as e:
        print(f"    FAIL: {e}"); return 2

    proj, bid = args.bug.split(":")
    bid = int(bid)
    print(f"[3/4] `defects4j info -p {proj} -b {bid}` …")
    info = d4j_client.get_bug_info(proj, bid)
    if "Bug" not in info and "Revision" not in info and "List of modified sources" not in info:
        print(f"    FAIL (no recognised fields, head: {info[:200]!r})"); return 2
    print(f"    OK ({len(info)} bytes)")

    print(f"[4/4] checkout {proj}:{bid} via docker …")
    rc, sout, serr = d4j_client.checkout(proj, bid)
    if rc != 0:
        print(f"    FAIL rc={rc}: {(serr or sout)[-300:]}"); return 2
    host = d4j_client.host_project_dir(proj, bid)
    java_count = sum(1 for _ in __import__("pathlib").Path(host).rglob("*.java")) if os.path.isdir(host) else 0
    print(f"    OK host={host} java_files={java_count}")
    print("\nAll smoke checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
