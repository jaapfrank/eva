"""Private, person-bound context for the existing conversation and initiative paths."""
from __future__ import annotations

from datetime import datetime, timedelta, UTC
import json
import logging
import os
from pathlib import Path

from eva.adapters.connectors.project_progress import project_progress
from eva.application.task_runtime import engine as native_engine
from eva.application.conversation import RecentConversationMessage
from eva.bootstrap.family_sources import _member, _preferences, _private_snapshot_key, _source_ids, exchange_hash as exchange_hash
from eva.bootstrap.private_continuity import (
    private_day_exchange_replies, private_day_exchange_reply, private_initiative_day_context,
)
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.timestamps import parse_utc_timestamp
from eva.bootstrap.family_board_context import board_facts, board_for as board_for, facts_proof, local_time, plan_facts
from eva.bootstrap.personal_day import REMINDER_ROLE, add_personal_day
from eva.bootstrap.family_projects import (
    _default_id, _selections, attach_projects, opening_id, openings_for, project_view, resume_project, topic_for,
)

_LOG = logging.getLogger(__name__)
_ROLE = "Gezinscontext"
_SENT = "Eva via privé-Telegram"


def _facts(member, now, prefs=None, *, ids=None, catalog=None):
    if prefs is None:
        prefs = _preferences(member)
    if catalog is None:
        catalog = _selections(prefs)
    return _day_board(member, now, prefs, catalog, ids), openings_for(prefs, catalog)


def _day_board(member, now, prefs, catalog, ids):
    facts = board_facts(member, now)
    if prefs.get("interests"):
        facts["interests"] = prefs["interests"][:5]
    attach_projects(facts, prefs, now, project_progress, ids, catalog=catalog)
    return facts


def _related(runtime, now, option, owner, *, through=None):
    terms = native_engine().household_related_terms(option.get("terms"))
    if not terms:
        return None
    scoped = private_initiative_day_context(runtime, now=now, terms=terms, principal=owner, through=through)
    if not scoped.get("available"):
        return None
    match = next(iter(scoped["sources"]), None)
    # A trailing correction can reverse the meaning of a long message.
    return match if match and not match["truncated"] else None


def _with_related(runtime, now, match, sources):
    """Keep the latest exchange first. A relevant older statement survives size trimming."""
    return native_engine().household_related_sources(runtime, now, match, sources)


def _delivered_facts_match(member, option, facts, ref, now, delivered_at):
    """For reply context only. A new review must always match the current revision."""
    project = option.get("project") is True
    if project != ref.get("project", False):
        return False
    if not project:
        return ref["facts"] == facts_proof(plan_facts(facts, member, now) if option.get("needs_plan") else facts, False)
    prefs = _preferences(member)
    catalog = _selections(prefs)
    facts, selection = project_view(facts, option, prefs, catalog)
    if not selection or option not in openings_for(prefs, catalog) or not facts.get("project"):
        return False

    def matches(view):
        if ref["facts"] == facts_proof(view, True, selection):
            return True
        # Older receipts expire after 24 h. They predate the checkout binding
        # and are usable only if the local selection predates delivery.
        if "project_id" in option:
            return False
        legacy = {**view, "project": {k: view["project"][k] for k in ("name", "recent_local_commits")}}
        return (ref["facts"] == facts_proof(legacy, True, selection)
                or ref["facts"] == facts_proof(legacy, True)
                and Path(os.environ["EVA_FAMILY_LIFE_FILE"]).stat().st_mtime < delivered_at.timestamp())

    if not ref.get("revision"):
        return False
    if ref["revision"] == facts["project"]["recent_local_commits"][0]["revision"]:
        return matches(facts)
    previous = project_progress(selection, now, historical=ref["revision"])
    return bool(previous and matches({**facts, "project": {**facts["project"], **previous}}))


