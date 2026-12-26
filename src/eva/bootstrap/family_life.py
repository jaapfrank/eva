"""Private, person-bound context for the existing conversation and initiative paths."""
from __future__ import annotations

from datetime import datetime, timedelta, UTC
import hashlib
import json
import logging
import os
import re
from pathlib import Path

from eva.adapters.connectors.project_progress import project_progress
from eva.application.conversation import RecentConversationMessage
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.bootstrap.private_continuity import private_initiative_day_context, private_day_exchange_reply
from eva.contracts.canonical_json import canonical_sha256, canonical_json_bytes
from eva.contracts.timestamps import parse_utc_timestamp
from eva.bootstrap.family_board_context import board_facts, board_for as board_for, facts_proof, local_time, plan_facts
from eva.bootstrap.personal_day import REMINDER_ROLE, add_personal_day
from eva.bootstrap.family_projects import (
    attach_projects, opening_id, openings_for, project_view, requested_projects, resume_project, topic_for,
)

_LOG = logging.getLogger(__name__)
_ROLE = "Gezinscontext"
_SENT = "Eva via privé-Telegram"


def _member(runtime, principal, now, turn=None):
    """Match the current chat, binding and household record. Never route by display name."""
    root = Path(os.environ["EVA_MODEL_PROVIDER_DIRECTORY"])
    reader = runtime.private_person_memory_sources(principal)
    if turn is not None and not reader._private_channels(turn):
        return None
    owner = str(reader._owner)
    alias = reader._bindings.private_bridge_principal(principal_id=owner, principal_binding_id=reader._binding)
    if not alias or principal not in (owner, alias):
        return None
    rows = HouseholdHeadSettings(root).status(now=now)["members"]
    matches = [m for m in rows if m.get("status") == "active" and m.get("role") in ("gezin", "gezinshoofd")
               and m.get("principal_id") == owner and m.get("principal_binding_id") == str(reader._binding)
               and "telegram:" + str(m.get("telegram_user_id")) == alias]
    if len(matches) != 1:
        return None
    reader.owner_identity(now=now)
    member = matches[0]
    name = member["display_name"].strip()
    if not name or sum(m.get("display_name", "").strip().casefold() == name.casefold() for m in rows) != 1:
        return None
    return root, owner, name, alias, str(reader._binding)


def _preferences(member):
    config = os.environ.get("EVA_FAMILY_LIFE_FILE")
    if config:
        profile = json.loads(Path(config).read_bytes())
        if profile.get("principal") == member[1] and profile.get("binding") == member[4]:
            return profile
    return {}


def _facts(member, now, prefs=None, *, ids=None):
    root, _, name, _, _ = member
    facts = board_facts(root, name, now)
    if prefs is None:
        prefs = _preferences(member)
    if prefs.get("interests"):
        facts["interests"] = prefs["interests"][:5]
    attach_projects(facts, prefs, now, project_progress, ids)
    return facts, openings_for(prefs)


def _source_ids(sources):
    return [canonical_sha256([s["principal_id"], s["document_id"], s["content_sha256"]]) for s in sources]


def _related(runtime, now, option, owner, *, through=None):
    configured = option.get("terms")
    if not isinstance(configured, list):
        return None
    terms = tuple(t for t in configured if isinstance(t, str) and re.fullmatch(r"[a-zà-ÿ]{3,28}", t))[:24]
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
    if not match or not sources:
        return sources
    key = _source_ids([match])[0]
    ids = _source_ids(sources)
    if ids[0] == key:
        return sources
    if key in ids:
        match = sources[ids.index(key)]
    else:
        match = _pair(runtime, match, now)
        if match is None:
            return None
    return [sources[0], match, *(s for s, i in zip(sources[1:], ids[1:], strict=True) if i != key)][:3]


