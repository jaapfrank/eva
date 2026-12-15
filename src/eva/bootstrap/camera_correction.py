"""Resolve Telegram corrections against the original camera delivery, after admission."""
from __future__ import annotations

from datetime import datetime, UTC
import re
import sqlite3

from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.bootstrap.family_life import _member
from eva.bootstrap.private_followup import guest_present
from eva.operations.camera_photo_receipts import (
    is_camera_photo_marker, has_recent_camera_photo, lookup_camera_photo, resident_id,
)

_EXPIRED = ("Ik kan dit bericht niet meer aan de oorspronkelijke camerafoto koppelen. "
            "Ik heb geen gezicht aangepast.")
_CLARIFY = ("Wie staat er op deze foto? Kies ‘Beantwoorden’ op de oorspronkelijke foto "
            "en geef één naam of zeg ‘dat ben ik’.")
_DIRECT = re.compile(r"(?:(?:dat|dit|die|het|hij|zij|ze) (?:is|was)|op (?:de|deze|die) foto (?:staat|stond)) (.+)")


def _words(text):
    return " ".join(text.casefold().split()).strip(" .!,…")


def _target(text, people, sender):
    """Only whole, affirmative answers. No fuzzy matching of names or inference from a scene."""
    words = _words(text)
    if "?" in words or len(words) > 160:
        return None
    words = re.sub(r"^(?:(?:nee|neen|fout|eva)[,!. ]+)+", "", words)
    words = re.sub(r"^(?:(?:dat|dit|het) (?:was|is) )?[\w '’-]+ niet[,!.]+ (?=(?:dat|dit|het) (?:is|was|ben) )", "", words)
    words = re.sub(r"^(dat ben ik|dit ben ik|dat was ik|dit was ik), niet [\w '’-]+$", r"\1", words)
    if words in {"ik", "mij", "dat ben ik", "dit ben ik", "dat was ik", "dit was ik", "ik ben het", "die ben ik"}:
        return sender
    words = re.sub(r"^(?:dat is |dit is |het is )?niet [\w '’-]+,? maar ", "", words)
    found = _DIRECT.fullmatch(words)
    name = found[1].strip() if found else words
    matches = [p for p in people if p.get("status") == "active" and p.get("role") != "gast"
               and _words(p.get("display_name", "")) == name]
    return matches[0] if len(matches) == 1 else None


def correction(runtime, turn):
    if (turn.audience.kind != "private_person" or turn.project_id is not None
            or not re.fullmatch(r"telegram:[1-9]\d*", turn.conversation_id)):
        return None
    quote = turn.reply_context
    if not quote:
        # Never choose the most recent photo to write to. A correction without a reply
        # can only lead to a request for the specific original message.
        if not re.match(r"^(?:nee[,! ]+|(?:dat|dit|die|het) (?:was|is|ben) )", _words(turn.text)):
            return None
    elif not is_camera_photo_marker(quote.text) or quote.selection:
        return None
    try:
        now = datetime.now(UTC)
        if guest_present():
            return "In de gastmodus wijzig ik geen gezichtsprofielen." if quote else None
        member = _member(runtime, turn.principal_id, now, turn)
        if not member or member[3] != turn.conversation_id:
            return _EXPIRED if quote else None
        root, principal, _, alias, binding = member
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
        if not quote:
            if target and has_recent_camera_photo(chat, member_id=mid, now=now):
                return "Wil je met ‘Beantwoorden’ op de foto zelf reageren? Dan weet ik precies welk beeld je bedoelt."
            return None
        if not target:
            if "?" in turn.text:
                return None
            if re.search(r"\bniet\b|\bklopt niet\b|^nee\b", _words(turn.text)):
                return "Ik heb nog niets gewijzigd. " + _CLARIFY
            if len(turn.text.split()) <= 4 or _DIRECT.fullmatch(_words(turn.text)):
                return "Ik heb niets aangepast. " + _CLARIFY
            return None
        if sender.get("role") != "gezinshoofd" or str(runtime._dashboard_owner_principal_id) != principal:
            return "Alleen het gezinshoofd kan deze foto aan een gezichtsprofiel koppelen."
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
        from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore
        try:
            result = LocalFaceEnrollmentStore(root).enroll_correction(
                stored[1], person_or_member_id=target["member_id"])
        except ValueError:
            return ("Op deze foto kan ik niet één gezicht betrouwbaar aan die naam koppelen. "
                    "Ik heb niets aangepast. Heb je een scherper beeld met alleen die persoon?")
        if result.get("ok") and result["member_id"] == target["member_id"]:
            try:
                # The ring may have rolled over. Do not revive a frame or extend its lifetime.
                with ring._locked():
                    rows = ring._load_entries_unlocked(now=datetime.now(UTC))
                    for row in rows:
                        if row["image_sha256"] == stored[0]["image_sha256"]:
                            row["scene_description"] = f"Naam op deze foto gecorrigeerd door het gezinshoofd. {result['display_name']}."
                            ring._save_entries_unlocked(rows)
                            break
            except (OSError, KeyError, ValueError):
                return f"Het profiel van {result['display_name']} is bijgewerkt. Bij de oude foto kan nog de eerdere naam staan."
            return f"Dank je, ik heb deze foto bij {result['display_name']} opgeslagen en de herkenning gecontroleerd."
    except (OSError, sqlite3.Error, ValueError, LookupError, TypeError, RuntimeError, AttributeError):
        if not quote:
            return None
    return "Ik kon de wijziging van het gezichtsprofiel niet bevestigen. Bewaar deze foto om het opnieuw te proberen."
