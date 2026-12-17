"""Owner consent, native form changes and routing for script-driven saves."""

from __future__ import annotations

import hashlib
import html
import json
import re
import secrets
import time
from urllib.parse import unquote_plus, urlsplit

_UNAVAILABLE = "De formulierwijziging is niet bevestigd."
_SAVE = re.compile(r"(?:opslaan|bewaren|wijzigingen (?:opslaan|bewaren)|save(?: changes)?)", re.IGNORECASE)
_HIDDEN = re.compile(r"_?(?:csrf[_-]?(?:token|middlewaretoken)?|token|authenticity_token|__requestverificationtoken)", re.IGNORECASE)
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9._-]{0,80}")


def _require(ok):
    if not ok:
        raise ValueError(_UNAVAILABLE)


# JavaScript from the site is disabled in this tab before navigation. Never
# collect hidden values or arbitrary page text. Only inspect the identified form.
_SHAPE = r"""(el, targets) => {
  const f = el.form;
  if (!f || targets.some(t => t.form !== f || !f.contains(t))
      || f.method !== 'post' || f.enctype !== 'application/x-www-form-urlencoded'
      || !['', '_self'].includes(f.target) || f.noValidate || f.hasAttribute('onsubmit')
      || document.querySelector('base,meta[http-equiv="refresh" i]') || f.elements.length > 16)
    return null;
  const visible = e => e.getClientRects().length > 0 &&
    e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}) && !e.closest('[inert],[hidden],[aria-hidden=true]');
  const fields = Array.from(f.elements).map(e => {
    if (!f.contains(e) || e.matches(':disabled') || e.readOnly || e.hasAttribute('dirname')
        || ['form','formtarget','formmethod','formaction','formnovalidate','formenctype','onchange','onclick']
             .some(a => e.hasAttribute(a))) return null;
    if (e.type === 'hidden') return {type:'hidden',name:e.name};
    if (!visible(e)) return null;
    if (e.type === 'submit') {
      return {type:e.type,name:e.name,id:e.id,title:e.title,
        label:e.tagName==='BUTTON' ? e.innerText.trim() : e.value,
        value:e.name ? e.value : ''};
    }
    const labels = Array.from(e.labels || []).filter(visible);
    let label = labels.length === 0 ? e.getAttribute('aria-label') : '';
    if (labels.length === 1) {
      const copy=labels[0].cloneNode(true);
      copy.querySelectorAll('input,select,textarea,button,script,style,[hidden]').forEach(x=>x.remove());
      label=copy.textContent.trim().replace(/\s+/g,' ');
    }
    if (!label || !['INPUT','TEXTAREA','SELECT'].includes(e.tagName)) return null;
    return {type:e.type, name:e.name, id:e.id, label, title:e.title, placeholder:e.placeholder||'',
      autocomplete:e.autocomplete, target:targets.includes(e)};
  });
  // A shared editor can change its active record without changing its URL.
  // Bind group consent to the visible editor context around the form as well.
  const headings = targets.length===1 ? Array.from(f.querySelectorAll('h1,h2,h3,legend')) :
    Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,legend,[role=heading]')).filter(h => {
      const area=h.closest('form,fieldset,dialog,section,article,main,[role=dialog],[role=region]');
      return f.contains(h) || !area || area.contains(f) || h.tagName==='H1';
    });
  return {targetNames:targets.map(t=>t.name), action:new URL(f.getAttribute('action')||location.href,location.href).href,
    id:f.id,title:f.title,label:f.getAttribute('aria-label')||'',name:f.name,
    headings:headings.filter(visible).map(h=>h.innerText),fields};
}"""

_VALUES = """el => Array.from(el.form.elements).filter(e=> e.type!=='hidden' && e.type!=='submit').map(e => {
  if (e.type==='select-one') {
    if(e.options.length>200 || e.selectedIndex<0) return null;
    const choices = Array.from(e.options).map(o=>({
      value:o.value, label:o.label,
      blocked:!!o.closest('[disabled],[hidden]') || getComputedStyle(o).display==='none'
    }));
    return {value:e.value,display:choices[e.selectedIndex].label,choices};
  }
  if(e.type==='checkbox')
    return {value:e.checked?e.value:null,display:String(e.checked),checkedValue:e.value};
  return {value:e.value, display:e.value};
})"""