def _previous(runtime, member, now, turn, facts, openings, *, allow_resume=False):
    owner = member[1]
    store = getattr(runtime, "_private_followup_store", None)
    if store is None:
        return None
    prior = store.delivered_contact(owner, now=now)
    if not prior:
        return None
    at, text, payload = prior
    if at > parse_utc_timestamp(turn.occurred_at):
        return None
    if "native_completion_source" in payload:
        from eva.bootstrap.native_contact import native_contact_text
        text = native_contact_text(runtime, member, turn, delivery=prior, now=now)
        return RecentConversationMessage(_SENT, text, at.strftime("%Y-%m-%dT%H:%M:%SZ")) if text else None
    family_source = "private_family_source" in payload
    if family_source:
        ref = payload["private_family_source"]
        option = next((o for o in openings if ref["scope"] == canonical_sha256([member[3], member[4], o])), None)
        if not option:
            return None
        if option.get("project") is True and len(facts.get("projects", [])) + int("project" in facts) > 1:
            return None
    day = private_initiative_day_context(runtime, now=now, through=at)
    if not day.get("available"):
        return None
    if family_source:
        view = facts
        if option.get("project") is True:
            prefs = _preferences(member)
            if allow_resume:
                view = resume_project(facts, prefs, option, turn.text, now, project_progress)
        if not _delivered_facts_match(member, option, view, ref, now, at):
            return None
        docs = dict(zip(_source_ids(day["sources"]), day["sources"], strict=True))
        if not set(ref["sources"]) <= docs.keys():
            related = _related(runtime, now, option, owner, through=at)
            if related:
                docs[_source_ids([related])[0]] = related
            if not set(ref["sources"]) <= docs.keys():
                return None
        if "answers" in ref:
            checks = [(docs[key], proof) for key, proof in zip(ref["sources"], ref["answers"], strict=True)
                      if proof is not None]
            replies = _day_replies(runtime, [doc for doc, _ in checks], now)
            for (doc, expected), reply in zip(checks, replies, strict=True):
                if reply is None or exchange_hash(doc, reply) != expected:
                    return None
        if option.get("project") is True:
            current = project_view(view, option, prefs)[0]["project"]
            facts.update(view)
            facts["resuming_project"] = {"project_id": current["project_id"], "name": current["name"],
                "branch": current["branch"], "proposal_revision": ref.get("revision"),
                "is_execution_permission": False}
    else:
        source = payload["private_exchange_source"]
        replies = _day_replies(runtime, day["sources"], now)
        for item, reply in zip(day["sources"], replies, strict=True):
            if reply and exchange_hash(item, reply) == source["source_sha256"]:
                break
        else:
            return None
    return RecentConversationMessage(_SENT, text, at.strftime("%Y-%m-%dT%H:%M:%SZ"))


def with_family_context(runtime, turn, recent):
    """No network reads on the reply path. Only an authenticated personal channel."""
    original = recent = tuple(m for m in recent if m.role not in (_ROLE, _SENT, REMINDER_ROLE))
    if (turn.audience.kind != "private_person" or turn.project_id is not None
            or not turn.conversation_id.startswith(("dashboard:", "telegram:"))):
        return recent
    try:
        now = datetime.now(UTC).replace(microsecond=0)
        from eva.bootstrap.private_followup import guest_present
        if guest_present():
            return recent
        def day_member(at):
            if turn.conversation_id.startswith("dashboard:"):
                return _member(runtime, turn.principal_id, at, turn, dashboard_day=True)
            return _member(runtime, turn.principal_id, at, turn)

        member = day_member(now)
        if not member:
            return recent
        prefs = _preferences(member) if member[3] else {}
        catalog, selection = native_engine().initiative_project_turn(prefs, turn.text, recent)
        ids = selection or set()
        facts, openings = _facts(member, now, prefs, ids=ids, catalog=catalog)
        prior = _previous(runtime, member, now, turn, facts, openings, allow_resume=selection is None) if member[3] else None
        if "project" in facts or "projects" in facts:
            # A selection, private binding or guest state can change during I/O.
            if (guest_present() or (member[3] and prefs != _preferences(member))
                    or member != day_member(datetime.now(UTC).replace(microsecond=0))):
                return recent
        from eva.bootstrap.school_day import day_facts
        school = day_facts(member, now)
        if school:
            facts["school"] = school
        if prior and not any(m.text == prior.text and m.occurred_at == prior.occurred_at for m in recent):
            recent = tuple(sorted((*recent, prior), key=lambda m: m.occurred_at))
        local = local_time(now)
        recent = add_personal_day(runtime, member, turn, recent, facts, local)
        topic_doc = None
        option = native_engine().household_turn_topic(turn.text, openings, ids, _default_id(prefs))
        if option is not None:
            related = _related(runtime, now, option, member[1])
            if (related and related["occurred_at"] < turn.occurred_at
                    and not any(m.occurred_at == related["occurred_at"] for m in recent)):
                topic_doc = related["document_id"]
                facts["earlier_on_topic"] = {"at": local_time(parse_utc_timestamp(related["occurred_at"])).isoformat(),
                    "text": related["text"], "partial": related["truncated"]}
        facts["local_now"] = local.isoformat()
        facts["first_in_recent_today"] = not any(
            local_time(parse_utc_timestamp(m.occurred_at)).date() == local.date() for m in recent)
        if member[3] and facts["first_in_recent_today"] and 5 <= local.hour < 12:
            # The journal may be empty after a channel change. Reuse the
            # person's own authorized 24h view, including the previous evening.
            reader = runtime.private_person_memory_sources(turn.principal_id)
            before = parse_utc_timestamp(turn.occurred_at)
            fragments = []
            for doc, _ in reader.recent_private_exchanges(now=now, limit=3):
                if topic_doc and doc.document_id == topic_doc:
                    continue
                when = parse_utc_timestamp(doc.occurred_at)
                if (len(doc.content) <= 300 and when < before and local_time(when).date() < local.date()
                        and not any(m.occurred_at == doc.occurred_at for m in recent)):
                    fragments.append({"at": local_time(when).isoformat(), "text": doc.content, "partial": False})
            if fragments:
                facts["earlier_private"] = fragments[:2] if topic_doc else fragments
        if len(ids) == 1 and not guest_present():
            from eva.bootstrap.project_commitment import project_commitment
            decision = project_commitment(runtime, turn, prefs, next(iter(ids)), now)
            if decision:
                facts["project_commitment"] = decision
        # Day lookups can outlive the selection or the audience. Never keep
        # a proposal already appended to recent if authority changed.
        if (guest_present() or (member[3] and prefs != _preferences(member))
                or member != day_member(datetime.now(UTC).replace(microsecond=0))):
            return original
        context = RecentConversationMessage(_ROLE, json.dumps(facts, ensure_ascii=False, separators=(",", ":")),
                                            turn.occurred_at)
        return (context, *recent[-11:])
    except Exception as exc:
        _LOG.debug("Family context unavailable: %s", type(exc).__name__)
        return original


