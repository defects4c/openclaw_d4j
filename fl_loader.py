"""
fl_loader.py — Fault localization data loading.

Supports multiple FL sources:
  1. Defects4J buggy-lines / buggy-methods files (RepairAgent format)
  2. CSV file with columns: project,bug_id,file,function,start_line,end_line,score
  3. JSON file with structured FL entries
  4. External command that produces JSON on stdout
  5. **Fallback**: extract modified sources from `defects4j info` output,
     then resolve the actual file path in the HOST workspace checkout and
     scan for the class/method.

Output: list of FLEntry dataclass instances.
"""

import csv
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger("agentless_d4j")


@dataclass
class FLEntry:
    """A single suspicious location from fault localization."""
    project_id: str
    bug_id: int
    suspicious_file: str           # relative path inside the checkout
    suspicious_class: str = ""     # fully-qualified class name
    suspicious_function: str = ""
    start_line: int = 0
    end_line: int = 0
    rank: int = 0
    score: float = 0.0
    trigger_tests: List[str] = field(default_factory=list)
    failing_test_info: str = ""
    repo_path: str = ""            # HOST path to the checked-out project

    def to_dict(self):
        return asdict(self)


# ═══════════════════════════════════════════════════════════════════
#  Parse `defects4j info` output
# ═══════════════════════════════════════════════════════════════════

def parse_bug_info(info_text: str) -> dict:
    """Parse the raw `defects4j info` output into structured fields."""
    result = {
        "revision_id": "",
        "revision_date": "",
        "bug_report_id": "",
        "bug_report_url": "",
        "root_cause_tests": [],   # list of {test, message}
        "modified_sources": [],   # list of fully-qualified class names
        "raw_root_cause": "",
    }

    lines = info_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()

        if line.startswith("Revision ID (fixed"):
            # value is 2 lines below (past the dashes)
            if i + 2 < len(lines):
                result["revision_id"] = lines[i + 2].strip()
                i += 3; continue

        if line.startswith("Revision date (fixed"):
            if i + 2 < len(lines):
                result["revision_date"] = lines[i + 2].strip()
                i += 3; continue

        if line.startswith("Bug report id:"):
            if i + 1 < len(lines):
                result["bug_report_id"] = lines[i + 1].strip()
                i += 2; continue

        if line.startswith("Bug report url:"):
            if i + 1 < len(lines):
                result["bug_report_url"] = lines[i + 1].strip()
                i += 2; continue

        if line.startswith("Root cause in triggering tests:"):
            i += 1
            rc_lines = []
            while i < len(lines) and not lines[i].startswith("---"):
                tl = lines[i].strip()
                if tl.startswith("- "):
                    test_name = tl[2:].strip()
                    result["root_cause_tests"].append({"test": test_name, "message": ""})
                elif tl.startswith("--> ") and result["root_cause_tests"]:
                    result["root_cause_tests"][-1]["message"] = tl[4:].strip()
                rc_lines.append(tl)
                i += 1
            result["raw_root_cause"] = "\n".join(rc_lines)
            continue

        if line.startswith("List of modified sources:"):
            i += 1
            while i < len(lines) and not lines[i].startswith("---"):
                src = lines[i].strip()
                if src.startswith("- "):
                    src = src[2:].strip()
                if src and not src.startswith("Summary") and not src.startswith("Number"):
                    result["modified_sources"].append(src)
                i += 1
            continue

        i += 1

    return result


def format_bug_description(parsed_info: dict) -> str:
    """Format parsed bug info into a clean, concise description."""
    parts = []

    if parsed_info.get("bug_report_url"):
        parts.append(f"Bug report: {parsed_info['bug_report_url']}")

    if parsed_info.get("modified_sources"):
        parts.append("\nModified source file(s):")
        for src in parsed_info["modified_sources"]:
            parts.append(f"  - `{src}`")

    if parsed_info.get("root_cause_tests"):
        parts.append("\nRoot cause from triggering test(s):")
        for tc in parsed_info["root_cause_tests"]:
            parts.append(f"  - `{tc['test']}`")
            if tc["message"]:
                parts.append(f"    Error: {tc['message']}")

    return "\n".join(parts) if parts else "(no structured info available)"


# ═══════════════════════════════════════════════════════════════════
#  Resolve class name → file path in a HOST checkout directory
# ═══════════════════════════════════════════════════════════════════