def _plain(value, *, optional=False, limit=400):
    _require(isinstance(value, str) and len(value) <= limit and (optional or value.strip()))
    _require(all(c.isprintable() or c == '\n' for c in value))
    value.encode("utf-8")


def _safe_info(doc, rules):
    for key in ("id", "name", "title", "label", "placeholder"):
        value = doc.get(key, "")
        _plain(value, optional=True, limit=160)
        _require(not value or not rules.risky_target(value))


def _validate_shape(shape, url, field, rules, validate_url):
    _require(isinstance(shape, dict))
    action = shape["action"]
    validate_url(action)
    _require(urlsplit(action).hostname == urlsplit(url).hostname and not rules.risky_target(urlsplit(action).path))
    _safe_info(shape, rules)
    _require(len(shape["headings"]) <= 64 and not any(rules.risky_target(h) for h in shape["headings"]))
    labels = [field] if isinstance(field, str) else field
    requested = {label.casefold() for label in labels}
    _require(len(requested) == len(labels) and 1 <= len(labels) <= 8)
    submit = 0
    names, targets = set(), set()
    for control in shape["fields"]:
        _require(isinstance(control, dict))
        kind, name = control["type"], control["name"]
        if kind != "submit" or name:
            _require(_NAME.fullmatch(name) and name.casefold() not in names)
            names.add(name.casefold())
        if kind == "hidden":
            _require(_HIDDEN.fullmatch(name))
            continue
        _safe_info(control, rules)
        if kind == "submit":
            _require(_SAVE.fullmatch(control["label"]))
            if name:
                _require(name.lower() in {"save", "action", "commit", "submit"} and _SAVE.fullmatch(control["value"]))
            submit += 1
            continue
        _require(kind in {"text", "textarea", "checkbox", "select-one"})
        _require(control["autocomplete"] in {"", "off"})
        label = control["label"].casefold()
        _require(control["target"] == (label in requested))
        if control["target"]:
            _require(label not in targets)
            targets.add(label)
    _require(targets == requested and submit == 1)


def _steps(action):
    return action.get("steps", [action])


def _desired(action):
    return [step["value"] for step in action["steps"]] if "steps" in action else action["value"]


def _locator(page, action):
    return page.get_by_label(re.compile("^" + re.escape(action["field"]) + "$", re.IGNORECASE))


def _inspect(page, url, action, rules, validate_url):
    _require(page.url == url)
    steps = _steps(action)
    controls = [_locator(page, step) for step in steps]
    _require(all(c.count() == 1 and c.is_visible() and c.is_enabled() for c in controls))
    shape = controls[0].evaluate(_SHAPE, [c.element_handle() for c in controls])
    _validate_shape(shape, url, [s["field"] for s in steps], rules, validate_url)
    # Bind every label to its actual control in this one form. Preserve the
    # owner's order for the preview without making it part of the grant.
    order = shape.pop("targetNames")
    edits = dict(zip(order, steps, strict=True))
    values = iter(controls[0].evaluate(_VALUES))
    before, names, expected = {}, [], {}
    for field in shape["fields"]:
        name = field["name"]
        if field["type"] == "hidden":
            names.append(name)
            continue
        if field["type"] == "submit":
            if name:
                expected[name] = field["value"]
            continue
        current = next(values)
        _require(current is not None)
        _plain(current["display"], optional=True)
        requested = current["display"]
        if field["target"]:
            _require(name in edits and field["label"].casefold() == edits[name]["field"].casefold())
            before[name] = requested
            requested = edits[name]["value"]
        if field["type"] == "select-one":
            field["options"] = current["choices"]
            matches = [o for o in current["choices"] if o["label"] == requested]
            _require(len(matches) == 1 and not matches[0]["blocked"])
            _require(not rules.risky_target(current["display"]) and not rules.risky_target(current["value"]))
            selected = matches[0]["value"]
            _require(sum(o["value"] == selected for o in current["choices"]) == 1)
            _plain(selected, optional=True)
            _require(not rules.risky_target(selected) and not rules.risky_target(requested))
            expected[name] = selected
        elif field["type"] == "checkbox":
            field["checkedValue"] = current["checkedValue"]
            _require(requested in {"true", "false"})
            if requested == "true":
                _plain(current["checkedValue"])
                _require(not rules.risky_target(current["checkedValue"]))
                expected[name] = current["checkedValue"]
        else:
            _require(field["type"] == "textarea" or "\n" not in requested)
            expected[name] = requested
    _require(len(before) == len(steps))
    old = [before[name] for name in order] if "steps" in action else before[order[0]]
    return {"shape": shape, "old": old, "hidden": names, "expected": expected}


