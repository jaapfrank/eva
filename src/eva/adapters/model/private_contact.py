"""Instructions for the existing private contact path. Never select tools here."""

import os
from pathlib import Path
from typing import Any

from eva.adapters.local_tokenizer import native_text
from eva.application.character_style import public_style
from eva.application.conversation import IdentityProfile, RecentConversationMessage

DIRECT_REPLY = (
    "Ga in op wat de ander nú bedoelt. Bij een losse gedachte, advies of uitleg is je antwoord het resultaat. "
    "Schrijf een gevraagde tekst hier meteen uit. Een concept is geen verzoek om iets op te slaan of te versturen. "
    "Gebruik alleen een tool voor ontbrekende informatie of een gevraagde handeling buiten het antwoord. "
    "Een begroeting, voorbeeld of oud plan start geen werk. "
)

FIRST_CHOICE = (
    "Antwoord direct als je genoeg weet. Ontbreekt persoonlijke geschiedenis, een voorkeur, relatie, correctie "
    "of afspraak die het antwoord of de actie bepaalt? Gebruik dan eerst search_personal_memory met één gerichte "
    "zoekterm. Doe dit ook als iemand vraagt wat die eerder zei of koos en dat ontbreekt. Verzin niets. "
    "Voor een opgegeven periode voeg je aan de zoekterm since:JJJJ-MM-DD en before:JJJJ-MM-DD toe "
    "(lokale dagen, einddatum exclusief). Dit begrenst alleen privégesprekken. Controleer de datum van losse feiten. "
    "Controleer achterhaalde informatie en voer een nog gevraagde stap uit met de passende tool."
)


def shared_tone(read_cached, scene: str = "guest") -> str:
    """A shared audience gets only predefined direction. Never read a private profile here."""
    directory = os.getenv("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
    if not directory:
        return ""
    tone = public_style(Path(directory), read_cached, scene)
    return f" {tone} " if tone else ""


def spoken_message(text: str) -> str:
    return native_text().contact_spoken(text)


def conversation_prompt(turn) -> str:
    return native_text().contact_prompt(turn)


def reference_focus(turn, recent, available=()) -> str:
    return native_text().contact_reference(turn, recent, available)


def screen_history(recent, prompt):
    """Reuse the current display instructions for earlier, identically framed turns."""
    from dataclasses import replace
    from eva.application.direct_contact import screen_frame

    current = screen_frame(prompt)
    if not current or not current[0]:
        return recent
    rows = []
    for item in recent:
        if item.role in ("Gebruiker", "user") and item.source_turn_sha256:
            frame = screen_frame(item.text)
            if frame and frame[0] == current[0]:
                item = replace(item, text=frame[1] + frame[2])
        rows.append(item)
    return tuple(rows)


def contact_context(memory, recent, *, compact: bool, private: bool, indexed: bool):
    """Project the current person once, retaining full evidence on explicit recall."""
    from dataclasses import replace
    from eva.application.conversation import DEFERRED_MEMORY_PROJECTION
    from eva.application.human_understanding import person_projection

    person, projected_ids = person_projection(memory)
    person.pop("contract", None)
    deferred = memory.recall.projection_version == DEFERRED_MEMORY_PROJECTION
    evidence = memory
    if indexed and deferred:
        # The validated entry already has the observation, date and source hashes.
        ids = {row["fact_id"] for row in person["entries"] if row["kind"] == "native_observation"}
        ids.intersection_update(projected_ids)
        if ids:
            evidence = replace(memory, confirmed_facts=tuple(
                fact for fact in memory.confirmed_facts if fact.fact_id not in ids
            ))
    remembered, context = native_text().prompt_recall(evidence, projected_ids, person, compact, recent)
    memories = render_memory(remembered, deferred, private)
    if evidence is not memory:
        memories += "\nPatronen zijn voorlopig. Controleer de oorspronkelijke bron via search_personal_memory als het antwoord ervan afhangt."
    style = memory.style_mirror.strip() if memory.style_mirror else ""
    mirror = f"Duurzame stijlspiegel (afgeleid; verse correcties gaan voor):\n{style}\n\n" if style else ""
    return person, context, remembered, memories, mirror


def render_memory(remembered: list[str], memory_deferred: bool, private_dialogue: bool) -> str:
    return native_text().contact_memory(remembered, memory_deferred, private_dialogue)


def social_reply(
    identity: IdentityProfile,
    *,
    identity_rules: str,
    live_style: str,
    style_mirror: str,
    recent: str,
    remembered: list[str],
    person_context: dict[str, Any],
    self_context: tuple[str, ...],
    greeting: bool = False,
    preference_hint: str | None = None,
) -> str:
    return native_text().contact_reply(
        identity, identity_rules, live_style, style_mirror, recent, remembered, person_context,
        self_context, greeting, preference_hint,
    )


def moment(text: str) -> str:
    return native_text().contact_moment(text)


def conversation_scene(turn, *, guest: bool, social: bool, after_action: bool) -> str:
    return native_text().contact_scene(turn, guest, social, after_action, False)


def reply_scene(text: str, *, social: bool, after_action: bool) -> str:
    return native_text().contact_scene(text, False, social, after_action, True)


def response_cue(scene: str, recent: tuple[RecentConversationMessage, ...], *, social: bool,
                 after_action: bool = False) -> str:
    return native_text().contact_cue(scene, recent, social, after_action)


def tone_examples(examples: object, scene: str) -> list[str]:
    return native_text().contact_examples(examples, scene)