def resolve_class_to_file(class_name: str, project_dir: str) -> Optional[str]:
    """Given a fully-qualified Java class name (e.g. org.jfree.chart.Foo),
    find the corresponding .java file inside the HOST project_dir.
    Returns the relative path within project_dir, or None."""

    path_fragment = class_name.replace(".", os.sep) + ".java"

    for root, dirs, files in os.walk(project_dir):
        # Skip hidden dirs, build dirs, test dirs
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("build", "target", "bin")]
        for f in files:
            if f.endswith(".java"):
                full = os.path.join(root, f)
                rel = os.path.relpath(full, project_dir)
                if rel.endswith(path_fragment):
                    return rel

    # Fallback: search by simple class name
    simple_name = class_name.rsplit(".", 1)[-1] + ".java"
    candidates = []
    for root, dirs, files in os.walk(project_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("build", "target", "bin")]
        if simple_name in files:
            full = os.path.join(root, simple_name)
            rel = os.path.relpath(full, project_dir)
            # Prefer source over test
            if "test" not in rel.lower():
                candidates.insert(0, rel)
            else:
                candidates.append(rel)
    return candidates[0] if candidates else None


def find_class_line_range(file_path: str, class_name: str) -> tuple:
    """Find approximate start/end lines for a class in a Java file.
    Returns (start_line, end_line)."""
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        return (1, 100)

    simple_name = class_name.rsplit(".", 1)[-1]
    total = len(lines)
    start = 1

    for i, line in enumerate(lines, 1):
        if re.search(rf'\bclass\s+{re.escape(simple_name)}\b', line):
            start = max(1, i - 2)
            break

    return (start, total)


# ═══════════════════════════════════════════════════════════════════
#  FL from defects4j info (fallback)
# ═══════════════════════════════════════════════════════════════════

def extract_fl_from_info(project: str, bug_id: int,
                         info_text: str, host_project_dir: str) -> List[FLEntry]:
    """Extract FL entries from `defects4j info` output by:
    1. Parsing the "List of modified sources" from info
    2. Resolving each class name to an actual file on HOST
    3. Finding approximate line ranges

    host_project_dir: HOST path to the checked-out project
    """
    parsed = parse_bug_info(info_text)
    modified = parsed.get("modified_sources", [])

    if not modified:
        logger.warning("  No 'List of modified sources' found in defects4j info output")
        return []

    entries = []
    for rank, class_name in enumerate(modified, 1):
        rel_path = None
        start, end = 1, 100

        if host_project_dir and os.path.isdir(host_project_dir):
            rel_path = resolve_class_to_file(class_name, host_project_dir)
            if rel_path:
                abs_path = os.path.join(host_project_dir, rel_path)
                start, end = find_class_line_range(abs_path, class_name)
                logger.info("  FL fallback: %s -> %s (lines %d-%d)", class_name, rel_path, start, end)
        
        if not rel_path:
            # Construct best-guess path
            rel_path = class_name.replace(".", "/") + ".java"
            logger.info("  FL fallback: %s -> %s (guessed path)", class_name, rel_path)

        entries.append(FLEntry(
            project_id=project,
            bug_id=bug_id,
            suspicious_file=rel_path,
            suspicious_class=class_name,
            start_line=start,
            end_line=end,
            rank=rank,
            score=0.8,
        ))

    return entries


# ═══════════════════════════════════════════════════════════════════
#  Explicit FL data loaders
# ═══════════════════════════════════════════════════════════════════

def load_fl_from_buggy_lines(data_dir: str, project: str, bug_id: int) -> List[FLEntry]:
    """Load FL from Defects4J buggy-lines format."""
    bl_file = os.path.join(data_dir, "buggy-lines", f"{project}-{bug_id}.buggy.lines")
    bm_file = os.path.join(data_dir, "buggy-methods", f"{project}-{bug_id}.buggy.methods")

    files_lines = {}
    if os.path.exists(bl_file):
        with open(bl_file) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                parts = line.split("#")
                if len(parts) >= 3:
                    fpath = parts[0]
                    try:
                        lineno = int(parts[1])
                    except ValueError:
                        continue
                    files_lines.setdefault(fpath, []).append(lineno)

    entries = []
    for fpath, lines in files_lines.items():
        lines.sort()
        entries.append(FLEntry(
            project_id=project, bug_id=bug_id,
            suspicious_file=fpath,
            start_line=min(lines), end_line=max(lines),
            rank=1, score=1.0,
        ))

    if os.path.exists(bm_file):
        with open(bm_file) as f:
            methods = [m.strip() for m in f if m.strip()]
        for entry in entries:
            for m in methods:
                if entry.suspicious_file in m or m.endswith("1"):
                    entry.suspicious_function = m.split("#")[0] if "#" in m else m
                    break

    return entries