def _delivered_facts_match(member, option, facts, ref, now, delivered_at):
    """For reply context only. A new review must always match the current revision."""
    project = option.get("project") is True
    if project != ref.get("project", False):
        return False
    if not project:
        return ref["facts"] == facts_proof(plan_facts(facts, member, now) if option.get("needs_plan") else facts, False)
    prefs = _preferences(member)
    facts, selection = project_view(facts, option, prefs)
    if not selection or option not in openings_for(prefs) or not facts.get("project"):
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
    day = private_initiative_day_context(runtime, now=now, through=at)
    if not day.get("available"):
        return None
    if "private_family_source" in payload:
        ref = payload["private_family_source"]
        option = next((o for o in openings if ref["scope"] == canonical_sha256([member[3], member[4], o])), None)
        if not option:
            return None
        if option.get("project") is True and len(facts.get("projects", [])) + int("project" in facts) > 1:
            return None
        prefs = _preferences(member)
        view = resume_project(facts, prefs, option, turn.text, now, project_progress) if allow_resume else facts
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
            for key, expected in zip(ref["sources"], ref["answers"], strict=True):
                if expected is not None:
                    reply = private_day_exchange_reply(runtime, docs[key], now=now)
                    if reply is None or exchange_hash(docs[key], reply) != expected:
                        return None
        if option.get("project") is True:
            current = project_view(view, option, prefs)[0]["project"]
            facts.update(view)
            facts["resuming_project"] = {"project_id": current["project_id"], "name": current["name"],
                "branch": current["branch"], "proposal_revision": ref.get("revision"),
                "is_execution_permission": False}
    else:
        source = payload["private_exchange_source"]
        for item in day["sources"]:
            reply = private_day_exchange_reply(runtime, item, now=now)
            if reply and exchange_hash(item, reply) == source["source_sha256"]:
                break
        else:
            return None
    return RecentConversationMessage(_SENT, text, at.strftime("%Y-%m-%dT%H:%M:%SZ"))