def _targets(plan):
    return {f["label"].casefold(): f for f in plan["shape"]["fields"] if f.get("target")}


def _approve(context, url, action, plan, deadline, click):
    # No user or website values in the address, browser history or executable markup.
    tab = context.new_page()
    address = "about:blank#eva-" + secrets.token_hex(18)
    tab.goto(address)

    def cell(title, value):
        return f"<div><dt>{title}</dt><dd><bdi>{html.escape(value)}</bdi></dd></div>"

    targets = _targets(plan)
    steps = _steps(action)
    previous = plan["old"] if "steps" in action else [plan["old"]]
    _require(len(previous) == len(targets) == len(steps))
    details = cell("Pagina", url) + cell("Opslaan bij", plan["shape"]["action"])
    route = plan["shape"].get("route")
    if route:
        details += cell("Startpagina voor deze toestemming", route[0][1])
        for label, destination in route[1:]:
            details += cell("Via " + label, destination)
    stages = plan["shape"].get("submissions")
    overview = ""
    if stages:
        _require(2 <= len(stages) <= len(steps))
        rows = "".join(
            f'<li><bdi>{html.escape(", ".join(s["labels"]))}</bdi><br>'
            f'<bdi>{html.escape(s["action"])}</bdi></li>' for s in stages
        )
        overview = ("<h2>Afzonderlijke opslagstappen</h2>"
                    "<p>Je keurt alle stappen hieronder in één keer goed. Ik controleer elke stap voordat "
                    "ik verderga. Als ik stop, kunnen eerdere wijzigingen al zijn opgeslagen.</p>"
                    f'<ol style="overflow-wrap:anywhere">{rows}</ol>')
    changes = []
    for step, old in zip(steps, previous, strict=True):
        label = targets[step["field"].casefold()]["label"]
        cells = cell("Veld", label) + cell("Huidige waarde", old or "(leeg)") + cell("Nieuwe waarde", step["value"])
        changes.append(f'<dl class="field">{cells}</dl>')
    heading = f'{len(steps)} velden op' if "steps" in action else "Wijziging op"
    scope = "Deze combinatie van velden" if "steps" in action else "Dit veld"
    tab.set_content(f"""<!doctype html><meta charset="utf-8"><title>Eva · wijziging controleren</title>
      <style>body{{font:18px/1.45 system-ui;color:#113e38;margin:3vh auto;padding:1em;max-width:46em}}
      h1{{font-size:1.55em;overflow-wrap:anywhere}}
      dt{{font-size:.85em;font-weight:600;color:#416861}}dd{{margin:0 0 .6em;white-space:pre-wrap;overflow-wrap:anywhere}}
      .field{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1em;padding:.7em 0 0;
      margin:0;border-top:1px solid #d5e0dc}}.field>div:last-child dd{{font-weight:600}}
      @media(max-width:620px){{.field{{display:block}}}}
      button{{font:inherit;cursor:pointer;background:#075956;color:white;padding:.6em 1em;
      border:0;border-radius:8px}}</style>
      <h1>{heading} {html.escape(urlsplit(url).hostname or '')}</h1>
      <dl>{details}</dl>{''.join(changes)}{overview}
      <p>Controleer het adres en de waarden. Sluit dit tabblad om te stoppen.</p>
      <label style="display:block;border-top:1px solid #d5e0dc;padding:1em 0 .4em;font-weight:600">
        <input type="checkbox" id="remember" style="width:1.15em;height:1.15em;accent-color:#075956"
          onchange="document.querySelector('button').textContent=this.checked?'Opslaan en 30 dagen toestaan':'Eenmalig opslaan'">
        {scope} 30 dagen zonder nieuwe bevestiging laten aanpassen</label>
      <p style="font-size:.92em;margin:0 0 1.2em">Alleen op jouw uitdrukkelijke verzoek in hetzelfde privégesprek,
        op deze pagina en met dezelfde aanmelding. Je kunt dit intrekken door Eva in dat gesprek
        te vragen de toestemming voor dit webadres in te trekken.</p>
      <button onclick="if(event.isTrusted){{this.disabled=true;document.getElementById('remember').disabled=true;document.body.dataset.ready='yes'}}">
        Eenmalig opslaan</button>""")
    tab.bring_to_front()
    click(tab, address, deadline)
    _require(tab.url == address and tab.locator("button").is_disabled())
    remember = tab.locator("#remember").is_checked()
    tab.close()
    return remember