def load_fl_from_csv(csv_path: str) -> List[FLEntry]:
    entries = []
    with open(csv_path) as f:
        reader = csv.DictReader(f)
        for i, row in enumerate(reader):
            tests = row.get("trigger_tests", "")
            test_list = [t.strip() for t in tests.split(";") if t.strip()] if tests else []
            entries.append(FLEntry(
                project_id=row.get("project", ""),
                bug_id=int(row.get("bug_id", 0)),
                suspicious_file=row.get("file", ""),
                suspicious_function=row.get("function", ""),
                start_line=int(row.get("start_line", 0)),
                end_line=int(row.get("end_line", 0)),
                rank=i + 1,
                score=float(row.get("score", 0.0)),
                trigger_tests=test_list,
            ))
    return entries


def load_fl_from_json(json_path: str) -> List[FLEntry]:
    with open(json_path) as f:
        data = json.load(f)
    entries = []
    for item in data:
        entries.append(FLEntry(
            project_id=item.get("project_id", item.get("project", "")),
            bug_id=int(item.get("bug_id", 0)),
            suspicious_file=item.get("suspicious_file", item.get("file", "")),
            suspicious_function=item.get("suspicious_function", item.get("function", "")),
            start_line=int(item.get("start_line", 0)),
            end_line=int(item.get("end_line", 0)),
            rank=int(item.get("rank", 0)),
            score=float(item.get("score", 0.0)),
            trigger_tests=item.get("trigger_tests", []),
            failing_test_info=item.get("failing_test_info", ""),
        ))
    return entries


