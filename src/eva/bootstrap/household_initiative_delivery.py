"""Offer one household-only initiative through an authorized HA satellite.

An HTTP service acknowledgement proves offered, not heard. Durable claims and
ambiguous failures prevent automatic replay after an uncertain announcement.
"""
from __future__ import annotations

from eva.application.task_runtime import engine

from datetime import UTC, datetime, timedelta
import logging
from typing import Callable, Protocol

import httpx2 as httpx

from eva.application.free_will import ProactiveExpressionClaim
from eva.application.household_initiative import HouseholdInitiativeBinding
from eva.bootstrap.native_work_delivery import NativeWorkDelivery  # noqa: F401 - native idle probe

_LOG = logging.getLogger(__name__)


class HouseholdExpressionStore(Protocol):
    def claim_next_household_expression(self, *, binding: dict[str, str], now: datetime
                                        ) -> ProactiveExpressionClaim | None: ...

    def authorize_household_expression(self, claim: ProactiveExpressionClaim, *,
                                       binding: dict[str, str], now: datetime) -> None: ...

    def acknowledge_household_expression(self, claim: ProactiveExpressionClaim, *,
            binding: dict[str, str], disposition: str, provider_message_id: str | None,
            now: datetime) -> None: ...

    def fail_expression(self, claim: ProactiveExpressionClaim, error: Exception, *,
                        now: datetime) -> None: ...


class HouseholdInitiativeDelivery:
    def __init__(self, store: HouseholdExpressionStore, binding: HouseholdInitiativeBinding,
                 authorize: Callable[[], None], provider, *,
                 delivery_window: Callable[[datetime], bool] | None = None,
                 validate_expression: Callable[[ProactiveExpressionClaim], bool | None] | None = None,
                 admit_expression: Callable[[ProactiveExpressionClaim], dict] | None = None,
                 settle_expression: Callable[..., None] | None = None,
                 clock: Callable[[], datetime] | None = None):
        if not isinstance(binding, HouseholdInitiativeBinding) or not callable(authorize):
            raise ValueError("household initiative delivery requires bound current authority")
        if delivery_window is not None and not callable(delivery_window):
            raise ValueError("household delivery window is invalid")
        if ((admit_expression is None) != (settle_expression is None)
                or (admit_expression is not None and
                    (not callable(admit_expression) or not callable(settle_expression)))):
            raise ValueError("household effect admission requires paired settlement")
        self.store, self.binding, self.authorize, self.provider = store, binding, authorize, provider
        self.validate_expression = validate_expression
        self.admit_expression, self.settle_expression = admit_expression, settle_expression
        self.delivery_window = delivery_window
        self.clock = clock or (lambda: datetime.now(UTC).replace(microsecond=0))

    def _now(self) -> datetime:
        now = self.clock()
        if (not isinstance(now, datetime) or now.tzinfo is None
                or now.utcoffset() != timedelta(0) or now.microsecond):
            raise ValueError("household initiative delivery requires whole-second UTC")
        return now

    def _window_open(self, now: datetime) -> bool:
        return self.delivery_window is None or self.delivery_window(now) is True

    def _interrupted(self, claim, payload):
        self.store.acknowledge_household_expression(claim, binding=payload,
            disposition="interrupted", provider_message_id=None, now=self._now())
        return "interrupted"

    def run_once(self) -> str:
        payload = self.binding.to_payload()
        state: dict = {"payload": payload}
        try:
            self.authorize()
            if not self._window_open(self._now()):
                return "idle"
            with httpx.Client(base_url=self.provider.endpoint_url.rstrip("/"),
                    headers={"Authorization": "Bearer " + self.provider.credential},
                    timeout=4, follow_redirects=False, trust_env=False) as client:
                body = engine().household_offer(globals(), self, state, client)
                claim = state.get("claim")
                if body is None:
                    return "idle" if claim is None else self._interrupted(claim, payload)
                response = client.post("/api/services/assist_satellite/announce", json=body)
                response.raise_for_status()
                receipt = engine().household_offer_receipt(self, state, response.status_code)
            self.store.acknowledge_household_expression(state["claim"], binding=payload,
                disposition="offered", provider_message_id=receipt, now=self._now())
            return "offered"
        except Exception:
            claim = state.get("claim")
            try:
                engine().household_offer_failed(self, state)
            except Exception:
                pass  # An unsettled admission remains non-replayable.
            # Exceptions can carry bearer credentials or spoken content. Persist
            # only a fixed fingerprint source; never replay an uncertain claim.
            _LOG.warning("Household initiative delivery unavailable")
            if claim is not None:
                try:
                    self.store.fail_expression(claim,
                        RuntimeError("household announcement outcome unavailable"), now=self._now())
                except Exception:
                    # The durable claimed lease must expire as ambiguous, not
                    # return to the send queue if this failure write also fails.
                    pass
                return "ambiguous"
            return "unavailable"

    def __call__(self) -> str:
        return self.run_once()
