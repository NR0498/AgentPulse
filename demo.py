from __future__ import annotations

from agent import process_failure
from database import create_task, dashboard_stats, unresolved_failures
from task_catalog import TASKS
from workers import run_task


def main() -> None:
    for task_type in ("network_sync", "data_validation", "report_generation", "clean_dataset"):
        payload = TASKS[task_type]["defaults"]
        task = create_task(task_type, payload)
        result = run_task(task["id"], task_type, payload)
        print(f"[TASK] {task_type}: {result['status']}")

    for failure in unresolved_failures(undecided_only=True):
        decision = process_failure(failure)
        print(f"[AGENT] {failure['task_type']}: {decision['action']} ({decision['confidence']:.0%})")

    print("[DASHBOARD]", dashboard_stats())


if __name__ == "__main__":
    main()

