"""Walk a client-side editor under one permission and one verifiable submission.

Only field labels supplied by the owner and narrowly defined navigation buttons
can drive the sequence. A fresh server document or initial GET must prove each
value. All input, navigation and submit clicks take place offline.
"""

from __future__ import annotations

import re
import time

_NEXT = re.compile(
    r"(?:volgende(?: stap)?|verder|doorgaan|naar overzicht|controleren|controleer wijzigingen|"
    r"next(?: step)?|continue|review(?: changes)?)",
    re.IGNORECASE,
)
_INDEX = "el => Array.from(document.querySelectorAll('input,textarea,select')).indexOf(el)"


def _check(value):
    if not value:
        raise ValueError("Deze stappen konden niet als één wijziging worden gecontroleerd.")


def _screen(page, forms, steps, seen):
    """Allow one way forward. A separate final review may contain only the save button."""
    finish = page.get_by_role("button", name=forms._SAVE).count()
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
    if finish and len(positions) + len(seen) != len(steps):
        return None
    return (forms._SAVE if finish else _NEXT), [positions[k] for k in sorted(positions)]


def _visit(context, url, steps, deadline, *, rules, validate_url, remaining, open_page, authorize,
           forms, dynamic, initial=False, confirmed=None, verify=False):
    """Recreate all steps on every visit, binding their order independently of request order."""
    trial = dynamic._Trial()
    try:
        page = open_page(context, url, deadline, anonymous=False, dynamic=True, allow_expired=initial,
                         on_page=trial.on_page)
        _check(page == trial.page)
        fields, old, target = {}, {}, {}
        screens = []

        def inspect(index, pattern):
            return dynamic._inspect(page, url, steps[index], rules, validate_url, forms, navigation=pattern)

        def collect():
            end = min(deadline, time.monotonic() + 5)
            while time.monotonic() < end:
                _check(not trial.blocked and page.url == url)
                screen = _screen(page, forms, steps, fields)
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
                _check(pattern is forms._SAVE and len(fields) == len(steps))
                review = dynamic._header(button, button, pattern, url, rules, validate_url, forms)
                review.pop("fields")
                states.append(review)
            screens.append(states)
            _check(not trial.blocked and page.url == url)
            if pattern is forms._SAVE:
                break
            _check(records and button.is_enabled())
            button.click(timeout=min(3500, remaining(deadline)), no_wait_after=True)
        else:
            raise ValueError("Te veel stappen om de wijziging te controleren.")

        _check(len(fields) == len(steps))
        ordered = [fields[i] for i in range(len(steps))]
        keys = {(f["name"] or f["id"]).casefold() for f in ordered}
        _check(len(keys) == len(steps))
        structure = {"fields": ordered, "wizard": screens}
        if verify:
            _check(confirmed is not None and structure == confirmed["structure"])
            return None
        before = [old[i] for i in range(len(steps))]
        if initial and before == [step["value"] for step in steps]:
            return None
        if not initial:
            _check(confirmed is not None and before == confirmed["old"] and structure == confirmed["structure"])

        trial.capture(button, deadline, remaining)
        _check(page.url == url and trial.pending.frame == page.main_frame)
        wire = dynamic._wire_fields(trial.pending, url, [(fields[i], target[i]) for i in fields],
                                    rules, validate_url)
        plan = {"shape": {**structure, **wire}, "old": before, "structure": structure}
        if initial:
            return plan
        _check(plan == confirmed)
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

    return dynamic._complete(visit, action, authorize, approve)
