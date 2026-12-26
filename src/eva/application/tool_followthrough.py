"""Reconsider an unsupported access denial or a premature answer after tool discovery."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace

from eva.application.action_claims import CHANGE_LEADS, PROMISE_LEADS, change_claim, commitment
from eva.application.background_execution import background_execution_namespace
from eva.application.conversation import ConversationActionReceipt, ConversationModelResult, MEMORY_SEARCH_ACTION
from eva.application.tool_discovery import (
    DISCOVERY_GUIDANCE,
    INVENTORY_MARKER,
    catalog_receipt,
    discovery_only,
    inventory_answer,
    missing_tool_guidance,
)

if TYPE_CHECKING:
    from eva.application.skill_evidence import SkillGap

# This detects a draft about Eva's own access. It never interprets a user
# command, selects an effect or grants access to a service.
_DENIAL = re.compile(
    r"^(?:(?:sorry|helaas|nee)[,!. ]+)?(?:ik heb (?:hier |nu |nog |zelf |momenteel )*geen "
    r"(?:directe? |passende |geschikte )?(?:toegang|koppeling|tool|verbinding|vaardigheid|hulpmiddel)|"
    r"(?:(?:dat|dit) kan ik|ik kan (?:dit|dat)) (?:hier |nog |zelf |nu )*niet(?=[.!]|$| (?:uitvoeren|berekenen|maken)\b)|"
    r"ik kan (?:hier |nu |zelf |momenteel )*niet (?:bij|inloggen|verbinden|zien|uitlezen|ophalen)|"
    r"ik kan (?:[^?.!\n]{1,90} )?(?:niet|geen) (?:[^?.!\n]{1,80} )?"
    r"(?:openen|bereiken|ophalen|uitlezen|raadplegen|bekijken|inzien|uitvoeren|berekenen|bedienen|afspelen|tonen|maken)|"
    r"(?:ik mag (?:[^.!?\n]{1,90} )?|(?:dit|dat) mag ik (?:hier |nu )*)niet "
    r"(?:zeggen|vertellen|delen|tonen|voorlezen|laten zien|ophalen|inzien|bekijken|raadplegen|uitlezen)|"
    r"ik kan (?:er|daar|hier) (?:nu |even |zelf |momenteel )*niet bij|"
    r"i (?:do not|don['’]t) have (?:direct )?access|i (?:cannot|can['’]t) access)\b", re.IGNORECASE)
_EXPLAIN = re.compile(
    r"\b(?:alleen (?:maar )?(?:uitleg(?:gen)?|beschrijven|vertellen|een voorbeeld)|"
    r"(?:nog )?(?:niets|niks) (?:uitvoeren|aanpassen|doen|opstarten|starten|koppelen|wijzigen)|"
    r"(?:nog |nu )?niet (?:uitvoeren|starten|opstarten|koppelen|beginnen)|"
    r"zonder (?:iets )?(?:uit te voeren|te starten|te wijzigen)|"
    r"just explain|do (?:nothing|not (?:start|run|execute)))\b", re.IGNORECASE)
_QUESTION = re.compile(r"(?:welk[e]?|waar(?:mee|voor|van|op|in)?|wie|wat|wanneer|hoeveel|"
                       r"which|what|whose|when)\s+[^!?\n.;,]{1,214}\?", re.IGNORECASE)
_LEADS = ("ik mag ", "dat mag ik ", "dit mag ik ", "ik kan ", "ik heb ", "dat kan ik ", "dit kan ik ", "sorry", "helaas", "nee", "i can", "i don", "i do ")


_ADMIT = frozenset({"start_delegated_work", "start_background_research", "start_digital_work",
                    "schedule_digital_work", "schedule_work_resume", "resume_delegated_work"})
_READS = frozenset({"search_public_info", "read_recent_activity", "list_delegated_work",
                    "list_scheduled_work", "search_delegated_work", "get_delegated_work", "get_related_work"})


def _rejected_admission(completed):
    if completed is None or completed.call.name not in _ADMIT:
        return False
    result = completed.output.get("operation_result")
    return (completed.output.get("action_admitted") is False
            or completed.output.get("status") == "invalid_input"
            or isinstance(result, dict) and result.get("status") in ("not_found", "not_resumable"))


def _possible_change(row: ConversationActionReceipt) -> bool:
    from eva.application.outcome_learning import receipt_failures
    data = row.output
    return (data.get("verification_conflict") is True or data.get("operation_kind") in ("invoke", "write")
            and (data.get("status") != "verified" or data.get("external_state_verified") is False
                 or bool(receipt_failures(row))))


def _only_reads(completed, receipts):
    """Only explicit host evidence. Never re-open a decision after a possible effect."""
    from eva.application.outcome_learning import receipt_failures
    if completed is None:
        return not receipts
    if completed.call.name != MEMORY_SEARCH_ACTION and (not receipts or completed is not receipts[-1]):
        return False
    for row in receipts:
        if (row.call.name in _ADMIT or row.output.get("status") != "verified"
                or row.output.get("verification_conflict") is True or receipt_failures(row)):
            return False
        # A current task can legitimately be described as still in progress.
        # Do not offer a fresh admission on the basis of its live status.
        if row.call.name == "get_delegated_work":
            result = row.output.get("operation_result")
            work = result.get("work") if isinstance(result, dict) else None
            if isinstance(work, dict) and work.get("state") in ("admitted", "call_started"):
                return False
        proof = row.output.get("proof")
        evidence = proof.get("evidence") if isinstance(proof, dict) else None
        kinds = [data["operation_kind"] for data in (row.output, evidence)
                 if isinstance(data, dict) and "operation_kind" in data]
        if kinds:
            if all(kind == "invoke" for kind in kinds):
                from eva.providers.receipt_policies import receipt_policy
                read = getattr(receipt_policy(row.call.name), "checkpoint_source_read", None)
                if callable(read) and read(row) is not None:
                    continue
            if any(kind != "read" for kind in kinds):
                return False
        elif row.call.name not in _READS and not catalog_receipt(row):
            return False
    return True


_ELSE = re.compile(r"\b(?:anders|zo niet|otherwise)[,:\s]+$", re.I)
_CONDITION = re.compile(r"\b(?:als|indien|zodra|wanneer|alleen bij|if|when)\b", re.I)


def _explanation_only(text: str) -> bool:
    """Do not turn the inactive branch of a condition into a global prohibition."""
    for match in _EXPLAIN.finditer(text):
        before = text[:match.start()]
        if (match[0].casefold() in {"niets doen", "niks doen", "do nothing"}
                and _ELSE.search(before) and _CONDITION.search(before)):
            continue
        return True
    return False


@contextmanager
def _hold_draft(sink_var, parts_var, *, denials, promises, after_read, changes):
    """Keep a possible access denial or bare work claim private until review."""
    leads = (_LEADS if denials else ()) + (PROMISE_LEADS if promises else ())
    if changes:
        leads += CHANGE_LEADS + PROMISE_LEADS
    sink, parts = sink_var.get(), parts_var.get()
    buffered = []
    released = False

    def publish(chunk):
        if parts is not None:
            parts.append(chunk)
        sink(chunk)

    def emit(chunk):
        nonlocal released
        if after_read:
            buffered.append(chunk)
            return
        # Review each new sentence prefix, even when a harmless opener and
        # the next assertion arrive in one delta. Stream ordinary text now.
        while chunk:
            if not released:
                buffered.append(chunk)
                chunk = "".join(buffered)
                prefix = " ".join(chunk.casefold().split())
                if any(lead.startswith(prefix) or prefix.startswith(lead) for lead in leads):
                    return
                if denials and _DENIAL.match(prefix[:200]):
                    return
                released = True
                buffered.clear()
            boundary = re.search(r"[.!?](?=\s|$)", chunk) if changes else None
            if boundary is None:
                publish(chunk)
                return
            publish(chunk[:boundary.end()])
            released = False
            chunk = chunk[boundary.end():]

    from eva.application.conversation import stream_conversation_text
    with stream_conversation_text(emit):
        yield
    text = "".join(buffered).strip()
    if buffered and not (denials and _DENIAL.match(text[:200]) or changes and change_claim(text)
                         or promises and commitment(text, after_read=after_read)):
        publish("".join(buffered))


_RECHECK = (
    "Een eerdere aanname over je toegang is nog niet gecontroleerd. Beoordeel de oorspronkelijke vraag. "
    "Alleen als een hulpmiddel nodig is, zoek met discover_tools op enkele zakelijke trefwoorden, zonder "
    "persoonsgegevens. Respecteer toestemming, beveiliging en afwijzingen. Een vraag over mogelijkheden "
    "geeft geen toestemming om werk te starten. Antwoord direct als er geen actie nodig is."
)
_CHECK = (
    "Je hebt alleen hulpmiddelen gevonden. Controleer het oorspronkelijke doel opnieuw. "
    "Als er uitvoering is gevraagd, kies nu een nog toegestane vervolgstap en controleer de uitkomst. "
    "Zoek niet opnieuw naar hetzelfde. Een beschrijving is geen uitvoeringsbewijs."
)
_DETAIL = (
    " Ontbreekt er één onmisbaar gegeven of een keuze van de gebruiker, stel dan alleen de korte "
    "verduidelijkingsvraag zonder een uitvoering te suggereren. Ga bij uitleg, een voorbeeld of een "
    "vraag naar mogelijkheden nooit over tot uitvoering."
)


@dataclass
class ToolReview:
    """One private turn only. Never replay a previous call or save a model draft."""
    enabled: bool
    explain: bool = False
    denied: bool = False
    promised: bool = False
    read_context: bool = False
    promise_source: ConversationActionReceipt | None = None
    checked: bool = False
    listing: bool = False
    gap: SkillGap | None = None
    reconsidered: bool = False
    source_retry: bool = False
    rejected_checks: bool = False
    pending_calculation: tuple | None = None
    rejected_at: int = 0
    empty_lookup: bool = False
    reconsider_lookup: bool = False
    storage_notice: str = ""
    check_changes: bool = False
    failed_change: bool = False
    change_claim: bool = False
    block_retry: bool = False

    @classmethod
    def for_turn(cls, turn, *, private, voice=None):
        active = bool(private and turn.audience.kind == "private_person"
                        and turn.audience.principal_id == turn.principal_id
                        and (turn.conversation_id.startswith(("dashboard:", "telegram:"))
                             or voice is not None and turn.conversation_id.startswith("voice:"))
                        and not turn.conversation_id.startswith("telegram:-")
                        and turn.project_id is None and turn.media_context is None
                        and turn.observation_binding is None and turn.reply_context is None
                        and background_execution_namespace(turn) is None)
        from eva.application.direct_contact import after_unbound_turn
        check = active and (voice is None or (
            voice.request_identity is None and not voice.active_work and not voice.known_results))
        explain = active and _explanation_only(turn.text)
        # Reuse the private-turn review for an admitted voice request. Identity
        # challenges and in-flight work must not initiate fresh actions.
        return cls(check, explain and check, check_changes=check,
                   block_retry=explain or after_unbound_turn(turn.text))

    def authorized(self, names: tuple[str, ...]) -> tuple[str, ...]:
        if self.explain:
            return tuple(name for name in names if name in {"discover_tools", "find_codex_sessions"})
        if self.reconsider_lookup and self.empty_lookup:
            return tuple(name for name in names if name == "build_and_run_capability")
        return names

    def stream(self, sink_var, parts_var, completed, names):
        denials = completed is None and not self.denied and not self.promised and "discover_tools" in names
        check_reply = self.read_context or self.failed_change or _rejected_admission(completed)
        if (self.check_changes or self.enabled and (denials or not self.explain)) and (
                completed is None or check_reply) and sink_var.get() is not None:
            return _hold_draft(sink_var, parts_var, denials=self.enabled and denials,
                               promises=self.enabled and not self.explain,
                               after_read=check_reply, changes=self.check_changes)
        return nullcontext()

    def _after_lookup(self, completed, receipts):
        # A skill lookup is a valid reply to an inventory request. For a real
        # task, an empty result is a reason to consider a local implementation.
        if (completed.call.name != "build_and_run_capability"
                or completed.call.arguments.get("action") != "list"
                or completed.output.get("status") != "verified"
                or (len(receipts) > 1 and not discovery_only(receipts[:-1]))):
            return False
        result = completed.output.get("result")
        return (isinstance(result, dict) and result.get("ok") is True
                and result.get("capabilities") == [] and result.get("count") == 0)

    def allows(self, receipts, call) -> bool:
        if self.reconsider_lookup and self.empty_lookup:
            return (call.name == "build_and_run_capability"
                    and call.arguments.get("action") in ("create_or_update", "run")
                    and not call.arguments.get("service_id"))
        if self.gap is None and (not self.enabled or not receipts or call.name not in (
                "build_and_run_capability", "use_connector_tool")):
            return True
        from eva.application.skill_evidence import invalid_build_checks, skill_followup_allowed
        from eva.application.skill_sources import calculation_target
        target = calculation_target(call)
        if self.pending_calculation and target and self.pending_calculation != target:
            return False
        waiting = self.gap and self.gap.reason == "public_current_required"
        allowed = skill_followup_allowed(receipts, call, recovering=bool(
            self.reconsidered and self.gap and not waiting))
        if (not allowed and self.enabled and not self.explain and not self.pending_calculation
                and self.gap and self.gap.reason == "uncertain_effect"):
            from eva.application.skill_evidence import storage_inspection
            return storage_inspection(receipts, call)
        if (not allowed and self.enabled and not self.block_retry and self.gap and self.gap.retry_safe
                and self.gap.reason in ("fixture_input", "fixture_output", "fixture_both", "checks_required")
                and not self.reconsidered and invalid_build_checks(call)):
            self.rejected_checks = True
        if not allowed and target and (not self.gap or self.gap.reason == "public_schema_changed"):
            self.pending_calculation = target
            self.rejected_at = len(receipts)
        return allowed

    def retry_source(self):
        if self.rejected_checks and not self.reconsidered:
            self.reconsidered = True
            return True
        if self.source_retry or not self.pending_calculation or (self.gap and not self.gap.retry_safe):
            return False
        self.source_retry = True
        return True

    def unconfirmed(self, draft):
        if self.storage_notice:
            text = self.storage_notice
        elif self.pending_calculation or self.gap and self.gap.reason.startswith("public_"):
            text = "Ik heb nog geen betrouwbare actuele waarde voor deze berekening."
        elif self.gap is not None and self.gap.retry_safe:
            text = ("De berekening heeft de controle voor je opdracht nog niet doorstaan. "
                    "Ik heb geen betrouwbare uitkomst voor deze invoer.")
        else:
            text = ("Ik heb geen bevestiging van de uitvoering. "
                    "Ik heb de handeling niet opnieuw gestart.")
        return replace(draft, text=text, action_call=None, text_phase=None)

    def instructions(self, completed, receipts) -> tuple[str, ...]:
        self.gap = None
        self.storage_notice = ""
        self.empty_lookup = False
        from eva.application.outcome_learning import receipt_failures
        self.failed_change = bool(self.check_changes and completed is not None and (
            completed.output.get("status") in ("conflict", "timed_out", "failed", "rejected")
            or completed.output.get("verification_conflict") is True or receipt_failures(completed)
            or any(_possible_change(row) for row in receipts)))
        self.read_context = bool((self.check_changes or self.enabled and not self.explain) and completed is not None
                                 and _only_reads(completed, receipts))
        if self.read_context:
            self.failed_change = False
        if self.enabled and not self.explain and receipts and completed is receipts[-1]:
            from eva.application.skill_evidence import skill_gap
            from eva.application.skill_guidance import recovery_guidance
            self.gap = skill_gap(receipts)
            if self.pending_calculation and self.gap is None:
                from eva.application.skill_sources import SkillGap, calculation_target
                if any(calculation_target(r.call) == self.pending_calculation for r in receipts[self.rejected_at:]):
                    self.pending_calculation = None
                else:
                    self.gap = SkillGap("public_current_required", True)
            self.empty_lookup = self._after_lookup(completed, receipts)
            if self.empty_lookup:
                self.listing = False
                return ("Er is geen passende opgeslagen vaardigheid gevonden. Bij een gevraagde herbruikbare "
                        "berekening kun je die nu zelf maken, testen en toepassen via create_or_update. "
                        "Een inventaris, uitleg of bezwaar is geen toestemming om iets uit te voeren.",)
            if self.gap is not None:
                self.listing = False
                if self.gap.reason == "uncertain_effect" and not self.pending_calculation:
                    from eva.application.skill_evidence import rejected_skill_input, storage_confirmed, storage_inspection
                    if storage_confirmed(receipts):
                        self.storage_notice = ("Ik heb de voorgestelde code teruggelezen. Voor je invoer "
                                               "heb ik nog geen gecontroleerde uitkomst.")
                    elif rejected_skill_input(receipts):
                        self.storage_notice = "De berekening is niet gestart. Ik had de invoer verkeerd opgemaakt."
                    elif storage_inspection(receipts):
                        return ("Controleer alleen de lokale opslag via dezelfde tool en dezelfde capability_id. "
                                "Gebruik action=inspect, params_json='{}' en lege strings voor alle overige "
                                "velden. Herhaal de uitvoering niet. Opslag bewijst geen uitkomst.",)
                    if self.storage_notice:
                        return (self.storage_notice + " Geef alleen deze stand van zaken.",)
                if self.rejected_checks:
                    self.rejected_checks = False
                    return ("De nieuwe poging is lokaal tegengehouden vóór uitvoering. "
                            "Herstel eerst de proefgegevens. " + recovery_guidance(self.gap.reason),)
                return (recovery_guidance(self.gap.reason),)
        self.listing = bool(self.enabled and receipts and completed is receipts[-1]
                            and discovery_only(receipts))
        if self.listing and self.explain:
            return ("Je mag alleen uitleg geven. Als de gebruiker een lijst vroeg, antwoord met exact "
                    + INVENTORY_MARKER + ". Voer geen handelingen uit.",)
        if self.listing:
            return (((_CHECK,) if self.checked else ()) + (DISCOVERY_GUIDANCE + _DETAIL,)
                    + missing_tool_guidance(completed))
        if self.promised and completed is self.promise_source:
            if self.change_claim:
                return ("Er is in deze beurt nog niets gewijzigd. Beoordeel alleen de oorspronkelijke vraag. "
                        "Een conceptantwoord is geen toestemming. Voer alleen een expliciet gevraagde en "
                        "toegestane wijziging uit. Controleer het juiste object en de gewenste waarde, "
                        "sla een al uitgevoerde wijziging over en lees het resultaat terug. "
                        "Ontbreekt een keuze, vraag ernaar. Beantwoord een informatievraag zonder wijziging.",)
            return ("In deze beurt is geen nieuwe taak gestart. Lezen is geen uitvoering. "
                    "Herlees de oorspronkelijke vraag. Bij uitleg, een voorstel of een statusvraag geef je "
                    "alleen het antwoord. Eerder werk niet opnieuw starten. Gebruik bij een expliciete opdracht "
                    "de passende aangeboden tool. Kies voor langer werk een beschikbare achtergrondtaak en "
                    "voor uitgesteld werk de planning. Zeg pas na bevestigde toelating dat je ermee doorgaat. "
                    "Herhaal geen eerdere stappen. Vraag bij twijfel om verduidelijking.",)
        if self.denied and completed is None:
            return (_RECHECK,)
        return ()

    def revalidated(self, offered: tuple[str, ...], current: object, actions, turn) -> tuple[str, ...]:
        if current is None and (self.promise_source is None or self.promise_source.call.name == MEMORY_SEARCH_ACTION):
            select = getattr(actions, "available_action_names", None)
            current = select(turn) if callable(select) else ()
        if not isinstance(current, tuple):
            return ()
        return self.retry_options(tuple(name for name in offered if name in current))

    def retry_options(self, names: tuple[str, ...]) -> tuple[str, ...]:
        if self.change_claim:
            return () if self.block_retry else tuple(name for name in names if name not in _ADMIT)
        # Start at discovery when possible. After a read or without a catalog,
        # the model may request admission. Never re-run the read here.
        if self.promised and (self.promise_source is not None or "discover_tools" not in names):
            return tuple(name for name in names if name in _ADMIT or name == "discover_tools")
        return ("discover_tools",) if "discover_tools" in names else ()

    def unavailable(self, draft):
        if self.change_claim:
            return replace(draft, text="Ik heb alleen gekeken. Ik heb niets gewijzigd." if self.read_context
                           else "Ik heb nog niets gewijzigd.")
        if not self.promised:
            return draft
        return replace(draft, text="Ik heb het alleen nagekeken en geen vervolgtaak gestart."
                       if self.read_context else "Ik heb voor dit bericht geen opdracht gestart.")

    def assess(self, draft: ConversationModelResult, completed, receipts, available, *,
               published: int) -> ConversationModelResult | None:
        """Return None only for a bounded new decision, never to repeat an effect."""
        text = (draft.text or "").strip()
        if (self.enabled and not self.explain and _rejected_admission(completed)
                and commitment(text, after_read=True)):
            return replace(draft, text="Die vervolgopdracht is niet gestart.")
        change = self.check_changes and change_claim(text)
        if change and self.failed_change and not self.gap:
            if completed.output.get("status") == "verified":
                from eva.application.outcome_learning import receipt_failures
                from eva.providers.receipt_policies import receipt_policy
                uncertain = [row for row in receipts if _possible_change(row)]
                policies = {receipt_policy(row.call.name) for row in uncertain}
                if len(policies) == 1 and not receipt_failures(completed):
                    verify = getattr(policies.pop(), "rest_change_verified", None)
                    if callable(verify) and verify(receipts) is True:
                        return draft
            if completed.output.get("verification_conflict") is True or completed.output.get("status") == "conflict":
                return replace(draft, text="De teruggelezen waarde wijkt af van wat je vroeg.")
            return replace(draft, text="Ik heb de gevraagde wijziging niet kunnen bevestigen bij de bron.")
        if (not self.listing and not self.gap and not self.empty_lookup and not self.failed_change
                and (self.read_context or completed is None and not receipts)
                and (change or self.enabled and not self.explain and commitment(text, after_read=self.read_context))):
            self.change_claim = self.change_claim or change
            retry = not self.promised and not self.denied and not published
            self.promised = True
            self.promise_source = completed
            return None if retry and self.retry_options(available) else self.unavailable(draft)
        if (self.enabled and not self.denied and not self.promised and not published and not receipts and completed is None
                and "discover_tools" in available and _DENIAL.match(text[:200])):
            self.denied = True
            return None
        if (self.empty_lookup and not self.reconsider_lookup and not published
                and "build_and_run_capability" in available and _DENIAL.match(text[:200])):
            self.reconsider_lookup = True
            return None
        if self.gap is not None:
            if not self.storage_notice and _QUESTION.fullmatch(text) and INVENTORY_MARKER not in text:
                return draft
            if (self.gap.retry_safe and not self.reconsidered and not published
                    and {"build_and_run_capability", "use_connector_tool", "use_vault_service"}.intersection(available)):
                # One reconsideration of a premature final answer. The model
                # must choose the correction. Never dispatch an old call here.
                self.reconsidered = True
                return None
            return self.unconfirmed(draft)
        if not self.listing:
            if self.enabled and INVENTORY_MARKER in text:
                return replace(draft, text=text.replace(INVENTORY_MARKER, "").strip()
                               or "Welke mogelijkheden wil je bekijken?")
            return draft
        if text == INVENTORY_MARKER:
            answer = inventory_answer(receipts)
            if answer is not None:
                return replace(draft, text=answer)
        if _QUESTION.fullmatch(text) and INVENTORY_MARKER not in text:
            return draft
        if self.explain:
            return replace(draft, text=inventory_answer(receipts) or
                           "Ik heb alleen gekeken welke mogelijkheden er zijn. Er is niets gestart.")
        if not self.checked and available:
            self.checked = True
            return None
        # A second unsupported claim cannot be published as a completed action.
        answer = inventory_answer(receipts)
        return replace(draft, text=(answer + " " if answer else "") +
                       "Ik heb alleen de mogelijkheden bekeken. De uitvoering is nog niet bevestigd.")
