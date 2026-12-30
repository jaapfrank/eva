"""Zero-mock post-deploy live reality verifier for Eva2 (#71).

Runs directly on the installed host (`/opt/eva2`, `/var/lib/eva2-local`) using
stdlib probes and an isolated Eva decision check and reports honest PASS/FAIL gates across:
  1. deploy_parity         - git HEAD matches synced commit, core units active, 0 orphan codex
  2. rust_edge_active      - eva-edge-rs & libeva_native_rs.so installed and actually running
  3. resources_idle_budget - total Eva + Docker RSS and idle wake-word CPU/RAM within bounds
  4. voice_and_transport   - live HTTP/TLS/Wyoming sockets + no codex_v3 900ms silence race
  5. proactive_and_tokens  - WILL token burn bounded, mandate & Telegram delivery unblocked
  6. brain_and_persona     - live character active, style_mirror intact, 0 recent Core crashes
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request

if __package__:
    from .proactive_usage import USAGE_SQL
    from .check_delegated_runtime_profiles import profile_differences, systemd_profile
    from .compose_test_resources import LIST_COMPOSE, isolated_groups, isolated_process, postgres_usage
else:
    # Direct invocation starts in src/tools. Resolve our own package first.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.proactive_usage import USAGE_SQL
    from tools.check_delegated_runtime_profiles import profile_differences, systemd_profile
    from tools.compose_test_resources import LIST_COMPOSE, isolated_groups, isolated_process, postgres_usage

CONTRACT = "EvaLiveRealityCheck/v1"


def _run(cmd: list[str], *, timeout: float = 8.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


def _tcp_open(host: str, port: int, *, timeout: float = 2.0, tls: bool = False) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            if tls:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                with ctx.wrap_socket(sock, server_hostname=host):
                    return True, "tls_ok"
            return True, "tcp_ok"
    except OSError as exc:
        return False, str(exc)


def _http_status(url: str, *, timeout: float = 2.5) -> tuple[int, str]:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), "ok"
    except urllib.error.HTTPError as exc:
        return int(exc.code), f"http_{exc.code}"
    except Exception as exc:
        return 0, str(exc)


def _atomic_write_json_0600(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".reality-", suffix=".tmp", dir=str(path.parent))
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        os.write(fd, raw)
        os.close(fd)
        os.replace(tmp, path)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _source_commit(port: int) -> str:
    from http.client import HTTPConnection, HTTPException
    conn = HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        conn.request("GET", "/internal/v1/runtime/source-commit")
        response = conn.getresponse()
        value = response.read(41) if response.status == 200 else b""
        return value.decode("ascii") if re.fullmatch(rb"[0-9a-f]{40}", value) else ""
    except (OSError, EOFError, HTTPException):
        return ""
    finally:
        conn.close()


def check_deploy_parity(repo_root: Path, runtime_root: Path) -> dict[str, Any]:
    issues: list[str] = []
    git = ["git", "-C", str(repo_root), "rev-parse", "--verify", "HEAD"]
    if repo_root == Path("/opt/eva2") and os.geteuid() == 0 and repo_root.is_dir():
        # The updater runs as root, while the repository is owned by the appliance user.
        git = ["runuser", "-u", repo_root.owner(), "--", *git]
    rc, head, _ = _run(git)
    head = head if rc == 0 and re.fullmatch(r"[0-9a-f]{40}", head) else ""
    sync_file = runtime_root / "work" / "model-providers" / "last-synced-commit.txt"
    try:
        synced = sync_file.read_text(encoding="ascii").strip()
    except (UnicodeError, OSError):
        synced = ""
    if not re.fullmatch(r"[0-9a-f]{40}", synced):
        synced = ""
        issues.append("Synchronisatieversie ontbreekt of is ongeldig")
    if not head:
        issues.append("Git HEAD kon niet worden vastgesteld")
    elif synced and head != synced:
        issues.append(f"git HEAD {head} != synced {synced}")
    live = {name: _source_commit(port) for name, port in (("core", 44710), ("wizard", 8765))}
    for name, commit in live.items():
        if not commit:
            issues.append(f"{name} meldt geen geldige opstartversie")
        elif commit != (head or synced):
            issues.append(f"{name} draait {commit[:12]} en wijkt af van de installatie")
    versions = ", ".join(f"{name} {value[:12] or 'onbekend'}"
                         for name, value in (("HEAD", head), ("sync", synced), *live.items()))

    required_units = [
        "eva2-appliance-wizard.service",
        "eva2-local-core.service",
        "eva2-local-worker.service",
    ]
    unit_states: dict[str, str] = {}
    for unit in required_units:
        _, st, _ = _run(["systemctl", "is-active", unit])
        unit_states[unit] = st or "unknown"
        if st != "active":
            issues.append(f"{unit}={st or 'missing'}")

    for retired in ("eva2-local-gateway.service", "eva2-local-telegram.service"):
        _, r_st, _ = _run(["systemctl", "is-active", retired])
        if r_st == "active":
            issues.append(f"retired {retired} nog actief buiten Core")

    _, ps_out, _ = _run(["ps", "-eo", "ppid,args"])
    orphans = [ln for ln in ps_out.splitlines() if "codex app-server" in ln and ln.strip().startswith("1 ")]
    if orphans:
        issues.append(f"orphan_codex_app_server={len(orphans)}")

    return {
        "ok": not issues,
        "label": "Deploy & Services",
        "summary": f"{versions}, {sum(v == 'active' for v in unit_states.values())}/{len(required_units)} kern-units actief",
        "issues": issues,
        "metrics": {"git_head": head, "synced_commit": synced, "running_commits": live, "units": unit_states, "orphan_codex": len(orphans)},
    }


def check_rust_edge_active() -> dict[str, Any]:
    issues: list[str] = []
    bin_path = Path("/usr/local/bin/eva-edge-rs")
    lib_path = Path("/usr/local/lib/eva2/libeva_native_rs.so")
    bin_ok = bin_path.is_file() and os.access(bin_path, os.X_OK)
    lib_ok = lib_path.is_file()
    if not bin_ok:
        issues.append("missing /usr/local/bin/eva-edge-rs")
    if not lib_ok:
        issues.append("missing /usr/local/lib/eva2/libeva_native_rs.so")

    execs: dict[str, str] = {}
    for unit in ("eva2-local-owner.service", "eva2-local-model-lease.service"):
        _, out, _ = _run(["systemctl", "show", "-p", "ExecStart", "--value", unit])
        execs[unit] = out
        if "eva-edge-rs" not in out:
            issues.append(f"{unit} draait geen eva-edge-rs")

    for legacy in ("eva2-local-hindsight-lease.service", "eva2-local-hindsight-starter.service"):
        _, st, _ = _run(["systemctl", "is-active", legacy])
        if st == "active":
            issues.append(f"legacy {legacy} nog actief")

    code, _ = _http_status("http://127.0.0.1:44711/metrics")
    if code != 200:
        issues.append(f"owner-proxy :44711/metrics HTTP {code}")

    return {
        "ok": not issues,
        "label": "Rust Edge & DSP",
        "summary": "eva-edge-rs + .so live actief" if not issues else "; ".join(issues[:2]),
        "issues": issues,
        "metrics": {"bin_present": bin_ok, "lib_present": lib_ok, "metrics_http": code},
    }


def _local_service_pids() -> set[str]:
    """Include child helpers whose command line does not mention Eva."""
    result = set()
    for unit in ("eva2-local-core", "eva2-local-worker", "eva2-appliance-wizard"):
        try:
            path = Path("/sys/fs/cgroup/system.slice") / (unit + ".service") / "cgroup.procs"
            result.update(pid for pid in path.read_text().split() if pid.isdecimal())
        except OSError:
            continue  # Non-systemd installations still use command-line matching.
    return result


def check_resources_idle_budget(max_total_rss_mb: int) -> dict[str, Any]:
    issues: list[str] = []
    _, ps_out, _ = _run(["ps", "-eo", "pid,%cpu,rss,args"])
    service_pids = _local_service_pids()
    rc, listing, _ = _run(LIST_COMPOSE)
    test_groups, test_databases = isolated_groups(listing if rc == 0 else "")
    test_rss_kb = test_count = 0
    eva_rss_kb = 0
    wake_count = stt_count = 0
    stt_cpu = stt_rss_mb = 0.0
    wake_cpu = 0.0
    wake_rss_mb = 0.0
    proc_count = 0
    for line in ps_out.splitlines()[1:]:
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        _pid, cpu_s, rss_s, cmd = parts
        try:
            cpu = float(cpu_s)
            rss_kb = int(rss_s)
        except ValueError:
            continue
        if _pid not in service_pids and isolated_process(_pid, test_groups):
            test_rss_kb += rss_kb
            test_count += 1
            continue
        if _pid not in service_pids and not any(tok in cmd for tok in ("eva.", "eva2", "eva-edge-rs", "hindsight-api", "local-owner.mjs", "/run/eva/provider-fixture.py", "faster_whisper", "vosk")):
            continue
        if "check_live_eva_reality" in cmd or cmd.startswith("postgres:"):
            continue
        eva_rss_kb += rss_kb
        proc_count += 1
        # Only the Rust decoder is a dedicated wake worker. The full speech model
        # can double as fallback, but command lines alone cannot establish that role.
        if re.match(r"(?:\S*/)?eva-edge-rs\s+wake-worker(?:\s|$)", cmd):
            wake_count += 1
            wake_cpu += cpu
            wake_rss_mb += rss_kb / 1024.0
        elif "faster_whisper" in cmd or "vosk-model-small" in cmd:
            stt_count += 1
            stt_cpu += cpu
            stt_rss_mb += rss_kb / 1024.0

    # Add docker postgres container RSS if not already matched by cmdline
    rc, stats, _ = _run(["docker", "stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}}"])
    docker_rss_mb, test_db_mb = postgres_usage(stats if rc == 0 else "", test_databases)
    home_mb = eva_rss_kb / 1024 + docker_rss_mb
    test_mb = test_rss_kb / 1024 + test_db_mb
    total_rss_mb = round(home_mb, 1)
    combined_mb = round(home_mb + test_mb, 1)
    separate = f", plus {test_mb:.1f} MB Compose-proeven" if test_count or test_db_mb else ""
    wake_rss_mb = round(wake_rss_mb, 1)
    wake_cpu = round(wake_cpu, 1)

    wake_summary = f"wake {wake_cpu}% CPU / {wake_rss_mb} MB" if wake_count else "geen aparte wake-worker actief"
    speech_summary = f"STT {stt_cpu:.1f}% CPU / {stt_rss_mb:.1f} MB" if stt_count else "geen STT-worker actief"
    if total_rss_mb > float(max_total_rss_mb):
        issues.append(f"totaal RAM {total_rss_mb} MB > plafond {max_total_rss_mb} MB")
    if wake_cpu > 8.0 or wake_rss_mb > 120.0:
        issues.append(f"wake-worker te zwaar ({wake_cpu}% CPU, {wake_rss_mb} MB RAM)")

    return {
        "ok": not issues,
        "label": "RAM & Idle CPU",
        "summary": f"{total_rss_mb} MB RAM ({proc_count} proc), {wake_summary}, {speech_summary}{separate}",
        "issues": issues,
        "metrics": {
            "total_rss_mb": total_rss_mb,
            "max_total_rss_mb": max_total_rss_mb,
            "process_count": proc_count,
            "compose_test_process_count": test_count,
            "compose_test_rss_mb": round(test_rss_kb / 1024, 1),
            "compose_test_database_mb": round(test_db_mb, 1),
            "compose_test_total_mb": round(test_mb, 1),
            "rss_including_test_processes_mb": combined_mb,
            "wake_process_count": wake_count,
            "stt_process_count": stt_count,
            "stt_cpu_pct": round(stt_cpu, 1),
            "stt_rss_mb": round(stt_rss_mb, 1),
            "wake_cpu_pct": wake_cpu,
            "wake_rss_mb": wake_rss_mb,
        },
    }


def check_voice_and_transport(repo_root: Path) -> dict[str, Any]:
    issues: list[str] = []
    endpoints = {
        "wizard_http_8765": _http_status("http://127.0.0.1:8765/pair")[0] == 200,
        "wizard_tls_8766": _tcp_open("127.0.0.1", 8766, tls=True)[0],
        "core_44710": _tcp_open("127.0.0.1", 44710)[0],
        "wyoming_10310": _tcp_open("127.0.0.1", 10310)[0],
    }
    for name, ok in endpoints.items():
        if not ok:
            issues.append(f"{name} onbereikbaar")

    # Guard against the exact #66 codex_v3 silence bugs in live deployed code
    wall_p = repo_root / "src" / "eva" / "adapters" / "api" / "wall_dashboard_html.py"
    rt_p = repo_root / "src" / "eva" / "operations" / "appliance_realtime_voice.py"
    if wall_p.is_file():
        wall_txt = wall_p.read_text(encoding="utf-8", errors="replace")
        if "if (wallLiveSession === sess && dc.readyState === 'open' && !sess.ready)" in wall_txt:
            issues.append("wall_dashboard_html.py heeft nog 900ms premature-fire codex_v3 race (#66)")
    if rt_p.is_file():
        rt_txt = rt_p.read_text(encoding="utf-8", errors="replace")
        if "_STANDBY_MAX_IDLE_SECONDS = 180.0" in rt_txt:
            issues.append("RealtimeVoiceHub._STANDBY_MAX_IDLE_SECONDS te kort (180s -> koude spawn #66)")

    return {
        "ok": not issues,
        "label": "Spraak & Transport",
        "summary": "Alle poorten open & codex_v3 race vrij" if not issues else "; ".join(issues[:2]),
        "issues": issues,
        "metrics": {"endpoints": endpoints},
    }


def _motion_filter_works(repo_root: Path) -> bool:
    """Probe the deployed decision path in isolation, without a model, bus or actuator."""
    src = repo_root / "src"
    interpreter = sys.executable
    if repo_root.resolve() == Path("/opt/eva2"):
        rc, unit, _ = _run(["systemctl", "show", "-p", "ExecStart", "--value", "eva2-local-core.service"])
        path = re.search(r"path=(/[^ ;]+/bin/python[0-9.]*) ", unit)
        if rc == 0 and path:
            interpreter = path.group(1)
    probe = """
