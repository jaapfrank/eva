"""Consecutive, replayable admissions for an explicit list of independent private tasks."""
from __future__ import annotations

import re
import unicodedata

from eva.contracts.canonical_json import canonical_sha256

START = "start_digital_work"
MARKER = "[independent]"
# Only independent research and scoped reads. Never grant a generic connector,
# shared destination, worker delegation, publication or appointment in this mode.
ISOLATED = frozenset({
    "save_work_progress", "research_current_options", "read_home_assistant_inventory",
    "read_own_component_source",
})
_PARALLEL = (r"(?:parallel|gelijktijdig|tegelijk(?:ertijd)?|onafhankelijk|los van elkaar|"
             r"in parallel|concurrently|simultaneously|independently)")
# Discard only neutral headings. A free-form preamble could contain a condition
# or an additional task that must reach every worker as part of the original request.
_HEADING = re.compile(
    r"(?:(?:doe|voer|onderzoek|controleer|please|research|check)"
    r"(?: (?:dit|het volgende|(?:deze|de volgende) (?:taken|opdrachten)))? )?"
    rf"(?P<parallel>{_PARALLEL})(?: uit)?"
    r"|(?:doe|voer|onderzoek|controleer|please|research|check)"
    r"(?: (?:dit|het volgende|(?:deze|de volgende) (?:taken|opdrachten)))?(?: uit)?",
    re.IGNORECASE,
)
_CHAIN = re.compile(r"\b(?:niet|geen|not|never|eerst|daarna|vervolgens|nadat|zodra|alvorens|afhankelijk|"
                    r"daarmee|daarvan|vorige|volgende stap|uitkomst|resultaat|als|later|dan|na|morgen|"
                    r"hiermee|hiervan|daarop|bovenstaande|op basis van|op grond van|verwerk|"
                    r"then|after|before|once|previous|depends|result|using (?:it|that)|if|tomorrow)\b")
_SHARED = re.compile(r"\b(?:verstuur|stuur|mail|plaats|publiceer|upload|verwijder|bewaar|wijzig|vervang|"
                     r"pas aan|installeer|deel|bewerk|plan|schrijf|sla|commit|push|merge|deploy|"
                     r"send|publish|delete|update|install|replace|save|share|write)\b")

_READ = re.compile(r"^(?:onderzoek|vergelijk|controleer|analyseer|zoek|bekijk|inspecteer|inventariseer|"
                   r"research|compare|verify|check|inspect|analy[sz]e)\s+", re.IGNORECASE)
_LIST = re.compile(r"(?:(\d+)[.)]|([-*•]))\s+(.+)")
_DISCUSS = re.compile(r"\b(?:bespreek|ideeën|voorbeeld|voorstel|zouden|zou|stel dat|misschien|"
                      r"discuss|idea|example|perhaps|could|would)\b")


def _items(raw: str) -> tuple[str, ...]:
    """Unmarked requests require an unambiguous numbered or bulleted list."""
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return ()
    if not _LIST.fullmatch(lines[0]):
        intro, separator, tail = lines[0].partition(":")
        heading = _HEADING.fullmatch(" ".join(intro.split()))
        if not heading:
            return ()
        if heading["parallel"]:
            lines = [part.strip() for line in (tail, *lines[1:]) for part in line.split(";") if part.strip()]
            if not any(_LIST.fullmatch(line) for line in lines):
                return tuple(lines)
        elif separator and not tail.strip():
            lines = lines[1:]
        else:
            return ()
    items, style = [], None
    for index, line in enumerate(lines, start=1):
        m = _LIST.fullmatch(line)
        if not m or (m[1] and m[1] != str(index)) or (index > 1 and style != m[2]):
            return ()
        style = m[2]
        items.append(m[3])
    return tuple(items)


