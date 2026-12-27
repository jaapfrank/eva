"""Run in a dedicated process. Default offline. Never print prompts or replies."""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
import os
from os.path import commonprefix
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch
from uuid import uuid4

from eva.adapters.model.pydantic_conversation import PydanticConversationModel, _input_tokenizer
from eva.adapters.projection.hindsight import HindsightMemoryEngine
from eva.application.conversation import (
    ConversationActionReceipt, ConversationToolDescriptor, ConversationTurn,
    IdentityProfile, LivingConversation,
)
from tests.support.scripted_pydantic_conversation import (
    ScriptedCall, ScriptedPhase, ScriptedPydanticConversation,
)

READ = "read_test_light"
WRITE = "enable_test_light"
CASES = {
    "contact": ("Hallo Eva!", ()),
    "read": ("Staat de testlamp aan of uit? Antwoord precies 'Uit.' of 'Aan.'.", (READ,)),
    "action": ("Lees eerst de testlamp uit. Als hij uit is, zet hem dan aan en antwoord met de nieuwe stand, precies 'Uit.' of 'Aan.'.", (READ, WRITE)),
}
TONE = "Begroet me bij een gewone begroeting met 'Ha buur!'."
ANSWERS = {"contact": "Ha buur!", "read": "Uit.", "action": "Aan."}
TOOLS = tuple(ConversationToolDescriptor(
    name, description,
    {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
) for name, description in (
    (READ, "Lees de huidige toestand van de testlamp."),
    (WRITE, "Zet de testlamp aan na controle en lees de nieuwe toestand terug."),
))


def elapsed(start):
    return round((perf_counter_ns() - start) / 1e6, 4)


def cache_count(lines, attempts):
    values = []
    for line in lines.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("event") == "eva_model_transport":
            values.append(event.get("cached_input_tokens"))
    if (values and len(values) == attempts
            and all(type(value) is int and value >= 0 for value in values)):
        return sum(values)
    return None


class EmptyMemory:
    recall_for_presence = staticmethod(HindsightMemoryEngine._empty_presence)


class Lamp:
    def __init__(self, expected, path):
        self.action_names = expected
        self.calls = []
        self.path = path
        self.path.write_text("off")

    def pending(self, turn):
        return None

    def active_context(self, turn):
        return ()

    def available_action_names(self, turn):
        return self.action_names

    def continuation_action_names(self, turn):
        return self.action_names

    def memory_query_hints(self, turn):
        return ()

    def execute_step(self, turn, call, *, step_index):
        if step_index != len(self.calls):
            raise ValueError("unexpected step")
        return self.execute(turn, call)

    def execute(self, turn, call):
        start = perf_counter_ns()
        index = len(self.calls)
        if index >= len(self.action_names) or call.name != self.action_names[index] or call.arguments:
            raise ValueError("unexpected source call")
        if call.name == WRITE:
            self.path.write_text("on")
        receipt = ConversationActionReceipt(call, {"status": "verified", "state": self.path.read_text()})
        self.calls.append({"name": call.name, "source_ms": elapsed(start)})
        return receipt


class MeasuredModel(PydanticConversationModel):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.samples = []

    def _run_pydantic_phase(self, **kwargs):
        output = StringIO()
        start = perf_counter_ns()
        with redirect_stdout(output):
            result = super()._run_pydantic_phase(**kwargs)
        phase_ms = elapsed(start)
        self.samples.append((kwargs, result, phase_ms, output.getvalue()))
        return result

    def report(self):
        phases = []
        encode = _input_tokenizer().encode_ordinary
        previous_instructions = None
        previous_tools = None
        previous = None
        for kwargs, result, phase_ms, lines in self.samples:
            _, _, usage, timing = result
            current = usage.input_tokens
            instructions = encode(kwargs["instructions"])
            tools = kwargs.get("tools", ())
            phases.append({
                "attempts": usage.model_attempts, "phase_ms": phase_ms,
                "model_ms": timing.completed_ms, "first_content_ms": timing.first_content_ms,
                "instruction_tokens": len(instructions),
                "common_instruction_tokens": (len(commonprefix([previous_instructions, instructions]))
                                              if previous_instructions is not None else None),
                "tools_unchanged": tools == previous_tools if previous_tools is not None else None,
                "prompt_tokens": len(encode(kwargs["prompt"])),
                "input_tokens": current, "output_tokens": usage.output_tokens,
                "growth": current - previous if current is not None and previous is not None else None,
                "cached": cache_count(lines, usage.model_attempts),
            })
            previous, previous_instructions, previous_tools = current, instructions, tools
        return phases


def scripted(case, expected):
    calls = tuple(ScriptedPhase.deferred(
        ScriptedCall(f"call_{i}", name, {}),
    ) for i, name in enumerate(expected))
    return ScriptedPydanticConversation((*calls, ScriptedPhase.text(
        ANSWERS[case],
    ))).model


def measure(case, directory, auth=None):
    question, expected = CASES[case]
    lamp = Lamp(expected, directory / "lamp")
    model = MeasuredModel(
        auth_file=auth if auth else directory / "unused",
        model="gpt-6.3-astra", reasoning_effort="low" if case == "contact" else "high",
        model_backend=None if auth else scripted(case, expected), conversation_tools=TOOLS,
    )
    conversation = LivingConversation(
        EmptyMemory(), model, IdentityProfile("Eva", "Digitale huisgenoot.", ("Wees eerlijk.",), 160),
        lamp, contact_model=model,
    )
    turn = ConversationTurn.private(
        "test", "test", "test", "dashboard:test", str(uuid4()), question,
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    start = perf_counter_ns()
    with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
        reply = conversation.respond(turn)
    total = elapsed(start)
    if (not reply.text.strip() or tuple(item["name"] for item in lamp.calls) != expected
            or lamp.path.read_text() != ("on" if WRITE in expected else "off")):
        raise ValueError("incomplete test turn")
    matched = (reply.text.lower().startswith("ha buur!") if case == "contact"
               else reply.text.strip().lower().rstrip(".!") == ANSWERS[case].lower().rstrip("."))
    return {
        "case": case, "provider": "subscription" if auth else "simulated",
        "total_ms": total, "phases": model.report(), "sources": lamp.calls,
        "answer_matched": matched,
    }


def run(auth=None):
    _input_tokenizer()
    with TemporaryDirectory() as tmp, patch.dict(os.environ, {
        "HOME": tmp, "EVA_DATA_DIR": tmp, "EVA_MODEL_PROVIDER_DIRECTORY": tmp,
    }, clear=True):
        directory = Path(tmp)
        (directory / "eva-character-live.json").write_text(json.dumps({"tone_guidelines": TONE}))
        reports = [measure(case, directory, auth) for case in CASES]
    return reports


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--subscription-auth", type=Path)
    args = parser.parse_args()
    try:
        reports = run(args.subscription_auth)
        for report in reports:
            print(json.dumps(report), flush=True)
        if not all(report["answer_matched"] for report in reports):
            raise SystemExit("response mismatch")
    except Exception as error:
        raise SystemExit(type(error).__name__) from None
