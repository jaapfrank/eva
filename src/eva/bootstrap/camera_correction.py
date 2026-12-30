"""Resolve Telegram corrections against the original camera delivery, after admission."""
from __future__ import annotations

from datetime import datetime, UTC
import re
import sqlite3

from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
from eva.adapters.local_tokenizer import native_text
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.bootstrap.family_life import _member
from eva.bootstrap.private_followup import guest_present
from eva.operations.camera_photo_receipts import (
    is_camera_photo_marker, has_recent_camera_photo, lookup_camera_photo, resident_id,
)

_EXPIRED = "Ik kan de oorspronkelijke foto niet meer controleren. Ik heb niets aangepast."
_CLARIFY = "Wie staat er op de foto?"


class _PhotoUnavailable(PermissionError):
    """The owner or the original image is no longer verifiable."""


def _visitor(text):
    return native_text().camera_visitor(text)


def _label_photo(ring, stored, name, require_current):
    """Update only a surviving frame and retain its original expiry."""
    with ring._locked():
        rows = ring._load_entries_unlocked(now=datetime.now(UTC))
        for row in rows:
            if row["image_sha256"] == stored[0]["image_sha256"]:
                require_current()
                label = f"Naam op deze foto gecorrigeerd door het gezinshoofd. {name}."
                if row.get("scene_description") != label:
                    row["scene_description"] = label
                    ring._save_entries_unlocked(rows)
                return True
    return False


def _words(text):
    return " ".join(text.casefold().split()).strip(" .!,…")


def _target(text, people, sender):
    """Only whole, affirmative answers. No fuzzy matching of names or inference from a scene."""
    return native_text().camera_target(text, people, sender)