def exchange_hash(item, reply):
    identity = {key: item[key] for key in ("document_id", "principal_id", "source_ref",
                                          "evidence_ref", "occurred_at", "content_sha256")}
    return canonical_sha256({**identity, "reply_at": reply.generated_at, "reply_sha256": reply.text_sha256})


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
        member = _member(runtime, turn.principal_id, now, turn)
        if not member:
            return recent
        prefs = _preferences(member)
        selection = requested_projects(prefs, turn.text, recent)
        ids = selection or set()
        facts, openings = _facts(member, now, prefs, ids=ids)
        prior = _previous(runtime, member, now, turn, facts, openings, allow_resume=selection is None)
        if "project" in facts or "projects" in facts:
            # A selection, private binding or guest state can change during I/O.
            if (guest_present() or prefs != _preferences(member)
                    or member != _member(runtime, turn.principal_id, datetime.now(UTC).replace(microsecond=0), turn)):
                return recent
        from eva.bootstrap.school_day import day_facts
        school = day_facts(member, now)
        if school:
            facts["school"] = school
        if prior and not any(m.text == prior.text and m.occurred_at == prior.occurred_at for m in recent):
            recent = tuple(sorted((*recent, prior), key=lambda m: m.occurred_at))
        recent = add_personal_day(runtime, member, turn, recent, facts, local_time(now))
        topic_doc = None
        words = set(re.findall(r"[a-zà-ÿ]+", turn.text.casefold()))
        for option in openings:
            if option.get("project") is True and opening_id(option, prefs) not in ids:
                continue
            if not words.intersection(option.get("terms") or ()):
                continue
            related = _related(runtime, now, option, member[1])
            if (related and related["occurred_at"] < turn.occurred_at
                    and not any(m.occurred_at == related["occurred_at"] for m in recent)):
                topic_doc = related["document_id"]
                facts["earlier_on_topic"] = {"at": local_time(parse_utc_timestamp(related["occurred_at"])).isoformat(),
                    "text": related["text"], "partial": related["truncated"]}
            break
        facts["local_now"] = local_time(now).isoformat()
        facts["first_in_recent_today"] = not any(
            local_time(parse_utc_timestamp(m.occurred_at)).date() == local_time(now).date() for m in recent)
        if facts["first_in_recent_today"] and local_time(now).hour < 12 and local_time(now).hour >= 5:
            # The journal may be empty after a channel change. Reuse the
            # person's own authorized 24h view, including the previous evening.
            reader = runtime.private_person_memory_sources(turn.principal_id)
            before = parse_utc_timestamp(turn.occurred_at)
            fragments = []
            for doc, _ in reader.recent_private_exchanges(now=now, limit=3):
                if topic_doc and doc.document_id == topic_doc:
                    continue
                when = parse_utc_timestamp(doc.occurred_at)
                if (len(doc.content) <= 300 and when < before and local_time(when).date() < local_time(now).date()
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
        if (guest_present() or prefs != _preferences(member)
                or member != _member(runtime, turn.principal_id, datetime.now(UTC).replace(microsecond=0), turn)):
            return original
        context = RecentConversationMessage(_ROLE, json.dumps(facts, ensure_ascii=False, separators=(",", ":")),
                                            turn.occurred_at)
        return (context, *recent[-11:])
    except Exception as exc:
        _LOG.debug("Family context unavailable: %s", type(exc).__name__)
        return original


def _pair(runtime, item, now):
    if item.get("truncated"):
        # Preserve timing, source hash and the quiet period, never a partial assertion.
        item = {**item, "text": ""}
    reply = private_day_exchange_reply(runtime, item, now=now)
    if reply is not None:
        completed = parse_utc_timestamp(reply.generated_at)
        if completed > now - timedelta(minutes=20):
            return None
        if not item.get("truncated") and completed >= parse_utc_timestamp(item["occurred_at"]):
            return {**item, "reply_text": reply.text[:280], "reply_partial": len(reply.text) > 280,
                    "exchange_hash": exchange_hash(item, reply)}
    return item


def _read(runtime, owner, now) -> tuple:
    member = _member(runtime, owner, now)
    if not member or owner != member[1]:
        return ()
    prefs = _preferences(member)
    local = local_time(now)
    active = [o for o in openings_for(prefs) if o["from"] <= local.strftime("%H:%M") < o["until"]]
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
    for item in sources:
        item = _pair(runtime, item, now)
        if item is None:
            return ()
        paired.append(item)
    store = runtime._private_followup_store
    previous = store.delivered_contact(owner, now=now)
    topics = [canonical_sha256([member[3], member[4], topic_for(o), o.get("project") is True]) for o in active]
    response_reader = getattr(store, "family_responses", None)
    responses = response_reader(owner, member[3], topics, now=now) if callable(response_reader) else {}
    if not isinstance(responses, dict):
        return ()
    ids = {opening_id(o, prefs) for o, key in zip(active, topics, strict=True)
           if o.get("project") is True and (not responses.get(key) or responses[key][1] != "mute")}
    facts, _ = _facts(member, now, prefs, ids=ids)
    if ids and (prefs != _preferences(member) or member != _member(runtime, owner, now)):
        return ()
    unanswered = bool(previous and (not sources or previous[0] >= parse_utc_timestamp(sources[0]["occurred_at"])))
    result = []
    for option, topic_binding in zip(active, topics, strict=True):
        scope = canonical_sha256([member[3], member[4], option])
        topic = option["topic"]
        project = option.get("project") is True
        planning = option.get("needs_plan") is True
        try:
            view, selection = project_view(facts, option, prefs)
            if planning:
                view = plan_facts(view, member, now)
        except (ValueError, KeyError, TypeError, OSError):
            continue
        proof = facts_proof(view, project, selection)
        feedback = responses.get(topic_binding)
        deferred = False
        if feedback:
            when, kind, prior, _ = feedback
            if kind == "mute":
                continue
            deferred = kind == "later" and local_time(when).date() == local.date()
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
        moment = {"review_until": until, "facts": {**view, "board": dict(view["board"])}, "interest": topic,
                  "previous_opening_unanswered": unanswered}
        if planning:
            moment["prepare"] = True
        if deferred:
            moment["asked_later"] = True
        if project:
            moment["facts"].pop("board", None)
            moment["facts"].pop("board_dates", None)
        match = _related(runtime, now, option, owner)
        selected = _with_related(runtime, now, match, paired)
        if selected is None:
            continue
        context = {**day, "sources": list(selected), "family_moment": moment}
        while len(canonical_json_bytes(context)) > 4096:
            context["truncated"] = True
            if len(context["sources"]) > (2 if selected is not paired else 1):
                context["sources"].pop()
            elif len(moment["facts"].get("board_dates", ())) > 1:
                moment["facts"]["board_dates"] = moment["facts"]["board_dates"][:-1]
            elif planning and len(moment["facts"]["board"].get("focus_items", [])) > 1:
                moment["facts"]["board"]["focus_items"] = moment["facts"]["board"]["focus_items"][:-1]
            elif not planning and moment["facts"].get("board"):
                moment["facts"]["board"].popitem()
            elif len(context["sources"]) > 1:
                context["sources"].pop()
            else:
                break
        if len(canonical_json_bytes(context)) > 4096:
            continue
        context["sources"].sort(key=lambda s: s["occurred_at"], reverse=True)
        refs = _source_ids(context["sources"])
        if option.get("needs_exchange") and deferred and feedback:
            # A later reply may displace incidental exchanges. Require the exact
            # topic source to remain present in both independently checked views.
            prior_ids = set(feedback[2]["sources"])
            if option.get("terms"):
                if not match or _source_ids([match])[0] not in prior_ids.intersection(refs):
                    continue
            elif not prior_ids <= set(refs):
                continue
        # New evidence can lead to contact again. A clock tick, a restart or
        # crossing midnight cannot on its own keep reviving an old idea.
        trigger = refs[0] if refs and not (project or planning) else ""
        revision = view["project"]["recent_local_commits"][0]["revision"] if project else facts_proof(moment["facts"], False)
        if planning:
            # A new chat or date alone cannot keep reopening the same work.
            revision = canonical_sha256([view.get("board_dates", []), view["board"].get("focus_items", [])])
        if feedback and feedback[1] == "dismiss" and feedback[2].get("revision") == revision:
            continue
        if feedback and (deferred or feedback[1] == "resume"):
            trigger = feedback[3] if deferred or project or planning else trigger
        key = {"episode": canonical_sha256([owner, scope, revision, trigger]), "sources": refs, "project": project,
               "facts": proof, "scope": scope, "topic": canonical_sha256(topic_for(option))}
        if feedback:
            key["response"] = feedback[3]
        key["revision"] = revision
        key["topic_binding"] = topic_binding
        if deferred:
            key["deferred"] = True
        key["until"] = until
        key["answers"] = [s.get("exchange_hash") for s in context["sources"]]
        result.append((key, context))
    return tuple(result)


def _private_snapshot_key():
    from eva.bootstrap.private_followup import guest_present
    if guest_present():
        return None
    path = os.environ.get("EVA_FAMILY_LIFE_FILE")
    return hashlib.sha256(Path(path).read_bytes()).digest() if path else b""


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

    def draft_signal(self, now, *, live=False):
        """One current, dated owner-selected change. No chat, reminder or pinned note."""
        if live:
            self.refresh(now)
        snapshot = self._snapshot
        if not snapshot:
            return None
        active = self.bindings(now)
        signals = []
        for binding, data in snapshot[1]:
            if binding not in active or binding.get("deferred") or not data:
                continue
            moment = data["family_moment"]
            facts = moment["facts"]
            if binding.get("project"):
                rows = facts.get("project", {}).get("recent_local_commits", [])[:1]
                kind, timestamp = "project", "at"
            elif moment.get("prepare"):
                rows = facts.get("board", {}).get("focus_items", [])
                kind, timestamp = "focus", "updated"
            else:
                continue
            for row in rows:
                try:
                    at = datetime.fromisoformat(row[timestamp])
                    if at.tzinfo is None or not timedelta(0) <= now - at <= timedelta(days=3):
                        continue
                except (KeyError, ValueError, TypeError, OverflowError):
                    continue
                item = {"source": kind, "item": dict(row), "is_execution_permission": False}
                if kind == "project":
                    item["project"] = {k: facts["project"][k] for k in ("project_id", "name", "branch")}
                proof = canonical_sha256([binding["scope"], item])
                signals.append((at.astimezone(UTC).isoformat(), proof, item))
        if not signals or not self._current(snapshot, now):
            return None
        return max(signals, key=lambda x: (x[0], x[1]), default=None)

    def context(self, binding, now, *, live=False):
        if live or not self._snapshot:
            self.refresh(now)
        snapshot = self._snapshot
        if not snapshot or binding not in self.bindings(now) or not self._current(snapshot, now):
            return None
        return next((data for key, data in snapshot[1] if key == binding), None)
