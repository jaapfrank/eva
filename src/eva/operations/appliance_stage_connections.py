"""Existing Stage connection-card checks for a fresh services listing."""

from collections.abc import Iterable, Mapping


def has_linked_services(
    services: Iterable[Mapping[str, object]], *required: str, include_ids: bool = False,
) -> bool:
    available = set()
    for service in services:
        if service.get("has_credential"):
            available.add(service["service_kind"])
            if include_ids:
                available.add(service["service_id"])
    return all(name in available for name in required)
