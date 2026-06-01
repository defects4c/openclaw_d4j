"""
d4j_client.py — HTTP client for defects4j Docker web service.

All defects4j operations run inside the Docker container via webapp.py.
Source files are visible on the HOST through the Docker volume mount:
  Docker /workspace ↔ host WORKSPACE (default: ./d4j-workspace)
"""

import logging
import os
import re
import requests
from typing import Tuple, Optional

logger = logging.getLogger("agentless_d4j")

D4J_URL = "http://127.0.0.1:8090"
CONTAINER_WORKSPACE = "/workspace"
HOST_WORKSPACE = "./d4j-workspace"
REQUEST_TIMEOUT = 1800


def set_url(url: str):
    global D4J_URL
    D4J_URL = url.rstrip("/")


def set_host_workspace(ws: str):
    global HOST_WORKSPACE
    HOST_WORKSPACE = os.path.abspath(ws)


def host_project_dir(project: str, bug_id: int) -> str:
    return os.path.abspath(
        os.path.join(HOST_WORKSPACE, f"{project.lower()}_{bug_id}_buggy")
    )


def container_project_dir(project: str, bug_id: int) -> str:
    return f"{CONTAINER_WORKSPACE}/{project.lower()}_{bug_id}_buggy"


# ── Core HTTP wrappers ──

def health_check() -> bool:
    try:
        resp = requests.get(f"{D4J_URL}/health", timeout=5)
        return resp.status_code == 200
    except Exception:
        return False


_CONN_RETRIES = 5
_CONN_BACKOFF = 4.0  # seconds, exponential base


def _post_with_retry(url: str, payload: dict, op: str) -> Tuple[int, str, str]:
    import time
    last_err = ""
    for attempt in range(_CONN_RETRIES):
        try:
            resp = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT)
            data = resp.json()
            return data.get("returncode", 1), data.get("stdout", ""), data.get("stderr", "")
        except (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError) as e:
            last_err = f"CONNRESET: {e}"
            delay = _CONN_BACKOFF * (1.5 ** attempt)
            logger.warning("%s connection error (attempt %d/%d), sleeping %.1fs: %s",
                           op, attempt + 1, _CONN_RETRIES, delay, e)
            time.sleep(delay)
        except Exception as e:
            logger.error("%s failed: %s", op, e)
            return 1, "", str(e)
    logger.error("%s exhausted %d connection retries: %s", op, _CONN_RETRIES, last_err)
    return 1, "", last_err


def d4j_exec(args: list, cwd: Optional[str] = None) -> Tuple[int, str, str]:
    """Run a defects4j subcommand inside Docker."""
    cwd = cwd or CONTAINER_WORKSPACE
    payload = {"args": args, "cwd": cwd}
    logger.debug("d4j_exec: defects4j %s", " ".join(str(a) for a in args))
    return _post_with_retry(f"{D4J_URL}/api/exec", payload, "d4j_exec")


def d4j_shell(cmd: str, cwd: Optional[str] = None) -> Tuple[int, str, str]:
    """Run a shell command inside Docker."""
    cwd = cwd or CONTAINER_WORKSPACE
    payload = {"cmd": cmd, "cwd": cwd}
    logger.debug("d4j_shell: %s", cmd[:200])
    return _post_with_retry(f"{D4J_URL}/api/exec-shell", payload, "d4j_shell")


def d4j_upload(local_path: str, container_path: str) -> dict:
    try:
        with open(local_path, "rb") as f:
            resp = requests.post(
                f"{D4J_URL}/api/upload",
                data={"path": container_path}, files={"file": f}, timeout=60)
        return resp.json()
    except Exception as e:
        logger.error("d4j_upload failed: %s", e)
        return {"error": str(e)}


def d4j_download(container_path: str, local_path: str) -> bool:
    try:
        resp = requests.get(
            f"{D4J_URL}/api/download", params={"path": container_path}, timeout=60)
        if resp.status_code == 200:
            with open(local_path, "wb") as f:
                f.write(resp.content)
            return True
        return False
    except Exception as e:
        logger.error("d4j_download failed: %s", e)
        return False


# ── Convenience wrappers ──

def checkout(project: str, bug_id: int, work_dir: Optional[str] = None) -> Tuple[int, str, str]:
    """Checkout a buggy version via Docker API. Cleans up stale dirs first."""
    if work_dir is None:
        work_dir = container_project_dir(project, bug_id)
    d4j_shell(
        f"rm -rf {work_dir} 2>&1 || "
        f"(chmod -R 777 {work_dir} 2>/dev/null && rm -rf {work_dir} 2>&1) || true"
    )
    rc, stdout, stderr = d4j_exec(["checkout", "-p", project, "-v", f"{bug_id}b", "-w", work_dir])
    if rc == 0:
        ls_rc, ls_out, _ = d4j_shell(f"find {work_dir} -name '*.java' | head -5")
        if (ls_out or "").strip():
            logger.info("  checkout OK: %s", (ls_out or "").strip().split('\n')[0])
    return rc, stdout, stderr


def compile_project(project: str, bug_id: int) -> Tuple[bool, str]:
    cdir = container_project_dir(project, bug_id)
    rc, stdout, stderr = d4j_shell(f"cd {cdir} && defects4j compile")
    combined = stdout + stderr
    ok = rc == 0 and "BUILD FAILED" not in combined
    return ok, combined


def run_tests(project: str, bug_id: int) -> Tuple[bool, str, int]:
    cdir = container_project_dir(project, bug_id)
    rc, stdout, stderr = d4j_shell(f"cd {cdir} && defects4j test")
    combined = stdout + stderr
    if "BUILD FAILED" in combined:
        return False, combined, -1
    m = re.search(r"Failing tests:\s*(\d+)", stdout)
    num_fail = int(m.group(1)) if m else -1
    return num_fail == 0, combined, num_fail


def run_relevant_tests(project: str, bug_id: int) -> Tuple[bool, str, int]:
    cdir = container_project_dir(project, bug_id)
    rc, stdout, stderr = d4j_shell(f"cd {cdir} && defects4j test -r")
    combined = stdout + stderr
    if "BUILD FAILED" in combined:
        return False, combined, -1
    m = re.search(r"Failing tests:\s*(\d+)", stdout)
    num_fail = int(m.group(1)) if m else -1
    return num_fail == 0, combined, num_fail


def get_bug_info(project: str, bug_id: int) -> str:
    rc, stdout, stderr = d4j_exec(["info", "-p", project, "-b", str(bug_id)])
    return stdout if rc == 0 else f"Error: {stderr}"


def get_trigger_tests(project: str, bug_id: int) -> list:
    cdir = container_project_dir(project, bug_id)
    rc, stdout, stderr = d4j_shell(f"cd {cdir} && defects4j export -p tests.trigger")
    if rc == 0 and stdout.strip():
        return [t.strip() for t in stdout.strip().splitlines() if t.strip()]
    rc2, stdout2, _ = d4j_shell(f"cat {cdir}/failing_tests 2>/dev/null || true")
    if stdout2.strip():
        tests = []
        for line in stdout2.splitlines():
            line = line.strip()
            if line.startswith("--- "):
                tests.append(line[4:].strip())
        if tests:
            return tests
    return []


def read_file_via_api(container_path: str) -> Optional[str]:
    """Read a file's content via Docker shell API."""
    rc, stdout, stderr = d4j_shell(f"cat {container_path}")
    if rc == 0:
        return stdout
    return None