def _matches(body, plan):
    # Compare every successful control with the approved edit. CSRF values
    # are handled only by Chromium and are never decoded or exported.
    if body is None or body == b"":
        _require(not plan["expected"] and not plan["hidden"])
        return
    if not isinstance(body, bytes) or len(body) > 32768:
        raise ValueError(_UNAVAILABLE)
    seen = set()
    expected = plan["expected"]
    for pair in body.decode("ascii").split("&"):
        key, sep, value = pair.partition("=")
        name = unquote_plus(key, errors="strict")
        _require(sep and name not in seen)
        seen.add(name)
        if name not in plan["hidden"]:
            _require(name in expected and unquote_plus(value, errors="strict").replace("\r\n", "\n") == expected[name])
    _require(seen == set(expected).union(plan["hidden"]))



def _change(page, url, action, plan, rules, validate_url):
    targets = _targets(plan)
    steps = _steps(action)
    for step in steps:
        field = targets[step["field"].casefold()]
        locator = _locator(page, step)
        if field["type"] == "select-one":
            locator.select_option(value=plan["expected"][field["name"]])
        elif field["type"] == "checkbox":
            locator.set_checked(step["value"] == "true")
        else:
            locator.fill(step["value"])
    actual = _inspect(page, url, action, rules, validate_url)
    _require(actual == {**plan, "old": _desired(action)})
    _require(_locator(page, steps[0]).evaluate("e => e.form.checkValidity()"))


def _submit(page, url, action, plan, deadline, authorize, remaining):
    attempted = finished = False
    delivered = None

    def send(route):
        nonlocal attempted, finished, delivered
        try:
            request = route.request
            _require(not attempted and page.url == url and request.url == plan["shape"]["action"])
            attempted = True
            _require(request.is_navigation_request() and request.method == "POST")
            _require(request.frame == page.main_frame and not request.redirected_from)
            _require(request.headers.get("content-type", "").split(";")[0] == "application/x-www-form-urlencoded")
            _matches(request.post_data_buffer, plan)
            _require(remaining(deadline) > 3000 and authorize() is True)
            # Do not let Chromium follow a 307/308 and replay the edit, even
            # to the same origin. The next navigation is an independent GET.
            try:
                response = route.fetch(max_redirects=0, max_retries=0, timeout=min(12000, remaining(deadline)))
            except Exception:  # noqa: BLE001 - no retry or network details on lost response
                delivered = False
                return
            if 500 <= response.status < 600:
                delivered = False
            elif 200 <= response.status < 300 or response.status in {302, 303}:
                delivered = True
            response.dispose()
        except Exception:  # noqa: BLE001 - invalid requests and refused authorization are terminal
            delivered = None
        finally:
            route.fulfill(status=204, body="")
            finished = True

    page.route(plan["shape"]["action"], send)
    _require(remaining(deadline) > 4000)
    # No interpretation of page instructions, arbitrary event handlers or
    # free-form selectors. The unique native save control was checked above.
    _locator(page, _steps(action)[0]).evaluate(
        "e => e.form.requestSubmit(Array.from(e.form.elements).find(c => c.type==='submit'))")
    limit = min(deadline, time.monotonic() + 15)
    while not finished:
        _require(remaining(limit) > 1)
        page.wait_for_timeout(50)
    _require(delivered is not None)
    return delivered


