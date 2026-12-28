"""Read-only capacity gate for Eva's existing optional idle workers."""
from datetime import UTC as UTC, datetime as datetime
import math
import os
from pathlib import Path

from eva.application import task_runtime


def spare_compute_available() -> bool:
    """Compare real load with visible CPU capacity, including a container quota."""
    try:
        cpus = float(len(os.sched_getaffinity(0)))
        quota = Path("/sys/fs/cgroup/cpu.max")
        if quota.exists():
            maximum, period = quota.read_text().split()
            if maximum != "max":
                cpus = min(cpus, int(maximum) / int(period))
        load = os.getloadavg()[0]
        return math.isfinite(load) and load >= 0 and cpus > 0 and load < cpus
    except (OSError, AttributeError, ValueError, ZeroDivisionError):
        return False


def idle_capacity_available(*, model, reflection_budget, delegated_work_store, initiative_capacity=None) -> bool:
    return task_runtime.engine().idle_capacity(
        model, reflection_budget, delegated_work_store, initiative_capacity, spare_compute_available)
