"""Read the hardware and network summary only when requested by setup."""

from collections.abc import Callable
import os
from pathlib import Path
import shutil
import socket
from typing import Any

from eva.application.appliance_setup import recommend_hardware_tier


def host_capacity() -> tuple[int, float]:
    cpu_count = os.cpu_count() or 2
    ram_gib = 8.0
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    ram_gib = round(kb / (1024 * 1024), 1)
                    break
        except (OSError, ValueError, IndexError):
            pass
    return cpu_count, ram_gib


def describe_host(lan_addresses: Callable[[], list[str]]) -> dict[str, Any]:
    cpu_count, ram_gib = host_capacity()
    disk_free_gib = 50.0
    try:
        usage = shutil.disk_usage("/")
        disk_free_gib = round(usage.free / (1024**3), 1)
    except OSError:
        pass
    import platform

    raw_machine = platform.machine().lower()
    arch = "arm64" if raw_machine in {"aarch64", "arm64"} else "amd64"
    recommended = recommend_hardware_tier(ram_gib, cpu_count)
    return {
        "architecture": arch,
        "cpu_count": cpu_count,
        "ram_gib": ram_gib,
        "disk_free_gib": disk_free_gib,
        "recommended_tier": recommended,
        "hostname": socket.gethostname(),
        "lan_ips": lan_addresses(),
    }