def load_fl_from_command(cmd: str, project: str, bug_id: int) -> List[FLEntry]:
    full_cmd = f"{cmd} {project} {bug_id}"
    logger.info("Running FL command: %s", full_cmd)
    result = subprocess.run(full_cmd, shell=True, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        logger.error("FL command failed: %s", result.stderr)
        return []
    try:
        data = json.loads(result.stdout)
        entries = []
        for item in (data if isinstance(data, list) else [data]):
            entries.append(FLEntry(
                project_id=project, bug_id=bug_id,
                suspicious_file=item.get("file", ""),
                suspicious_function=item.get("function", ""),
                start_line=int(item.get("start_line", 0)),
                end_line=int(item.get("end_line", 0)),
                rank=int(item.get("rank", 0)),
                score=float(item.get("score", 0.0)),
                trigger_tests=item.get("trigger_tests", []),
            ))
        return entries
    except json.JSONDecodeError:
        logger.error("FL command output is not valid JSON")
        return []


# ═══════════════════════════════════════════════════════════════════
#  Main FL dispatcher
# ═══════════════════════════════════════════════════════════════════

def load_fl(project: str, bug_id: int, *,
            data_dir: str = "",
            csv_path: str = "",
            json_path: str = "",
            fl_command: str = "",
            info_text: str = "",
            host_project_dir: str = "") -> List[FLEntry]:
    """Load FL from the first available source.
    Priority: json > csv > buggy-lines > command > defects4j-info fallback.

    New args:
        info_text:        raw output of `defects4j info` (for fallback)
        host_project_dir: HOST path to the checked-out project (for file resolution)
    """

    if json_path and os.path.exists(json_path):
        entries = [e for e in load_fl_from_json(json_path)
                   if e.project_id == project and e.bug_id == bug_id]
        if entries:
            return entries

    if csv_path and os.path.exists(csv_path):
        entries = [e for e in load_fl_from_csv(csv_path)
                   if e.project_id == project and e.bug_id == bug_id]
        if entries:
            return entries

    if data_dir:
        entries = load_fl_from_buggy_lines(data_dir, project, bug_id)
        if entries:
            return entries

    if fl_command:
        entries = load_fl_from_command(fl_command, project, bug_id)
        if entries:
            return entries

    # ── Fallback: extract from defects4j info ──
    if info_text:
        logger.info("  FL: no explicit FL data — extracting from defects4j info ...")
        entries = extract_fl_from_info(project, bug_id, info_text, host_project_dir)
        if entries:
            return entries

    logger.warning("No FL data found for %s-%d (all sources exhausted)", project, bug_id)
    return []


def generate_fl_csv(bugs: List[dict], data_dir: str, output_path: str):
    all_entries = []
    for bug in bugs:
        entries = load_fl_from_buggy_lines(data_dir, bug["project"], bug["bug_id"])
        all_entries.extend(entries)
    with open(output_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["project", "bug_id", "file", "function", "start_line",
                          "end_line", "score", "trigger_tests"])
        for e in all_entries:
            writer.writerow([e.project_id, e.bug_id, e.suspicious_file,
                             e.suspicious_function, e.start_line, e.end_line,
                             e.score, ";".join(e.trigger_tests)])
    logger.info("Wrote FL CSV with %d entries to %s", len(all_entries), output_path)
    return all_entries


# ═══════════════════════════════════════════════════════════════════
#  FL classification: label bug complexity for analysis
# ═══════════════════════════════════════════════════════════════════

# Labels (from broadest to narrowest):
#   multi_file      — edits span multiple files
#   multi_function  — single file but multiple distinct functions
#   single_function — single file, single function
#   single_hunk     — single file, single function, contiguous lines
#   single_line     — single file, single function, exactly one line


def _are_lines_contiguous(entries: List[FLEntry], gap: int = 1) -> bool:
    """Check if all FL entries form a contiguous block of lines.

    Two entries are contiguous if there is no gap larger than `gap` lines
    between the end of one and the start of the next (after sorting).
    """
    if len(entries) <= 1:
        return True
    sorted_entries = sorted(entries, key=lambda e: (e.start_line, e.end_line))
    for i in range(1, len(sorted_entries)):
        prev_end = sorted_entries[i - 1].end_line
        curr_start = sorted_entries[i].start_line
        if curr_start > prev_end + gap + 1:
            return False
    return True


def classify_fl_entries(entries: List[FLEntry]) -> dict:
    """Classify a set of FL entries for a single bug into a complexity label.

    Returns a dict with:
      - label: one of multi_file, multi_function, single_function, single_hunk, single_line
      - num_files: number of distinct files
      - num_functions: number of distinct functions
      - num_entries: total entries
      - total_lines: sum of (end_line - start_line + 1) across all entries
      - files: list of distinct file paths
      - functions: list of distinct function names
    """
    if not entries:
        return {
            "label": "empty",
            "num_files": 0,
            "num_functions": 0,
            "num_entries": 0,
            "total_lines": 0,
            "files": [],
            "functions": [],
        }

    files = list(dict.fromkeys(e.suspicious_file for e in entries if e.suspicious_file))
    functions = list(dict.fromkeys(
        e.suspicious_function for e in entries
        if e.suspicious_function and e.suspicious_function not in ("(see file)", "")
    ))
    total_lines = sum(max(1, e.end_line - e.start_line + 1) for e in entries)
    num_files = len(files)
    num_functions = max(len(functions), 1) if entries else 0

    # Determine label
    if num_files > 1:
        label = "multi_file"
    elif num_functions > 1:
        label = "multi_function"
    elif total_lines == 1:
        label = "single_line"
    elif _are_lines_contiguous(entries):
        label = "single_hunk"
    else:
        label = "single_function"

    return {
        "label": label,
        "num_files": num_files,
        "num_functions": num_functions,
        "num_entries": len(entries),
        "total_lines": total_lines,
        "files": files,
        "functions": functions,
    }


def classify_and_save_meta(
    bugs_fl: dict,
    output_path: str,
) -> List[dict]:
    """Classify FL entries for each bug and write a meta.jsonl file.

    Args:
        bugs_fl: dict mapping (project, bug_id) -> List[FLEntry]
        output_path: path to write fl_meta.jsonl

    Returns:
        list of classification records
    """
    records = []
    for (project, bug_id), entries in sorted(bugs_fl.items()):
        classification = classify_fl_entries(entries)
        record = {
            "instance_id": f"{project}_{bug_id}",
            "project_id": project,
            "bug_id": bug_id,
            **classification,
        }
        records.append(record)

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w") as f:
        for record in records:
            f.write(json.dumps(record) + "\n")

    # Summary stats
    from collections import Counter
    label_counts = Counter(r["label"] for r in records)
    logger.info(
        "FL classification: %d bugs → %s",
        len(records),
        dict(label_counts),
    )
    return records