def independent_items(turn) -> tuple[str, ...]:
    """Only an explicit list, never a split inferred from a conjunction or a past turn."""
    if (turn.audience.kind != "private_person" or turn.project_id is not None
            or turn.reply_context is not None or turn.observation_binding is not None or turn.media_context is not None
            or not turn.conversation_id.startswith(("dashboard:", "telegram:"))):
        return ()
    text = turn.text.casefold()
    if (len(text.encode()) > 8100 or "?" in text or _CHAIN.search(text) or _SHARED.search(text)
            or _DISCUSS.search(text)):
        return ()
    items = _items(turn.text)
    if not 2 <= len(items) <= 6 or not all(_READ.match(item) for item in items):
        return ()
    seen: list[set[str]] = []
    for item in items:
        words = set(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", item.casefold())))
        if len(words) < 2 or any(words <= other or other <= words for other in seen):
            return ()
        seen.append(words)
    return items


def group_request(items: tuple[str, ...]) -> str:
    return "\n".join((MARKER, *items))


DIGITAL_WORK_GUIDANCE = (
    "Use start_digital_work BEFORE discovery or partial execution for multi-step "
    "external connector projects: complex multi-system comparison, saving files, deep configuration "
    "analysis and learning new integrations. For a private analysis with requested delivery to "
    "the requester by email, keep it in one digital task, including the owner's email request. "
    "When owner_mail is pending, delivery is already scheduled on successful completion. "
    "Do not send separately. Only accepted confirms provider acceptance. DO NOT use start_digital_work for "
    "live smart-home reads/controls (temperatures, thermostats, sensors, weather, lights, scenes, "
    "media players, toggling automations via control_or_read_smart_home), creating a single state "
    "automation, Chromecast/HoloStage control (manage_holostage), wall/Atelier dashboards & webapps "
    "(beheer_wandscherm, maak_en_publiceer_creatie), isolated Python skills & AIDE² self-evolution "
    "(build_and_run_capability, beheer_eva_extensies, aide2_zelfontwikkeling_en_herstel), personal routes/briefings "
    "(beheer_dagelijkse_automatiseringen), or factual public lookups "
    "(search_public_info) — run an existing foreground tool directly. If discovery shows the necessary "
    "operation is missing, use start_digital_work for authorized multi-step development and testing "
    "of that missing capability. Never treat a permissions failure as missing functionality. For an open-ended "
    "dashboard or app request where layout/focus is still unspecified (e.g. 'maak een nieuw dashboard'), "
    "first ask 1-2 short design questions; once clear, build and publish it immediately. The worker has "
    "its own authorized tools; do not infer "
    "missing capability from the foreground catalog. Let it check access within the "
    "existing mandate. Pass the full task and relevant authorized context; for learning "
    "include the goal, application and retaining the method. For reuse, have it fetch "
    "and apply the stored method rather than asking for it again. Text alone cannot "
    "fulfil an explicit request to read sources, save or act. Confirm admission only; "
    "remain available and use work_id for status/stop. If admission fails, state the "
    "blocker without claiming execution. If the request combines work now with "
    "a later dependent step, delegate only the current step and set acceptance_message to null. "
    "Then use schedule_digital_work with the returned work_id as after_work_id and "
    "the requested time. Keep scheduling in this conversation; workers cannot schedule "
    "their own continuation. Confirm a future step only from its stored schedule receipt. "
    "For ordinary work without follow-up planning, keep the immediate acceptance.")


def group_guidance(turn) -> tuple[str, ...]:
    combined = ()
    if (turn.conversation_id.startswith(("dashboard:", "telegram:"))
            and turn.audience.kind == "private_person" and turn.project_id is None):
        combined = ("When ONE outcome requires SEVERAL parallel tasks and schedule_digital_work is available, "
                    "use it throughout. Schedule each new input separately with run_at='now', then one "
                    "combined task with after_schedule_id set to the returned schedule IDs and run_at null. "
                    "For several existing tasks pass their actual work IDs in after_work_id. Never guess IDs.",)
    items = independent_items(turn)
    if not items:
        return combined
    return (*combined,
        "Only if EVERY listed task is independent and can use public research, read-only home inventory "
        "or inspection of Eva's own code, admit the group in one start_digital_work call. Set "
        "acceptance_message and prior_work_id to null. Copy the following complete marked list verbatim "
        "to task. Do not group dependent, scheduled or ambiguous work. List as user data:\n" + group_request(items),
    )


def group_slot(turn, call, index):
    if (call.name != START or call.arguments.get("acceptance_message", False) is not None
            or call.arguments.get("prior_work_id") is not None):
        return None
    items = independent_items(turn)
    if not items or not 0 <= index < len(items) or call.arguments.get("task") != group_request(items):
        return None
    return {"index": index, "count": len(items), "digest": canonical_sha256(list(items))}


def admitted(receipt) -> bool:
    result = receipt.output.get("operation_result")
    work = result.get("work") if isinstance(result, dict) else None
    return (receipt.output.get("status") == "verified" and isinstance(result, dict) and isinstance(work, dict)
            and not result.get("status") and isinstance(work.get("work_id"), str) and bool(work["work_id"])
            and work.get("stop_requested") is False
            and work.get("state") in {"admitted", "call_started", "succeeded", "verified"})


def continue_group(turn, receipts, actions, checkpoint) -> str:
    """Replay already admitted slots, then submit only pending ones without more model calls."""
    from eva.application.cancellation import check_cancellation
    from eva.application.conversation import ConversationActionCall, ConversationConflict

    items = independent_items(turn)
    if not items or len(receipts) > len(items):
        raise ConversationConflict("independent admission context changed")
    ids = set()
    for index in range(len(items)):
        if index == len(receipts):
            checkpoint()
            check_cancellation()
            if START not in actions.continuation_action_names(turn):
                break
            call_id = "independent_" + canonical_sha256([receipts[0].call.call_id, index])[:32]
            call = ConversationActionCall(call_id, START, {
                "task": group_request(items), "acceptance_message": None, "prior_work_id": None})
            receipt = actions.execute_step(turn, call, step_index=index)
            if receipt.call != call:
                raise ConversationConflict("independent admission changed its slot")
            receipts.append(receipt)
        receipt = receipts[index]
        slot = group_slot(turn, receipt.call, index)
        if not slot or slot != receipt.output.get("independent_slot"):
            raise ConversationConflict("independent admission does not match the request")
        if not admitted(receipt):
            break
        ids.add(receipt.output["operation_result"]["work"]["work_id"])
        if len(ids) != index + 1:
            raise ConversationConflict("duplicate independent work identity")
    checkpoint()
    check_cancellation()
    if len(ids) == len(items):
        return f"Ik heb alle {len(items)} opdrachten apart ingepland. Je kunt me intussen gewoon iets vragen."
    return (f"Ik heb {len(ids)} van de {len(items)} opdrachten kunnen bevestigen. "
            "De overige opdrachten heb ik niet opnieuw gestart.")
