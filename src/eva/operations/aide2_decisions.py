"""Persist the closed AIDE² decision program. No payloads, free text or tool arguments."""
from __future__ import annotations

from datetime import datetime, UTC, timedelta
import logging

from eva.application.outcome_learning import empty, evolve, valid, receipt_failures, revisit
from eva.contracts.canonical_json import canonical_sha256
from eva.data_paths import core_model_provider_dir
from eva.operations.mcp_plugins.common import private_file_lock, read_private_json, write_private_json

_LOG = logging.getLogger(__name__)
_FILE = "aide2-decisions-v1.json"
_COUNTERS = ("observations", "rejected", "incomplete", "corrections", "clarifications", "rules", "before", "after", "cases", "uses")


def scope_key(tenant, installation, principal):
    # Separate evidence with a confirmed private retention record from older sender-only trials.
    return canonical_sha256(["private-retained/v1", tenant, installation, principal])


def _load(directory):
    path = directory / _FILE
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 8192:
        return {}
    doc = read_private_json(path, {})
    if not isinstance(doc, dict):
        return {}
    digest = doc.pop("sha256", None)
    if not valid(doc.get("program")) or digest != canonical_sha256(doc):
        return {}
    return doc


def _save(directory, doc):
    write_private_json(directory / _FILE, {**doc, "sha256": canonical_sha256(doc)})


def owner_report(directory):
    doc = _load(directory)
    if not doc:
        return {}
    report = doc["report"]
    return {"checked_at": report["checked_at"], **{k: report[k] for k in _COUNTERS}}


def update(engine, directory, scopes, cases, corrections, now):
    if not scopes:
        raise ValueError("private decision scope required")
    with private_file_lock(directory / (_FILE + ".workflow")):
        old = _load(directory)
        if old.get("scopes") != sorted(scopes):
            old = {}
        reference = old.get("program", empty())
        program, before, after = evolve(cases, reference)
        counts = dict(observations=sum(c.kind == "service" for c in cases),
                      rejected=sum(c.kind == "service" and c.negative for c in cases),
                      incomplete=sum(c.kind == "work" and c.negative for c in cases),
                      clarifications=sum(c.kind == "clarification" for c in cases),
                      corrections=corrections, cases=len(cases), before=before, after=after,
                      rules=len(program["fields"]) + len(program["pressure"]))
        # A second pass on unchanged evidence should not erase the last comparison.
        suite = canonical_sha256([[c.kind, c.negative, list(c.fields), c.calls, c.limit] for c in cases])
        if after == before and old.get("suite") == suite and old.get("program") == program:
            counts["before"] = old["report"]["before"]
        report = {**counts, "uses": old.get("report", {}).get("uses", 0), "checked_at": now.isoformat()}
        doc = {"program": program, "suite": suite, "report": report, "scopes": sorted(scopes)}
        if after > before:
            engine.record_aide2_node(tree_id="core_outcome_decisions", target_kind="core_policy",
                goal="Herken mislukte dienstresultaten en dreigend onvoltooid werk", stage="improve",
                hypothesis="Verbeter de beslissing op herhaalde uitkomsten zonder verlies op eerdere controles",
                passed=True, score=after / len(cases), candidate_sha256=canonical_sha256(program),
                metrics={**counts, "evidence_sha256": suite})
        _save(directory, doc)
        if _load(directory) != doc:
            raise RuntimeError("decision policy readback failed")
        return report


def _active(turn):
    if (turn.audience.kind != "private_person" or turn.audience.principal_id != turn.principal_id
            or turn.project_id is not None or turn.observation_binding is not None):
        return None
    directory = core_model_provider_dir()
    doc = _load(directory)
    scope = scope_key(turn.tenant_id, turn.installation_id, turn.principal_id)
    if scope not in doc.get("scopes", []):
        return None
    age = datetime.now(UTC) - datetime.fromisoformat(doc["report"]["checked_at"])
    if not timedelta(0) <= age < timedelta(minutes=30):
        return None
    return directory, doc


def _count(directory, expected):
    try:
        with private_file_lock(directory / (_FILE + ".workflow")):
            doc = _load(directory)
            if doc and doc["scopes"] == expected["scopes"] and doc["program"] == expected["program"]:
                doc["report"]["uses"] += 1
                _save(directory, doc)
    except Exception as error:
        _LOG.warning("AIDE2 decision counter unavailable type=%s", type(error).__name__)


def decision_for(turn, receipt, recent=(), *, calls=None, limit=None):
    """Apply only typed, tested decisions inside the already authorized model turn."""
    try:
        fields = receipt_failures(receipt)
        recheck = revisit(turn, recent) if receipt is None and calls is None else None
        if not fields and calls is None and not recheck:
            return (), None
        active = _active(turn)
        if active is None:
            return (), None
        directory, doc = active
        program = doc["program"]
        advice = []
        if recheck in program["fields"]:
            advice.append("Herlees de vorige vraag en jouw antwoord. Bepaal precies wat nu wordt verduidelijkt, "
                          "behoud de rest van het doel en controleer de betwiste aanname bij de bron. "
                          "Een herformulering is geen nieuwe toestemming. Herhaal geen uitgevoerde handeling.")
        if set(fields).intersection(program["fields"]):
            advice.append("Dienstfout vastgesteld na technisch geslaagde overdracht. Het gevraagde resultaat "
                          "ontbreekt. Gebruik een andere toegestane bron of herstel de invoer. Controleer een "
                          "mogelijke wijziging eerst alleen-lezen. Herhaal geen onzekere actie. Bij ontbrekende "
                          "toegang gebruik je de bestaande koppelroute. Geef geen succesmelding zonder bewijs.")
        if any(limit == ceiling and type(calls) is int and calls >= threshold
               for ceiling, threshold in program["pressure"]):
            advice.append("Verhoogd risico op onvoltooid werk. Rond de vereiste controle en oplevering eerst af. "
                          "Sla concreet resultaat en open stappen nu op. Stop optioneel verkennen. Laat verplichte "
                          "stappen staan en benut een andere toegestane bron bij een blokkade.")
        return tuple(advice), (lambda: _count(directory, doc)) if advice else None
    except Exception as error:
        _LOG.warning("AIDE2 decision unavailable type=%s", type(error).__name__)
        return (), None
