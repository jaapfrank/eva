from __future__ import annotations

import pytest

from eva.application.effect_verification import (
    EffectVerificationError,
    EffectVerificationField,
    EffectVerificationProjection,
)


def _projection() -> EffectVerificationProjection:
    return EffectVerificationProjection(
        (
            EffectVerificationField(
                name="entity",
                expected_source="resource",
                expected_pointer="",
                observed_pointer="/entity_id",
            ),
            EffectVerificationField(
                name="state",
                expected_source="arguments",
                expected_pointer="/desired/state",
                observed_pointer="/state",
            ),
        )
    )


def test_projection_selects_only_declared_expected_and_observed_fields() -> None:
    projection = _projection()
    arguments = {
        "desired": {"state": "on"},
        "provider_hint": "must-not-enter-proof",
    }
    observed = {
        "entity_id": "input_boolean.eva_test",
        "state": "on",
        "untrusted_extra": "ignored",
    }

    assert projection.project_expected(
        "input_boolean.eva_test", arguments
    ) == {"entity": "input_boolean.eva_test", "state": "on"}
    assert projection.project_observed(observed) == {
        "entity": "input_boolean.eva_test",
        "state": "on",
    }
    assert projection.matches(
        resource="input_boolean.eva_test",
        arguments=arguments,
        observed_state=observed,
    )


def test_projection_is_type_exact_and_does_not_trust_lookalikes() -> None:
    projection = EffectVerificationProjection(
        (
            EffectVerificationField(
                name="enabled",
                expected_source="arguments",
                expected_pointer="/enabled",
                observed_pointer="/enabled",
            ),
        )
    )

    assert not projection.matches(
        resource="switch.test",
        arguments={"enabled": True},
        observed_state={"enabled": 1},
    )


def test_projection_authority_round_trips_canonically() -> None:
    projection = _projection()
    assert EffectVerificationProjection.from_authority_payload(
        projection.authority_payload()
    ) == projection


def test_projection_authority_rejects_unknown_expected_source() -> None:
    payload = _projection().authority_payload()
    payload["fields"][0]["expectedSource"] = "provider"
    with pytest.raises(EffectVerificationError, match="expected source"):
        EffectVerificationProjection.from_authority_payload(payload)


@pytest.mark.parametrize(
    "pointer",
    ("missing-leading-slash", "/bad~escape", "/array/01"),
)
def test_invalid_or_noncanonical_pointer_fails_closed(pointer: str) -> None:
    projection = EffectVerificationProjection(
        (
            EffectVerificationField(
                name="state",
                expected_source="arguments",
                expected_pointer="/state",
                observed_pointer=pointer,
            ),
        )
    ) if pointer == "/array/01" else None
    if projection is None:
        with pytest.raises(EffectVerificationError):
            EffectVerificationField(
                name="state",
                expected_source="arguments",
                expected_pointer="/state",
                observed_pointer=pointer,
            )
        return
    with pytest.raises(EffectVerificationError, match="noncanonical array index"):
        projection.project_observed({"array": ["zero", "one"]})


def test_missing_selected_state_fails_closed() -> None:
    with pytest.raises(EffectVerificationError, match="absent object field"):
        _projection().project_observed(
            {"entity_id": "input_boolean.eva_test"}
        )


def test_pointer_escapes_empty_keys_and_object_names_are_not_array_indices() -> None:
    from eva.application.effect_verification import _pointer_tokens, _resolve

    pointer = "/a~1b/~01//01/0"
    assert _pointer_tokens(pointer) == ("a/b", "~1", "", "01", "0")
    assert _resolve({"a/b": {"~1": {"": {"01": [False]}}}}, pointer) is False
    assert _resolve({"١": None}, "/١") is None
    assert _resolve("original", "") == "original"


@pytest.mark.parametrize("index", ["", "+1", "01", "-", "9" * 100])
def test_projection_rejects_noncanonical_or_out_of_range_array_selectors(index: str) -> None:
    projection = EffectVerificationProjection((
        EffectVerificationField("state", "arguments", "/value", f"/values/{index}"),
    ))
    with pytest.raises(EffectVerificationError, match="array"):
        projection.project_observed({"values": [False, True]})


@pytest.mark.parametrize("change", ["unknown", "wrong_type", "order", "duplicate", "oversize", "resource_path"])
def test_authority_cannot_add_change_or_reorder_proof_fields(change: str) -> None:
    payload = _projection().authority_payload()
    fields = payload["fields"]
    assert isinstance(fields, list) and isinstance(fields[0], dict)
    if change == "unknown":
        fields[0]["extra"] = True
    elif change == "wrong_type":
        fields[0]["observedPointer"] = False
    elif change == "order":
        fields.reverse()
    elif change == "duplicate":
        fields.append(fields[0])
    elif change == "oversize":
        fields *= 17
    else:
        fields[0]["expectedPointer"] = "/wrong"
    with pytest.raises(EffectVerificationError):
        EffectVerificationProjection.from_authority_payload(payload)


def test_sealed_effect_preserves_legacy_decimal_array_index() -> None:
    projection = EffectVerificationProjection((
        EffectVerificationField("state", "arguments", "/value", "/values/١"),
    ))
    sealed = EffectVerificationProjection.from_authority_payload(projection.authority_payload())
    assert sealed.matches(resource="device", arguments={"value": True}, observed_state={"values": [False, True]})