from datetime import UTC, datetime
from pathlib import Path
import sys

src = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(src))
from eva.application import free_will
from eva.application.sensory import SensoryEvent

if not Path(free_will.__file__).resolve().is_relative_to(src):
    raise SystemExit(1)

def decide(entity, device):
    payload = dict(entity_id=entity, device_class=device, old_state="off", new_state="on")
    event = SensoryEvent("home_assistant", "diagnostic", "state_changed", datetime.now(UTC), payload)
    return free_will._bounded_routine_decision(event)

motion = decide("binary_sensor.motion", "motion")
if not (motion.disposition == "silence" and motion.usage is None
        and decide("binary_sensor.motion", "safety") is None
        and decide("binary_sensor.smoke_motion", "motion") is None):
    raise SystemExit(1)
print("motion-filter-ok")
"""
    rc, out, _ = _run([interpreter, "-IB", "-c", probe, str(src)])
    return rc == 0 and out == "motion-filter-ok"


def _route_flags(config):
    def present(key):
        path = Path(config.get(key, "").strip())
        try:
            return path.is_file() and path.stat().st_size > 0
        except (ValueError, OSError):
            return False

    work = config.get("EVA_DELEGATED_WORK_ENABLED", "false").strip().lower()
    flag = config.get("EVA_DELEGATED_RESULT_DELIVERY_ENABLED")
    state = flag.strip().lower() if flag is not None else "unset"
    return {
        "work_enabled": work == "true",
        "token_present": present("EVA_TELEGRAM_BOT_TOKEN_FILE"),
        "bindings_present": present("EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE"),
        "delivery_setting": state if state in {"true", "false"} or flag is None else "invalid",
    }


def _installed_configuration(config, issues, metrics):
    profiles = {}
    active = None
    mismatched = []
    for role in ("core", "worker"):
        try:
            profiles[role], env = systemd_profile(role)
        except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError):
            issues.append(f"{role} actief werkprofiel niet controleerbaar")
            continue
        if profiles[role].get("initiative_profile_mismatch"):
            mismatched.append(role)
        if role == "core":
            active = env
            metrics["active_route"] = _route_flags(env)
            fields = ("EVA_DELEGATED_WORK_ENABLED", "EVA_DELEGATED_RESULT_DELIVERY_ENABLED",
                      "EVA_TELEGRAM_BOT_TOKEN_FILE", "EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE",
                      "EVA_INITIATIVE_MANDATE_FILE", "EVA_MCP_AUTONOMY_MANDATE_FILE")
            if any(config.get(key) != env.get(key) for key in fields):
                issues.append("Actieve Core-instellingen voor aflevering of mandaat wijken af van runtime.env")
    metrics["initiative_profile_mismatch_roles"] = mismatched
    if mismatched:
        issues.append("Digitaal werkprofiel wijkt af van initiatiefmandaat (" + ", ".join(mismatched) + ")")
    if len(profiles) == 2:
        differences = profile_differences(profiles["core"], profiles["worker"])
        metrics["mismatched_profiles"] = differences
        if any(name != "initiative_worker_profile" for name in differences):
            issues.append("Werkprofielen van Core en werker verschillen")
    return config if active is None else active


def check_proactive_and_tokens(repo_root: Path, runtime_root: Path) -> dict[str, Any]:
    issues: list[str] = []
    config = _parse_env_file(runtime_root / "runtime.env")
    metrics = {"configured_route": _route_flags(config), "active_route": None}
    installed = repo_root == Path("/opt/eva2") and runtime_root == Path("/var/lib/eva2-local")
    env_map = _installed_configuration(config, issues, metrics) if installed else config
    flags = _route_flags(env_map)
    has_telegram_route = flags["token_present"] and flags["bindings_present"]
    delivery = flags["delivery_setting"]
    if delivery == "invalid":
        issues.append("EVA_DELEGATED_RESULT_DELIVERY_ENABLED ongeldig")
    elif has_telegram_route and flags["work_enabled"] and delivery != "true":
        cause = "expliciet uit" if delivery == "false" else "ontbreekt, standaard uit"
        issues.append(f"EVA_DELEGATED_RESULT_DELIVERY_ENABLED {cause} bij aanwezige Telegram-bestanden (#67)")
    elif delivery == "true" and not (has_telegram_route and flags["work_enabled"]):
        issues.append("Resultaataflevering aan zonder gedelegeerd werk of Telegram-bestanden (Core boot crash)")
    elif flags["token_present"] != flags["bindings_present"]:
        issues.append("Telegram-bestanden onvolledig")

    configured = env_map.get("EVA_INITIATIVE_MANDATE_FILE") or ""
    base = env_map.get("EVA_MCP_AUTONOMY_MANDATE_FILE")
    mandate_p = Path(configured) if configured else (
        Path(base).with_name("initiative-mandate.json") if base else runtime_root / "private" / "initiative-mandate.json")
    tg_contact_enabled = False
    if mandate_p.is_file():
        try:
            m = json.loads(mandate_p.read_text(encoding="utf-8"))
            pc = m.get("private_contact") if isinstance(m, dict) else None
            tg_contact_enabled = bool(isinstance(pc, dict) and pc.get("enabled") and pc.get("channel") == "telegram")
            if not bool(m.get("enabled") if isinstance(m, dict) else False):
                issues.append("initiative-mandate.json staat uit (#67)")
            elif has_telegram_route and not tg_contact_enabled:
                issues.append("initiative-mandate.json private_contact telegram staat uit (#67)")
        except (OSError, ValueError):
            issues.append("initiative-mandate.json onleesbaar")
    else:
        issues.append("initiative-mandate.json ontbreekt")

    pc_p = repo_root / "src" / "eva" / "adapters" / "model" / "pydantic_conversation.py"
    if pc_p.is_file() and "event.source_event_id.encode()).hexdigest()[:32]" in pc_p.read_text(encoding="utf-8", errors="replace"):
        issues.append("evaluate_sensory_event hasht unieke source_event_id in prompt_cache_key (#67)")

    if not _motion_filter_works(repo_root):
        issues.append("Bewegingsfilter ontbreekt, faalt of onderdrukt een veiligheidsmelding (#67)")

    will_1h_count: int | None = None
    will_1h_tokens: int | None = None
    will_1h_usage_incomplete: int | None = None
    rc, out, error = _run([
        "docker", "exec", "eva2-local-postgres", "psql", "-X", "-U", "postgres", "-d", "eva2", "-tAc", USAGE_SQL,
    ])
    sample = re.fullmatch(r"([0-9]+)\|([0-9]+)\|([0-9]+)", out.strip()) if rc == 0 and not error else None
    if sample is None:
        issues.append("Tokenmeting proactieve beslissingen niet beschikbaar (#67)")
    else:
        will_1h_count, will_1h_tokens, will_1h_usage_incomplete = (
            int(sample[1]), int(sample[2]), int(sample[3])
        )
        if will_1h_usage_incomplete:
            issues.append(f"{will_1h_usage_incomplete} proactieve gebruiksmeting(en) onvolledig (#67)")
        if will_1h_tokens > 30_000:
            issues.append(f"Proactieve beslissingen verbruiken {will_1h_tokens:,} inputtokens/uur (#67)")

    tg_summary = "Telegram-bestanden aanwezig" if has_telegram_route else "geen volledige Telegram-route"
    tg_summary += ", resultaataflevering " + ("aan" if delivery == "true" else "uit")
    return {
        "ok": not issues,
        "label": "Huis & Telegram",
        "summary": (
            f"Proactief 1u: {will_1h_count} registraties / {will_1h_tokens:,} inputtokens, {tg_summary}"
            if will_1h_tokens is not None and not issues
            else (tg_summary if not issues else "; ".join(issues[:2]))
        ),
        "issues": issues,
        "metrics": {
            **metrics,
            "delegated_result_delivery_enabled": delivery == "true",
            "will_1h_count": will_1h_count,
            "will_1h_tokens": will_1h_tokens,
            "will_1h_usage_incomplete": will_1h_usage_incomplete,
            "has_telegram_route": has_telegram_route,
            "telegram_private_contact_enabled": tg_contact_enabled,
        },
    }


def _recent_core_failure_events() -> int | None:
    """Count readable Core failure records; no journal evidence is not a clean run."""
    rc, output, error = _run(
        ["journalctl", "-u", "eva2-local-core.service", "--since", "15 minutes ago",
         "--no-pager", "--output=json"]
    )
    if rc != 0 or error or not output:
        return None
    return _count_core_failures(output)


def _count_core_failures(output: str) -> int | None:
    """Count failures in `journalctl --output=json`; `None` when entries are unreadable."""
    failures = 0
    for line in output.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            return None
        message = entry.get("MESSAGE") if isinstance(entry, dict) else None
        if isinstance(entry, dict) and "MESSAGE" in entry and message is None:
            continue  # empty stdout line (e.g. at service stop): no failure evidence, not unreadable
        if isinstance(message, list) and all(isinstance(b, int) and 0 <= b < 256 for b in message):
            message = bytes(message).decode("utf-8", errors="replace")  # journald binary-safe encoding
        if not isinstance(message, str):
            return None
        text = re.sub(r"^(?:WARNING|ERROR|CRITICAL):eva[\w.]*:", "", message)
        if re.match(r"^conversation_model_failure \{", text) or re.match(
            r"^(?:pydantic_ai\.exceptions\.)?UnexpectedModelBehavior:", text
        ):
            failures += 1
        elif text.startswith("{"):
            try:
                event = json.loads(text)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("event") in (
                "conversation_http_failure", "conversation_stream_failure"
            ):
                failures += 1
    return failures


def check_brain_and_persona(repo_root: Path, runtime_root: Path) -> dict[str, Any]:
    issues: list[str] = []
    char_p = runtime_root / "work" / "model-providers" / "eva-character-live.json"
    if not char_p.is_file():
        issues.append("eva-character-live.json ontbreekt")

    cam_p = repo_root / "src" / "eva" / "bootstrap" / "camera_photo_runtime.py"
    if cam_p.is_file() and "IJZEREN DOORTASTENDHEIDS-WET" in cam_p.read_text(encoding="utf-8", errors="replace"):
        issues.append("IJZEREN DOORTASTENDHEIDS-WET (1.252 tok) drukt persoonlijkheid weg (#73)")

    failures = _recent_core_failure_events()
    if failures is None:
        issues.append("Core-journal van laatste 15m ontbreekt of is niet leesbaar; status onbekend (#73)")
    elif failures:
        issues.append(f"eva2-local-core logde {failures} gespreksfout(en) in laatste 15m (#73)")

    return {
        "ok": not issues,
        "label": "Brein & Persoonlijkheid",
        "summary": "Karakter actief & 0 gespreksfouten in leesbaar Core-journal" if not issues else "; ".join(issues[:2]),
        "issues": issues,
        "metrics": {"character_live": char_p.is_file(), "core_failure_events_15m": failures},
    }


def run_all_checks(
    *,
    repo_root: Path,
    runtime_root: Path,
    max_total_rss_mb: int = 2600,
) -> dict[str, Any]:
    t0 = time.monotonic()
    gates = {
        "deploy_parity": check_deploy_parity(repo_root, runtime_root),
        "rust_edge_active": check_rust_edge_active(),
        "resources_idle_budget": check_resources_idle_budget(max_total_rss_mb),
        "voice_and_transport": check_voice_and_transport(repo_root),
        "proactive_and_tokens": check_proactive_and_tokens(repo_root, runtime_root),
        "brain_and_persona": check_brain_and_persona(repo_root, runtime_root),
    }
    passed = sum(1 for g in gates.values() if g["ok"])
    total = len(gates)
    return {
        "contract": CONTRACT,
        "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "all_ok": passed == total,
        "passed_count": passed,
        "total_count": total,
        "gates": gates,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Zero-mock live reality check on installed Eva2.")
    parser.add_argument("--repo-root", type=Path, default=Path("/opt/eva2"))
    parser.add_argument("--runtime-root", type=Path, default=Path("/var/lib/eva2-local"))
    parser.add_argument("--max-total-rss-mb", type=int, default=2600)
    parser.add_argument(
        "--json-out",
        type=Path,
        default=Path("/var/lib/eva2-local/work/model-providers/live-reality-check.json"),
    )
    parser.add_argument("--warn-only", action="store_true", help="Exit 0 after printing red gates loudly.")
    args = parser.parse_args(argv)

    report = run_all_checks(
        repo_root=args.repo_root,
        runtime_root=args.runtime_root,
        max_total_rss_mb=args.max_total_rss_mb,
    )
    try:
        if args.json_out and args.json_out.parent.is_dir():
            _atomic_write_json_0600(args.json_out, report)
    except OSError as exc:
        print(f"WARN: kon {args.json_out} niet opslaan: {exc}", file=sys.stderr)

    print(
        f"=== Eva2 Live Reality Check ({report['passed_count']}/{report['total_count']} GROEN, {report['duration_ms']} ms) ==="
    )
    for key, gate in report["gates"].items():
        icon = "GROEN" if gate["ok"] else "ROOD "
        print(f"  [{icon}] {gate['label']:24s} | {gate['summary']}")
        for iss in gate["issues"]:
            print(f"           -> {iss}")

    if report["all_ok"] or args.warn_only:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
