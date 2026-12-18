"""Walk a client-side editor under one permission and a verified sequence of saves.

Only field labels supplied by the owner and narrowly defined navigation buttons
can drive the sequence. A fresh server document or initial GET must prove each
value. All input, navigation and submit clicks take place offline.
"""

from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urlsplit

_NEXT = re.compile(
    r"^(?:(?:opslaan|bewaren|save(?: changes)?)\s*(?:en|and|&|\+)\s*)?"
    r"(?:volgende(?: stap)?|verder|doorgaan|naar overzicht|controleren|controleer wijzigingen|"
    r"next(?: step)?|continue|review(?: changes)?)$",
    re.IGNORECASE,
)
_TRACKER = re.compile(
    r"(?:^|[/._-])(?:analytics|telemetry|track(?:ing)?|metrics|beacon|pixel|logging)(?:[/._-]|$)", re.IGNORECASE
)
_INDEX = "el => Array.from(document.querySelectorAll('input,textarea,select')).indexOf(el)"


def _check(value):
    if not value:
        raise ValueError("Deze stappen konden niet als één wijziging worden gecontroleerd.")


def _screen(page, forms, steps, seen, save):
    """Allow one way forward. A separate final review may contain only the save button."""
    finish = page.get_by_role("button", name=save).count()
    forward = page.get_by_role("button", name=_NEXT).count()
    _check(finish + forward <= 1)
    if not (finish or forward):
        return None
    positions = {}
    for i, step in enumerate(steps):
        locator = forms._locator(page, step)
        found = locator.count()
        _check(found <= 1)
        if found and locator.is_visible():
            if i in seen:
                return None  # The previous step has not disappeared yet.
            pos = locator.evaluate(_INDEX)
            _check(pos >= 0 and pos not in positions)
            positions[pos] = i
    if not positions and not (finish and len(seen) == len(steps)):
        return None
    return (save if finish else _NEXT), [positions[k] for k in sorted(positions)]


def _advance(trial, button, deadline, remaining, simulate):
    """Advance locally. At most one validated request may accompany this click."""
    trial.prepare(button, deadline, remaining)
    trial.simulate = simulate
    trial.armed = True
    try:
        button.click(timeout=min(3500, remaining(deadline)), no_wait_after=True)
        trial.page.wait_for_timeout(350)
        _check(not trial.blocked and (trial.pending is None or trial.cancelled))
        return trial.pending
    finally:
        trial.armed = False
        trial.pending = None
        trial.cancelled = False
        trial.simulate = None