def _fingerprint(url, plan):
    # The current value, future value and any changing login tokens must never be the grant.
    shape = plan["shape"]
    if "wizard" in shape:
        # Keep the actual screen sequence intact. Only the list for display
        # follows the owner's wording and may change order between messages.
        shape = dict(shape, fields=sorted(shape["fields"], key=lambda f: f["label"]))
    payload = json.dumps([url, shape], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _scripted(page, action):
    if not page.locator("script:not([type]),script[type=module],script[type*=javascript]").count():
        return False
    locator = _locator(page, _steps(action)[0])
    if not locator.count():
        return True
    if locator.count() != 1:
        return False
    return locator.evaluate(r"""el => {
      const f=el.form;
      const scripts=Array.from(document.scripts).filter(s=>!s.type || /module|javascript/i.test(s.type));
      if (scripts.some(s=>s.src || /(?:addEventListener\s*\(|\bon(?:submit|click|change)\b|\.submit\s*\(|\bfetch\s*\(|XMLHttpRequest)/i.test(s.textContent))) return true;
      return !f || f.method!=='post' || f.hasAttribute('onsubmit') || f.hasAttribute('data-ajax')
        || !!f.querySelector('button[onclick],button[type=button],input[type=button]')
        || !!f.closest('[data-reactroot],[ng-version],[data-v-app]');
    }""")


def apply(context, url, action, deadline, *, rules, validate_url, click, remaining, open_page,
          authorize, known=(), preview=ValueError, dynamic=None, forms=None, wizard=None, route=None, recheck=None):
    rules.validate_action(url, action)
    decided: tuple[str, ...] | None = None

    def approve(plan):
        nonlocal decided
        _require(decided is None)
        if route:
            plan = {**plan, "shape": {**plan["shape"], "route": route}}
        signature = _fingerprint(url, plan)
        # A spoken "ja" may become "true" for a checkbox. Never apply
        # that translation to free text without showing the literal result.
        fields = _targets(plan)
        ambiguous = any(step["value"] in ("true", "false")
                        and fields[step["field"].casefold()]["type"] != "checkbox" for step in _steps(action))
        if signature in known and not ambiguous:
            decided = ("reuse", signature)
        elif known:
            # Unseen form or changed operation. No write yet. Reopen visibly
            # and compare the entire form again before the first local click.
            raise preview()
        elif _approve(context, url, action, plan, deadline, click):
            decided = ("remember", signature)
        else:
            decided = ()
        _require(not route or (callable(recheck) and recheck() is True))
        return True

    def permit(*progress):
        if decided is None or not callable(authorize):
            raise ValueError(_UNAVAILABLE)
        if progress:
            _require(len(progress) == 2 and progress[0] == "verified" and "steps" in action)
            return authorize(*progress)
        return authorize(*decided)

    def fresh():
        page = open_page(context, url, deadline, anonymous=False, form=True)
        return page, _inspect(page, url, action, rules, validate_url)

    original = open_page(context, url, deadline, anonymous=False, form=True, allow_expired=True)
    if dynamic is not None and _scripted(original, action):
        original.close()
        if "steps" in action:
            if wizard is None:
                raise ValueError(_UNAVAILABLE)
            return wizard.apply(context, url, action, deadline, rules=rules, validate_url=validate_url,
                                remaining=remaining, open_page=open_page, authorize=permit, approve=approve,
                                forms=forms, dynamic=dynamic)
        return dynamic.apply(context, url, action, deadline, rules=rules, validate_url=validate_url,
                             remaining=remaining, open_page=open_page, authorize=permit, approve=approve, forms=forms)
    plan = _inspect(original, url, action, rules, validate_url)
    original.close()
    proof = json.dumps(action, ensure_ascii=False)
    if plan["old"] == _desired(action):
        return "Stond al goed bij controle. " + proof
    _require(callable(authorize))
    approve(plan)
    editor, current = fresh()
    _require(plan == current and editor.url == url and not _scripted(editor, action))
    _change(editor, url, action, plan, rules, validate_url)
    delivered = _submit(editor, url, action, plan, deadline, permit, remaining)
    editor.close()
    check, result = fresh()
    _require(result == {**plan, "old": _desired(action)} and not _scripted(check, action))
    check.close()
    if delivered is False:
        return "Waarde teruggelezen na verbindingsverlies. " + proof
    return "Opgeslagen en opnieuw gecontroleerd. " + proof
