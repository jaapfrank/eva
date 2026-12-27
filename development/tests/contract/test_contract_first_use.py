"""Contract validators must remain strict during concurrent first use."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from pydantic import ValidationError

from eva.contracts import ContractModel, canonical_json_bytes


def test_parallel_first_use_preserves_validation_and_serialization() -> None:
    class Counter(ContractModel):
        value: int

    assert not Counter.__pydantic_complete__
    start = Barrier(8, timeout=10)

    def validate(index: int) -> bytes:
        start.wait()
        if index % 2:
            with pytest.raises(ValidationError):
                Counter.model_validate({"value": "3"})
        model = Counter.model_validate({"value": 3})
        return canonical_json_bytes(model)

    with ThreadPoolExecutor(max_workers=start.parties) as pool:
        assert set(pool.map(validate, range(start.parties))) == {b'{"value":3}'}
    assert Counter.__pydantic_complete__
    with pytest.raises(ValidationError):
        Counter.model_validate({"value": 3, "other": 1})
