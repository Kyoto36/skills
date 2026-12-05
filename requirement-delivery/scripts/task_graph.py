#!/usr/bin/env python3
"""Lightweight Task DAG manager for `requirement-delivery` v1.0.0 (`task-graph.json`).

Provides cycle validation, ready-task scheduling (respecting `depends_on` and
contract locks), per-task status transitions, and summary telemetry so the
orchestrator never maintains complex dependency graphs in working memory.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


VALID_STATUSES = {"pending", "in_progress", "reviewing", "passed", "failed", "blocked", "skipped"}


def load_graph(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"task-graph.json not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        raise ValueError(f"Invalid task-graph schema in {path}")
    return data


def save_graph(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def validate_graph(data: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Validate unique task IDs, known dependency refs, and absence of cycles."""
    errors: List[str] = []
    tasks = data.get("tasks") or []
    by_id: Dict[str, Dict[str, Any]] = {}
    for idx, t in enumerate(tasks):
        if not isinstance(t, dict):
            errors.append(f"tasks[{idx}] is not an object")
            continue
        tid = str(t.get("task_id") or "").strip()
        if not tid:
            errors.append(f"tasks[{idx}] missing task_id")
            continue
        if tid in by_id:
            errors.append(f"duplicate task_id: {tid}")
            continue
        by_id[tid] = t
        st = str(t.get("status") or "pending")
        if st not in VALID_STATUSES:
            errors.append(f"{tid}: invalid status '{st}'")

    for tid, t in by_id.items():
        for dep in t.get("depends_on") or []:
            if dep not in by_id:
                errors.append(f"{tid}: unknown dependency '{dep}'")
            elif dep == tid:
                errors.append(f"{tid}: self-dependency")

    # Kahn / DFS cycle detection
    state: Dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done

    def _dfs(node: str, trail: List[str]) -> None:
        st = state.get(node, 0)
        if st == 2:
            return
        if st == 1:
            errors.append(f"cycle detected: {' -> '.join(trail + [node])}")
            return
        state[node] = 1
        for dep in by_id[node].get("depends_on") or []:
            if dep in by_id:
                _dfs(dep, trail + [node])
        state[node] = 2

    for tid in by_id:
        if state.get(tid, 0) == 0:
            _dfs(tid, [])

    return len(errors) == 0, errors


def compute_ready_tasks(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return pending tasks whose dependencies are all `passed` (or `skipped`)."""
    tasks = data.get("tasks") or []
    status_by_id = {str(t.get("task_id")): str(t.get("status") or "pending") for t in tasks if isinstance(t, dict)}
    ready: List[Dict[str, Any]] = []
    for t in tasks:
        if not isinstance(t, dict):
            continue
        if str(t.get("status") or "pending") != "pending":
            continue
        deps = [str(d) for d in (t.get("depends_on") or [])]
        if all(status_by_id.get(d) in {"passed", "skipped"} for d in deps):
            ready.append(t)
    return ready


def update_task_status(
    data: Dict[str, Any],
    task_id: str,
    status: str,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid status '{status}'. Expected one of {sorted(VALID_STATUSES)}")
    for t in data.get("tasks") or []:
        if isinstance(t, dict) and t.get("task_id") == task_id:
            t["status"] = status
            if note is not None:
                t["last_note"] = note
            return t
    raise KeyError(f"Task '{task_id}' not found")


def summarize_graph(data: Dict[str, Any]) -> Dict[str, Any]:
    tasks = [t for t in (data.get("tasks") or []) if isinstance(t, dict)]
    counts: Dict[str, int] = {}
    for t in tasks:
        st = str(t.get("status") or "pending")
        counts[st] = counts.get(st, 0) + 1
    ready = compute_ready_tasks(data)
    ok, errors = validate_graph(data)
    return {
        "valid": ok,
        "errors": errors,
        "total_tasks": len(tasks),
        "counts": counts,
        "ready_task_ids": [t.get("task_id") for t in ready],
        "ready_tasks": ready,
        "all_done": len(tasks) > 0 and all(str(t.get("status")) in {"passed", "skipped"} for t in tasks),
    }


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate and schedule task-graph.json for requirement-delivery.")
    parser.add_argument("--graph", required=True, help="Path to task-graph.json")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("validate", help="Validate schema, dependencies, and cycles.")
    sub.add_parser("ready", help="List currently dispatchable tasks.")
    sub.add_parser("summary", help="Print full status counts and ready tasks.")

    p_upd = sub.add_parser("set-status", help="Update a task status.")
    p_upd.add_argument("--task-id", required=True)
    p_upd.add_argument("--status", required=True, choices=sorted(VALID_STATUSES))
    p_upd.add_argument("--note", default=None)

    args = parser.parse_args(argv)
    graph_path = Path(args.graph).expanduser().resolve()
    data = load_graph(graph_path)

    if args.cmd == "validate":
        ok, errors = validate_graph(data)
        print(json.dumps({"valid": ok, "errors": errors}, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    if args.cmd == "ready":
        ok, errors = validate_graph(data)
        if not ok:
            print(json.dumps({"valid": False, "errors": errors}, ensure_ascii=False, indent=2))
            return 1
        ready = compute_ready_tasks(data)
        print(json.dumps({"ready_count": len(ready), "ready_tasks": ready}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "summary":
        print(json.dumps(summarize_graph(data), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "set-status":
        updated = update_task_status(data, args.task_id, args.status, note=args.note)
        save_graph(graph_path, data)
        print(json.dumps({"updated": updated, "summary": summarize_graph(data)}, ensure_ascii=False, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