def _day_replies(runtime, items, now):
    if len(items) > 1 and not any(item.get("truncated") for item in items):
        replies = private_day_exchange_replies(runtime, items, now=now)
        if replies is not None:
            return replies
    return (private_day_exchange_reply(runtime, item, now=now) for item in items)


def _pairs(runtime, sources, now):
    # Preserve timing, source hash and the quiet period, never a partial assertion.
    items = tuple({**s, "text": ""} if s.get("truncated") else s for s in sources)
    quiet_before = now - timedelta(minutes=20)
    for item, reply in zip(items, _day_replies(runtime, items, now), strict=True):
        yield native_engine().household_exchange_pair(item, reply, quiet_before)


def _pair(runtime, item, now):
    """Single extra topical exchange requested by household_related_sources."""
    return next(_pairs(runtime, (item,), now))


def _read(runtime, owner, now) -> tuple:
    member = _member(runtime, owner, now)
    if not member or owner != member[1]:
        return ()
    prefs = _preferences(member)
    local = local_time(now)
    catalog = _selections(prefs)
    clock = local.strftime("%H:%M")
    active = [o for o in openings_for(prefs, catalog) if o["from"] <= clock < o["until"]]
    if not active:
        return ()
    day = private_initiative_day_context(runtime, now=now)
    if not day.get("available"):
        return ()
    sources = day["sources"]
    if sources and now - parse_utc_timestamp(sources[0]["occurred_at"]) < timedelta(minutes=20):
        return ()
    # Carry the actual answer, even when the next occasion is unrelated to
    # the latest chat. Missing replies are never filled in by inference.
    paired = []
    for pair in _pairs(runtime, sources, now):
        if pair is None:
            return ()
        paired.append(pair)
    store = runtime._private_followup_store
    previous = store.delivered_contact(owner, now=now)
    topics = [canonical_sha256([member[3], member[4], topic_for(o), o.get("project") is True]) for o in active]
    response_reader = getattr(store, "family_responses", None)
    responses = response_reader(owner, member[3], topics, now=now) if callable(response_reader) else {}
    if not isinstance(responses, dict):
        return ()
    ids = {opening_id(o, prefs) for o, key in zip(active, topics, strict=True)
           if o.get("project") is True and (not responses.get(key) or responses[key][1] != "mute")}
    facts = _day_board(member, now, prefs, catalog, ids)
    if ids and (prefs != _preferences(member) or member != _member(runtime, owner, now)):
        return ()
    unanswered = bool(previous and (not sources or previous[0] >= parse_utc_timestamp(sources[0]["occurred_at"])))
    result = []
    for option, topic_binding in zip(active, topics, strict=True):
        feedback = responses.get(topic_binding)
        deferred = False
        if feedback:
            when, kind, _, _ = feedback
            if kind == "mute":
                continue
            deferred = kind == "later" and local_time(when).date() == local.date()
        scope = canonical_sha256([member[3], member[4], option])
        project = option.get("project") is True
        planning = option.get("needs_plan") is True
        try:
            view, selection = project_view(facts, option, prefs, catalog)
            if planning:
                view = plan_facts(view, member, now)
        except (ValueError, KeyError, TypeError, OSError):
            continue
        proof = facts_proof(view, project, selection)
        if project and not view.get("project"):
            continue
        if planning and (project or not (view.get("board_dates") or view["board"])):
            continue
        if option.get("needs_exchange"):
            # A conversation already has its own first review and possible
            # revisit. Reopen only when it has crossed a local night.
            if not deferred and (not sources or local_time(parse_utc_timestamp(sources[0]["occurred_at"])).date() == local.date()):
                continue
        if (unanswered and previous and (not feedback or feedback[0] < previous[0])
                and previous[2].get("private_family_source", {}).get("topic") == canonical_sha256(topic_for(option))):
            continue
        hour, minute = map(int, option["until"].split(":"))
        end = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        until = end.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        match = _related(runtime, now, option, owner)
        selected = _with_related(runtime, now, match, paired)
        if selected is None:
            continue
        moment = native_engine().household_family_moment(
            day, selected, selected is not paired, match, view, option, owner, scope, topic_binding,
            proof, feedback, deferred, unanswered, until,
        )
        if moment is not None:
            result.append(moment)
    return tuple(result)