def correction(runtime, turn, *, offer=None, confirmation=None):
    if (turn.audience.kind != "private_person" or turn.project_id is not None
            or not re.fullmatch(r"telegram:[1-9]\d*", turn.conversation_id)):
        return None
    intent = native_text().camera_response(turn.text)
    quote = turn.reply_context
    if confirmation is not None:
        quote = confirmation.photo
    elif quote is None and not intent["possible"]:
        return None
    if quote is not None and (not is_camera_photo_marker(quote.text) or quote.selection):
        return None
    try:
        now = datetime.now(UTC)
        if guest_present():
            return "In de gastmodus onthoud ik geen nieuwe gezichten." if quote else None
        member = _member(runtime, turn.principal_id, now, turn)
        if not member or member[3] != turn.conversation_id:
            return _EXPIRED if quote else None
        root, principal, _, alias, binding = member[:5]
        chat = alias.split(":")[1]
        status = HouseholdHeadSettings(root).status(now=now)
        mid = resident_id(status, chat)
        if mid is None:
            return _EXPIRED if quote else None
        sender = next((p for p in status["members"] if p.get("member_id") == mid
                       and p.get("principal_id") == principal and str(p.get("principal_binding_id")) == binding), None)
        if not sender:
            return _EXPIRED if quote else None
        target = _target(turn.text, status["members"], sender)
        visitor = intent["visitor"]
        if confirmation is not None:
            if confirmation.binding != (mid, binding) or sender.get("role") != "gezinshoofd":
                return _EXPIRED
            target, visitor = None, (confirmation.label, True)
        if not quote:
            if not (target or visitor) or intent["short"]:
                return None
            from eva.operations.camera_photo_receipts import adjacent_camera_photo
            quote = adjacent_camera_photo(turn.message_id, member_id=mid, now=now, occurred_at=turn.occurred_at)
            if not quote:
                if ((visitor or intent["linked"])
                        and has_recent_camera_photo(chat, member_id=mid, now=now)):
                    return "Welke foto bedoel je? Tik bij die foto op ‘Beantwoorden’."
                return None
        if not target and not visitor:
            if "?" in turn.text:
                return None
            if intent["negative"]:
                return "Ik heb de naam nog niet aangepast. " + _CLARIFY
            if intent["clarify"]:
                return "Ik heb niets aangepast. " + _CLARIFY
            return None
        if sender.get("role") != "gezinshoofd" or str(runtime._dashboard_owner_principal_id) != principal:
            return "Alleen het gezinshoofd mag de naam bij deze foto aanpassen."
        if not re.fullmatch(re.escape(alias) + r":[1-9]\d*", quote.source_ref):
            return _EXPIRED
        ring = CameraSnapshotRingBuffer()
        ident = lookup_camera_photo(quote.source_ref, member_id=mid, marker=quote.text,
                                    photo_root=ring.directory, occurred_at=quote.occurred_at)
        if not ident:
            return _EXPIRED
        stored = ring.get_snapshot(ident, now=now)
        if not stored or stored[0]["snapshot_id"] != ident:
            return _EXPIRED

        def validate_new_member(current):
            # Also called under the household lock. Read the supplied state,
            # never re-enter HouseholdHeadSettings.status() or the photo lock.
            if (str(runtime._dashboard_owner_principal_id) != principal
                    or resident_id(current, chat) != mid or not any(
                    row.get("member_id") == mid and row.get("principal_id") == principal
                    and str(row.get("principal_binding_id")) == binding and row.get("role") == "gezinshoofd"
                    and row.get("status") == "active" and str(row.get("telegram_user_id")) == chat
                    for row in current["members"])
                    or lookup_camera_photo(quote.source_ref, member_id=mid, marker=quote.text,
                        photo_root=ring.directory, occurred_at=quote.occurred_at) != ident
                    or guest_present()):
                raise _PhotoUnavailable

        def require_current():
            at = datetime.now(UTC)
            if guest_present() or _member(runtime, turn.principal_id, at, turn) != member:
                raise _PhotoUnavailable
            validate_new_member(HouseholdHeadSettings(root).status(now=at))

        if visitor:
            from eva.operations.face_profile_binding import FaceDirectory
            label, remember = visitor
            # A shortened name may refer to a visitor already stored with a relationship.
            # Do not create a duplicate or assign it if more than one person matches.
            label = native_text().camera_known(label, remember, target is not None, status["members"])
            if label is None:
                return "Wie bedoel je precies? Ik ken meerdere mensen met die naam."
            try:
                known = FaceDirectory(status).lookup(label)
            except ValueError:
                return "Ik ken meerdere mensen met die naam. Wie bedoel je precies?"
            if known is not None:
                if (_words(known["display_name"]) != _words(label) or known.get("status") != "active"
                        or known.get("role") == "gast" or (remember and known.get("role") != "bekende")):
                    return "Die naam is al in gebruik. Ik heb niets aangepast."
                if remember:
                    return f"{known['display_name']} staat al bij mijn bekenden. Ik heb niets aangepast."
                target = known
        from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore, VisitorConflict
        store = LocalFaceEnrollmentStore(root)
        if visitor and target is None:
            label, remember = visitor
            if not remember:
                if not _label_photo(ring, stored, label, require_current):
                    return _EXPIRED
                if offer is not None:
                    offer(quote, label, (mid, binding))
                return f"Ik heb {label} bij de foto gezet. Zal ik dit gezicht ook onthouden?"
            try:
                result = store.enroll_new_visitor(stored[1], display_name=label, revalidate=require_current,
                                                  validate_new_member=validate_new_member)
            except (VisitorConflict, ValueError) as error:
                if not _label_photo(ring, stored, label, require_current):
                    return _EXPIRED
                reason = ("Dit gezicht lijkt te veel op iemand die ik al ken." if isinstance(error, VisitorConflict)
                          else "Om het gezicht te onthouden heb ik een scherpe foto van één persoon nodig.")
                return f"Ik heb {label} alleen bij deze foto gezet. " + reason
            if not _label_photo(ring, stored, label, require_current):
                return "Ik kan de foto niet meer controleren. Controleer het profiel bij Instellingen."
            if result.get("ok") and result.get("display_name") == label and result.get("role") == "bekende":
                return f"Ik heb {label} onthouden. Ik herken dit gezicht nu op de foto."
            return "De naam staat bij de foto. Ik weet nog niet of ik het gezicht nu herken."
        if target is None:
            return _CLARIFY
        try:
            result = store.enroll_correction(stored[1], person_or_member_id=target["member_id"],
                                             revalidate=require_current)
        except ValueError:
            return ("Ik kan op deze foto niet goed zien wie je bedoelt. Ik heb niets aangepast. "
                    "Heb je een scherpe foto van alleen die persoon?")
        if result.get("ok") and result["member_id"] == target["member_id"]:
            try:
                if not _label_photo(ring, stored, result["display_name"], require_current):
                    return "Ik kan de foto niet meer controleren. Controleer het profiel bij Instellingen."
            except _PhotoUnavailable:
                raise
            except (OSError, KeyError, ValueError):
                require_current()
                return f"Ik herken {result['display_name']} nu op deze foto. Er kan nog een oude naam bij staan."
            if result["member_id"] == mid:
                return f"Dank je, {result['display_name']}! Ik herken je nu op deze foto."
            return f"Dank je! Ik herken {result['display_name']} nu op deze foto."
    except _PhotoUnavailable:
        return "Ik kan de oorspronkelijke foto of je toestemming niet meer controleren."
    except (OSError, sqlite3.Error, ValueError, LookupError, TypeError, RuntimeError, AttributeError):
        if not quote:
            return None
    return "Ik kan nu niet nagaan of ik dit gezicht heb onthouden."