def _visit(context, url, steps, deadline, *, rules, validate_url, remaining, open_page, authorize,
           forms, dynamic, initial=False, confirmed=None, expected=None, dispatch=None, previous=None) -> Any:
    """Recreate all steps on every visit, binding their order independently of request order."""
    trial = dynamic._Trial()
    try:
        page = open_page(context, url, deadline, anonymous=False, dynamic=True, allow_expired=initial,
                         on_page=trial.on_page)
        _check(page == trial.page)
        fields, old, target = {}, {}, {}
        screens = []
        save = re.compile(rf"^(?:{forms._SAVE.pattern})$", forms._SAVE.flags)
        # New indices accumulate across purely local Next buttons. A save
        # consumes that exact set, so previous fields cannot be sent twice.
        pending: list[int] = []
        submissions: list[dict] = []
        groups: list[list[int]] = []
        captured = []
        verify = not initial and dispatch is None

        def wire(request):
            _check(page.url == url and request.frame == page.main_frame and pending)
            _check(not _TRACKER.search(urlsplit(request.url).path))
            return dynamic._wire_fields(request, url, [(fields[i], target[i]) for i in pending],
                                        rules, validate_url)

        def simulate(request):
            # A local response can drive navigation. It cannot prove a field's
            # old or new value: _proof accepts original server GETs only.
            bound = wire(request)
            return dynamic._payload(request.post_data_buffer, bound["media"], len(pending))

        def record(request):
            submissions.append({**wire(request), "screen": len(screens),
                                "labels": [fields[i]["label"] for i in pending]})
            groups.append(pending.copy())
            captured.append(request)
            pending.clear()

        def acknowledge():
            if previous is not None and confirmed is not None and len(confirmed["groups"]) > 1:
                _check(not trial.blocked and page.url == url)
                _check(authorize("verified", confirmed["groups"][previous].copy()) is True)

        def inspect(index, pattern):
            return dynamic._inspect(page, url, steps[index], rules, validate_url, forms, navigation=pattern)

        def collect():
            end = min(deadline, time.monotonic() + 5)
            while time.monotonic() < end:
                _check(not trial.blocked and page.url == url)
                screen = _screen(page, forms, steps, fields, save)
                if screen:
                    pattern, indices = screen
                    # Capture all the original values before any input on this screen.
                    records = {}
                    for i in indices:
                        meta, before, raw, desired, _, _ = inspect(i, pattern)
                        field = meta["fields"][0]
                        source = dynamic._proof(trial.responses, page, url, field, raw, rules, validate_url)
                        if not source:
                            break
                        records[i] = meta, before, raw, desired, source
                    else:
                        return pattern, records
                page.wait_for_timeout(100)
            raise ValueError("De volgende stap kon niet worden gecontroleerd.")

        for _ in range(len(steps) + 1):
            pattern, records = collect()
            if not trial.sealed:
                trial.seal(context)
            button = page.get_by_role("button", name=pattern)
            states = []
            for i, (meta, before, raw, desired, source) in records.items():
                field = meta["fields"][0]
                fields[i], old[i], target[i] = field, before, desired
                states.append({**meta, "source": source})
                if verify:
                    _check(before == steps[i]["value"] and raw == desired)
                elif raw != desired:
                    current, _, value, _, locator, _ = inspect(i, pattern)
                    _check(current == meta and value == raw)
                    trial.fill(locator, field, desired, deadline, remaining)

            for i, (meta, _, _, desired, _) in records.items():
                current, after, value, _, _, _ = inspect(i, pattern)
                _check(current == meta and value == desired and after == steps[i]["value"])
            if not records:
                _check(pattern is save and len(fields) == len(steps))
                review = dynamic._header(button, button, pattern, url, rules, validate_url, forms)
                review.pop("fields")
                states.append(review)
            screens.append(states)
            _check(not trial.blocked and page.url == url)
            pending.extend(records)
            if pattern is save and len(fields) == len(steps):
                break
            _check(records)
            request = _advance(trial, button, deadline, remaining, simulate)
            if request is not None:
                record(request)
            else:
                _check(pattern is _NEXT)
        else:
            raise ValueError("Te veel stappen om de wijziging te controleren.")

        _check(len(fields) == len(steps))
        ordered = [fields[i] for i in range(len(steps))]
        keys = {(f["name"] or f["id"]).casefold() for f in ordered}
        _check(len(keys) == len(steps))
        structure = {"fields": ordered, "wizard": screens}
        before = [old[i] for i in range(len(steps))]
        if initial and before == [step["value"] for step in steps]:
            return None
        if not initial:
            if confirmed is None:
                raise ValueError("Voor deze wijziging is geen bevestigd plan.")
            _check(before == expected and structure == confirmed["structure"])
            _check(groups + [pending] == confirmed["groups"])
            _check(submissions == confirmed["shape"].get("submissions", [])[:-1])
            if verify:
                acknowledge()
                return None

        trial.capture(button, deadline, remaining)
        record(trial.pending)
        if len(groups) == 1:
            # Keep existing grants for fully client-side Next buttons.
            shape = {**structure, **{k: v for k, v in submissions[0].items() if k not in {"screen", "labels"}}}
        else:
            shape = {**structure, "submissions": submissions, "action": submissions[0]["action"]}
        if initial:
            return {"shape": shape, "old": before, "structure": structure, "groups": groups}
        _check(confirmed is not None and shape == confirmed["shape"] and groups == confirmed["groups"])
        if dispatch is None or page.url != url or trial.blocked:
            raise ValueError("Het geplande opslagmoment kon niet worden vastgesteld.")
        acknowledge()
        # The request selected here was exercised on this fresh visit.
        # Neither the preview nor a previous browser visit can supply it.
        trial.pending = captured[dispatch]
        return trial.dispatch(authorize, deadline, remaining)
    finally:
        trial.finish(context)


def apply(context, url, action, deadline, *, rules, validate_url, remaining, open_page, authorize,
          approve, forms, dynamic):
    validate_url(url)
    rules.validate_action(url, action)
    steps = action["steps"]
    _check(2 <= len(steps) <= 8 and len({step["field"].casefold() for step in steps}) == len(steps))

    def visit(**kwargs):
        return _visit(context, url, steps, deadline, rules=rules, validate_url=validate_url,
                      remaining=remaining, open_page=open_page, authorize=authorize, forms=forms,
                      dynamic=dynamic, **kwargs)

    def execute(candidate):
        expected = candidate["old"].copy()
        previous = None
        delivered = True
        for position, group in enumerate(candidate["groups"]):
            if all(expected[i] == steps[i]["value"] for i in group):
                continue
            # This fresh visit proves *all* earlier writes and verifies
            # untouched fields and destinations before the next write.
            result = visit(confirmed=candidate, expected=expected, dispatch=position, previous=previous)
            delivered = delivered and result is True
            for i in group:
                expected[i] = steps[i]["value"]
            previous = position
        _check(previous is not None)
        visit(confirmed=candidate, expected=expected, previous=previous)
        return delivered

    return dynamic._complete(visit, action, authorize, approve, execute=execute)
