"""Model descriptions for the host's optional, private durable-goal provider."""

from eva.application.conversation import ConversationActionReceipt

CREATE = "create_bounded_durable_goal"
CANCEL = "cancel_active_durable_goal"


def _text(maximum: int) -> dict[str, object]:
    return {"type": "string", "minLength": 1, "maxLength": maximum}


def tool(name: str, description: str, /, **properties: dict) -> dict:
    return {
        "name": name, "description": description, "strict": True, "type": "function",
        "parameters": {
            "type": "object", "additionalProperties": False,
            "properties": properties, "required": list(properties),
        },
    }


def goal_tools() -> dict:
    """Describe the configured store's exact inputs. This grants no authority."""
    pivot = {
        "type": "object", "additionalProperties": False,
        "properties": {
            "instruction": _text(2000), "suitability_field": _text(120), "unsuitable_value": _text(240),
        },
        "required": ["instruction", "suitability_field", "unsuitable_value"],
    }
    return {
        CREATE: tool(
            CREATE,
            "Plan alleen een expliciet gevraagde vervolgactie bij één controleerbare voorwaarde. "
            "Gebruik het exacte object, veld en verwachte antwoord, met precies één deadline "
            "in UTC binnen zeven dagen. Gebruik alleen een opgegeven, ingestelde ontvanger. "
            "Laat pivot null tenzij de gebruiker zelf een voorwaardelijk alternatief koos.",
            delivery_recipient=_text(160), description=_text(1200), primary_instruction=_text(2000),
            wake_deadline={"type": "string", "pattern": r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$"},
            wake_resource=_text(240), wake_field=_text(120), wake_expected_value=_text(240),
            pivot={"anyOf": [pivot, {"type": "null"}]},
        ),
        CANCEL: tool(
            CANCEL, "Annuleer alleen op uitdrukkelijk verzoek de enige actieve afspraak van de aanvrager.",
            reason=_text(240),
        ),
    }


def goal_guidance(receipt: ConversationActionReceipt) -> str:
    status = receipt.output.get("status")
    if receipt.call.name == CANCEL and status in ("cancelled", "verified"):
        return "De actieve afspraak is duurzaam geannuleerd. Meld alleen die annulering."
    if receipt.call.name == CREATE and status in ("waiting", "verified"):
        return (
            "De afspraak en precies één wake-conditie staan nu duurzaam vast. "
            "Beweer niet dat het werk al klaar of afgeleverd is. Beschrijf kort waarop je wacht en "
            "vraag de gebruiker niet om later opnieuw dezelfde opdracht te geven."
        )
    return "Noem alleen de aangetoonde status van de afspraak. Claim geen uitvoering of aflevering zonder bewijs."
