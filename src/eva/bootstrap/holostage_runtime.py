"""Foreground Owner Stage & Cast V2 Conversation Tools for Eva HoloStage."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Callable

from eva.adapters.local_tokenizer import native_text

from eva.adapters.connectors.holostage_speech import HoloStageSpeechBridge
from eva.adapters.model.holostage_vision import HoloStageVisionBridge
from eva.application.cast_v2_protocol import query_or_launch_approved_cast_device
from eva.application.conversation import (
    ConversationActionReceipt,
    ConversationConflict,
    ConversationToolDescriptor,
)
from eva.contracts.base import JsonValue
from eva.application.holostage import (
    PRIVATE_STAGE_CARD_KINDS,
    VALID_STAGE_CARD_KINDS,
    resolve_stage_manager,
)

MANAGE_HOLOSTAGE = ConversationToolDescriptor(
    name="manage_holostage",
    description=(
        "Foreground HoloStage control (Dutch/English). For 'laat jezelf zien', 'kom op de tv', cast or show on "
        "Chromecast/Google TV use cast_stage directly, never start_digital_work. Set target_device for a named "
        "screen/room (e.g. woonkamer, DIW7022, overkapping, schuur). Include animation_effect and optional title, "
        "body_nl, items in one call. Use stage_show for gestures, conjure_card for cards or leaderboards, "
        "dismiss_cards for full-screen Eva, shopping_add for groceries, speak_on_stage for connected screens, "
        "status for inspection."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "operation": {
                "type": "string",
                "enum": [
                    "status",
                    "conjure_card",
                    "stage_show",
                    "dismiss_cards",
                    "shopping_add",
                    "cast_stage",
                    "speak_on_stage",
                ],
            },
            "card_kind": {
                "type": ["string", "null"],
                "enum": [
                    "shopping_list",
                    "household_today",
                    "home_overview",
                    "visitors_review",
                    "custom_spotlight",
                    "all",
                    None,
                ],
            },
            "animation_effect": {
                "type": ["string", "null"],
                "enum": [
                    "aurora_reveal",
                    "celebration",
                    "cinema_spotlight",
                    "pulse_energy",
                    "wave_greeting",
                    None,
                ],
            },
            "card_theme": {
                "type": ["string", "null"],
                "enum": ["spotlight", "leaderboard", "climate", "celebration", "aurora", None],
            },
            "target_device": {"type": ["string", "null"], "maxLength": 120},
            "approve_device": {"type": ["boolean", "null"]},
            "title": {"type": ["string", "null"], "maxLength": 96},
            "body_nl": {"type": ["string", "null"], "maxLength": 800},
            "items": {
                "type": ["array", "null"],
                "items": {"type": "string", "maxLength": 140},
                "maxItems": 16,
            },
            "spoken_greeting": {"type": ["string", "null"], "maxLength": 600},
        },
        "required": ["operation"],
        "additionalProperties": False,
    },
    completion_guidance=(
        "Report the verified outcome in one Dutch sentence. For device_offline explain the screen did not respond "
        "and may be asleep or off."
    ),
)


class HoloStageConversationActions:
    """Owner-authorized foreground HoloStage & Cast V2 actions for messaging and voice."""

    supports_indexed_steps = True
    action_names = (MANAGE_HOLOSTAGE.name,)

    def __init__(self, runtime_loader: Callable[[], Any]) -> None:
        self._runtime_loader = runtime_loader

    _resolve_manager = staticmethod(resolve_stage_manager)

    def available_for(self, turn: Any) -> bool:
        runtime = self._runtime_loader()
        if runtime is None or getattr(turn, "project_id", None) is not None:
            return False
        if getattr(turn.audience, "kind", None) != "private_person":
            return False
        conv_id = str(getattr(turn, "conversation_id", ""))
        if conv_id.startswith("household:") or ":-" in conv_id:
            return False
        service = getattr(runtime, "_delegated_work_owner_service", None)
        if service is not None:
            return bool(service.available_for(turn))
        owner_id = getattr(runtime, "_dashboard_owner_principal_id", None)
        return bool(owner_id and getattr(turn, "principal_id", None) == owner_id)

    def active_context(self, turn: Any) -> tuple[str, ...]:
        if not self.available_for(turn):
            return ()
        runtime = self._runtime_loader()
        if runtime is None:
            return ()
        try:
            mgr = self._resolve_manager(runtime)
            raw_ts = getattr(turn, "occurred_at", None) or getattr(turn, "received_at", None)
            if isinstance(raw_ts, str) and raw_ts.strip():
                now = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00")).astimezone(UTC).replace(microsecond=0)
            elif isinstance(raw_ts, datetime):
                now = raw_ts.astimezone(UTC).replace(microsecond=0)
            else:
                now = datetime.now(UTC).replace(microsecond=0)
            if mgr.biometrics.is_privacy_shield_active(now=now)[0]:
                mgr.clear_ephemeral_visual_context()
                return ()
            items: list[str] = []
            vis_ctx = mgr.get_ephemeral_visual_context(now=now)
            if vis_ctx is not None:
                items.append(
                    f"Actief live camerabeeld op HoloStage ({vis_ctx['source_label']}, "
                    f"{vis_ctx['age_seconds']}s geleden getoond, niet opgeslagen): {vis_ctx['summary_nl']}"
                )
            conv_id = str(getattr(turn, "conversation_id", ""))
            if conv_id.startswith(("voice:", "dashboard:")):
                conjured = mgr.conversation_card_names(now=now)
                if conjured:
                    items.append(f"Zichtbare hologramkaarten op Eva HoloStage: {', '.join(str(c) for c in conjured)}.")
            if items and mgr.biometrics.is_privacy_shield_active(now=now)[0]:
                mgr.clear_ephemeral_visual_context()
                return ()
            return tuple(items)
        except Exception:
            return ()

    def pending(self, turn: Any, *, step_index: int = 0) -> None:
        _ = (turn, step_index)
        return None

    def conversation_instructions(self, turn: Any, available_names: tuple[str, ...]) -> tuple[str, ...]:
        if MANAGE_HOLOSTAGE.name not in available_names or not self.available_for(turn):
            return ()
        return (
            "Gebruik voor tv-weergave direct manage_holostage(operation='cast_stage'). Voor actuele standen "
            "of andere live gegevens eerst search_public_info(answer_directly=false), daarna in dezelfde beurt "
            "cast_stage met animation_effect='cinema_spotlight', title, body_nl en items.",
        )

    def contact_reply_allowed(self, turn: Any, receipt: ConversationActionReceipt) -> bool:
        return receipt.call.name in self.action_names and self.available_for(turn)

    def reply_guard(self, turn: Any, receipts: tuple[ConversationActionReceipt, ...]):
        if not any(r.call.name in self.action_names for r in receipts):
            return None

        def _guard(text: str) -> str:
            if not self.available_for(turn):
                raise ConversationConflict("HoloStage control requires private owner authority")
            return text

        return _guard

    def execute(self, turn: Any, call: Any, *, step_index: int = 0) -> ConversationActionReceipt:
        _ = step_index
        if call.name not in self.action_names or not self.available_for(turn):
            raise ConversationConflict("HoloStage control requires private owner authority")

        runtime = self._runtime_loader()
        service = getattr(runtime, "_delegated_work_owner_service", None)
        if service is not None:
            service.validate_authority(turn)

        args = call.arguments if isinstance(call.arguments, dict) else {}
        native = native_text()
        op = native.stage_operation_name(args, MANAGE_HOLOSTAGE.input_schema["properties"])
        mgr = self._resolve_manager(runtime)
        now = datetime.now(UTC).replace(microsecond=0)
        try:
            output: dict[str, JsonValue] = native.stage_operation(
                mgr, args, op, now, VALID_STAGE_CARD_KINDS, PRIVATE_STAGE_CARD_KINDS,
                query_or_launch_approved_cast_device,
            )
        except (ValueError, PermissionError) as exc:
            output = {"status": "rejected", "reason": str(exc)}
        return ConversationActionReceipt(call, output)


__all__ = [
    "HoloStageConversationActions",
    "HoloStageSpeechBridge",
    "HoloStageVisionBridge",
    "MANAGE_HOLOSTAGE",
]