class FamilyMoments:
    """No new timer. The existing private heartbeat owns admission and budget."""
    def __init__(self, owner, runtime, *, read=_read):
        self._owner, self._runtime, self._read = owner, runtime, read
        self._snapshot = None
        self.unavailable = False

    def refresh(self, now):
        try:
            key = _private_snapshot_key()
            self._snapshot = None
            if key is not None:
                rows = self._read(self._runtime(), self._owner, now)
                if key == _private_snapshot_key():
                    self._snapshot = (now, rows, key)
            self.unavailable = False
        except Exception as exc:
            self.unavailable = True
            self._snapshot = None
            _LOG.warning("Family review unavailable: %s", type(exc).__name__)

    def bindings(self, now) -> tuple:
        if not self._snapshot or not timedelta() <= now - self._snapshot[0] < timedelta(minutes=5):
            return ()
        try:
            if self._snapshot[2] != _private_snapshot_key():
                self._snapshot = None
                return ()
        except Exception:
            self._snapshot = None
            self.unavailable = True
            return ()
        return tuple(key for key, _ in self._snapshot[1]
                     if "until" not in key or now < parse_utc_timestamp(key["until"]))

    def _current(self, snapshot, now):
        """Recheck the person once per private result, outside the poll for IDs."""
        try:
            if any(key.get("project") for key, _ in snapshot[1]):
                member = _member(self._runtime(), self._owner, now)
                if not member or member[1] != self._owner:
                    return False
                allowed = {canonical_sha256([member[3], member[4], option])
                           for option in openings_for(_preferences(member)) if option.get("project")}
                if any(key["scope"] not in allowed for key, _ in snapshot[1] if key.get("project")):
                    return False
            return snapshot is self._snapshot and bool(self.bindings(now))
        except Exception:
            self.unavailable = True
            return False

    def draft_signal(self, now, *, live=False, required=None):
        """One current, dated owner-selected change. No chat, reminder or pinned note."""
        if live:
            self.refresh(now)
        snapshot = self._snapshot
        if not snapshot:
            return None
        signal = native_engine().household_draft_signal(snapshot[1], self.bindings(now), now, required)
        return signal if signal and self._current(snapshot, now) else None

    def result_current(self, ref, now):
        from eva.bootstrap.native_contact import current_private_result
        return current_private_result(self._runtime(), self, ref, now)

    def context(self, binding, now, *, live=False):
        if live or not self._snapshot:
            self.refresh(now)
        snapshot = self._snapshot
        if not snapshot or binding not in self.bindings(now) or not self._current(snapshot, now):
            return None
        return next((data for key, data in snapshot[1] if key == binding), None)
