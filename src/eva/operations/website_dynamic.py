"""Verify a JavaScript save by blocking a rehearsal and re-reading server state."""

from __future__ import annotations

import hashlib
import json
import re
import time
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, urlsplit

_ERROR = "De website ondersteunt deze gecontroleerde wijziging niet."
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,79}")
_ALLOWED = {"POST", "PUT", "PATCH"}
_HEADERS = {"x-csrftoken", "x-csrf-token", "x-xsrf-token", "x-requested-with"}
_MAX_READ = 524288


def _check(value):
    if not value:
        raise ValueError(_ERROR)


def _unique(items):
    result = dict(items)
    _check(len(items) == len(result))
    return result


def _digest(obj):
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _payload(raw, media, count):
    _check(1 <= count <= 8 and isinstance(raw, bytes) and 0 < len(raw) <= 8192 * count)
    if media == "application/json":
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    else:
        _check(media == "application/x-www-form-urlencoded")
        data = _unique(parse_qsl(raw.decode("ascii"), keep_blank_values=True, strict_parsing=True,
                                 errors="strict", max_num_fields=count))
    _check(isinstance(data, dict) and len(data) == count)
    return data


def _body(raw, media):
    return next(iter(_payload(raw, media, 1).items()))


def _destination(url, endpoint, rules, validate_url):
    validate_url(endpoint)
    target = urlsplit(endpoint)
    _check(target.netloc == urlsplit(url).netloc and not rules.risky_target(target.path))


def _wire_fields(request, url, fields, rules, validate_url):
    """Allow one same-origin request for exactly the selected keys and raw values."""
    _destination(url, request.url, rules, validate_url)
    _check(request.method in _ALLOWED and request.resource_type in {"fetch", "xhr"})
    _check(not request.redirected_from and not request.is_navigation_request())
    # Cookies remain in the browser transport. Check names only except for media type and origin.
    headers = request.headers
    allowed = _HEADERS | {"cookie", "accept", "accept-language", "accept-encoding", "content-type", "content-length",
                          "origin", "referer", "user-agent", "cache-control", "priority", "pragma"}
    _check(all(k in allowed or k.startswith(("sec-ch-", "sec-fetch-")) for k in headers))
    _check(headers.get("origin", "https://" + urlsplit(url).netloc) == "https://" + urlsplit(url).netloc)
    mime = (headers.get("content-type") or "").lower()
    _check(re.fullmatch(r"(?:application/json|application/x-www-form-urlencoded)(?:;\s*charset=utf-8)?", mime))
    media = mime.split(";")[0]
    payload = _payload(request.post_data_buffer, media, len(fields))
    encodings = {}
    for field, expected in fields:
        key = field["name"] or field["id"]
        _check(key in payload and key not in encodings and not rules.risky_target(key))
        value = payload[key]
        if type(value) is bool and field["type"] == "checkbox":
            _check(expected in {"true", "false"} and value is (expected == "true"))
        else:
            _check(isinstance(value, str) and value == expected)
        encodings[key] = type(value).__name__
    _check(len({key.casefold() for key in encodings}) == len(fields))
    return {"method": request.method, "action": request.url, "media": media,
            "transport": request.resource_type, "encodings": encodings}


def _wire(request, url, field, expected, rules, validate_url):
    wire = _wire_fields(request, url, [(field, expected)], rules, validate_url)
    key, encoding = wire.pop("encodings").popitem()
    return {**wire, "key": key, "encoding": encoding}


# All information used for authorization is structural. Never include a field
# value, script source, page instructions or credentials in the reusable shape.
_META = r"""(el, [button, allowDisabled]) => {
  const view = e => e.getClientRects().length > 0 &&
    e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}) && !e.closest('[inert],[hidden],[aria-hidden=true]');
  if (!view(el) || !view(button) || el.form !== button.form || el.matches(':disabled')
      || el.readOnly || (!allowDisabled && button.matches(':disabled')) || el.hasAttribute('form')
      || button.hasAttribute('formaction') || button.hasAttribute('formtarget')
      || document.querySelector('base,meta[http-equiv="refresh" i]')) return null;
  if ((el!==button && !['INPUT','TEXTAREA','SELECT'].includes(el.tagName)) ||
      !['BUTTON','INPUT'].includes(button.tagName) ||
      !['button','submit'].includes(button.type)) return null;
  const labels = Array.from(el.labels || []).filter(view);
  let label = labels.length===0 ? el.getAttribute('aria-label') : '';
  if (labels.length===1) {
    const copy=labels[0].cloneNode(true);
    copy.querySelectorAll('input,select,textarea,button,script,style,[hidden]').forEach(x=>x.remove());
    label=copy.textContent.trim().replace(/\s+/g,' ');
  }
  const info=e=>({id:e.getAttribute('id')||'',name:e.getAttribute('name')||'',
    title:e.getAttribute('title')||'',type:e.type||''});
  const form=el.form;
  if(form && (form.target && form.target!=='_self' || !form.contains(button) || !form.contains(el))) return null;
  const headings=Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,legend,[role=heading]'))
    .filter(h => {
      const area=h.closest('form,fieldset,dialog,section,article,main,[role=dialog],[role=region]');
      return view(h) && (!area || area.contains(el) || h.tagName==='H1');
    }).map(h=>h.innerText.trim());
  return {form: form ? info(form) : null, headings,
    fields:[{...info(el),label,target:true,autocomplete:el.autocomplete||'',placeholder:el.placeholder||''}],
    button:{...info(button),label:button.tagName==='BUTTON'?button.innerText.trim():button.value},
    actionHint:form && form.hasAttribute('action') ? form.action : null};
}"""

_CHOICES = """e => !e.options || e.options.length>120 ? null : Array.from(e.options).map(o=>({
        label:o.label, value:o.value,
        blocked:!!o.closest('[disabled],[hidden]') || getComputedStyle(o).display==='none'
    }))"""


def _header(locator, button, pattern, url, rules, validate_url, forms, *, allow_disabled=False):
    meta = locator.evaluate(_META, [button.element_handle(), allow_disabled])
    _check(isinstance(meta, dict))
    forms._safe_info(meta["button"], rules)
    _check(pattern.fullmatch(meta["button"]["label"]))
    headings = meta.pop("headings")
    _check(len(headings) <= 64 and not any(rules.risky_target(h) for h in headings))
    # A shared editor URL and endpoint can show a different active project
    # after handoff. Bind to the displayed context without retaining its text.
    meta["context_sha256"] = _digest(headings)
    if meta["form"] is not None:
        forms._safe_info(meta["form"], rules)
    if meta["actionHint"] is not None:
        _destination(url, meta["actionHint"], rules, validate_url)
    for info in (meta["button"], meta["form"]):
        if info:
            info.pop("title", None)
    return meta


def _inspect(page, url, action, rules, validate_url, forms, *, navigation=None):
    _check(page.url == url)
    locator = forms._locator(page, action)
    pattern = navigation or forms._SAVE
    button = page.get_by_role("button", name=pattern)
    _check(locator.count() == 1 and button.count() == 1)
    _check(locator.is_visible() and locator.is_enabled() and button.is_visible())
    meta = _header(locator, button, pattern, url, rules, validate_url, forms, allow_disabled=navigation is not None)
    field = meta["fields"][0]
    _check(field["label"] and field["label"].casefold() == action["field"].casefold())
    _check(_KEY.fullmatch(field["name"] or field["id"]) and field["autocomplete"] in {"", "off"})
    forms._safe_info(field, rules)
    kind, expected = field["type"], action["value"]
    _check(kind in {"text", "textarea", "checkbox", "select-one"})
    raw = str(locator.is_checked()).lower() if kind == "checkbox" else locator.input_value()
    old = raw
    if kind == "checkbox":
        _check(expected in {"true", "false"})
    if kind == "select-one":
        choices = locator.evaluate(_CHOICES)
        _check(choices and len({c["label"] for c in choices}) == len({c["value"] for c in choices}) == len(choices))
        before = next((c for c in choices if c["value"] == raw and not c["blocked"]), None)
        after = next((c for c in choices if c["label"] == expected and not c["blocked"]), None)
        if before is None or after is None:
            raise ValueError(_ERROR)
        old, expected = before["label"], after["value"]
        forms._plain(expected)
        _check(not any(rules.risky_target(s) for s in (old, expected, raw, action["value"])))
        field["choices_sha256"] = _digest(choices)
    forms._plain(old, optional=True)
    field.pop("title", None)
    field.pop("placeholder", None)
    return meta, old, raw, expected, locator, button


class _Document(HTMLParser):
    """Server-rendered controls only. Never accept a script echo of the submitted value."""

    def __init__(self, field):
        super().__init__()
        self.field = field
        self.values = []
        self.inside = False
        self.text = ""

    def handle_starttag(self, tag, attrs):
        info = dict(attrs)
        if tag == "option" and self.inside and "selected" in info:
            self.values.append(info.get("value"))
        if self.field["name"]:
            match = info.get("name") == self.field["name"]
        else:
            match = info.get("id") == self.field["id"]
        if not match:
            return
        if tag == "input" and (info.get("type") or "text").casefold() == self.field["type"]:
            self.values.append(str("checked" in info).lower() if self.field["type"] == "checkbox"
                               else info.get("value"))
        if (tag, self.field["type"]) in (("select", "select-one"), ("textarea", "textarea")):
            self.inside = True

    def handle_data(self, data):
        if self.inside:
            self.text += data

    def handle_endtag(self, tag):
        if self.inside and tag in {"select", "textarea"}:
            if tag == "textarea":
                self.values.append(self.text)
            self.inside = False


def _proof(responses, page, url, field, raw, rules, validate_url):
    key = field["name"] or field["id"]
    sources = []
    for r in responses:
        if (r.frame != page.main_frame or r.request.method != "GET" or r.status != 200 or
                r.request.redirected_from or r.from_service_worker):
            continue
        if int(r.headers.get("content-length", "0")) > _MAX_READ:
            continue
        media = r.headers.get("content-type", "").lower().split(";")[0]
        if media == "text/html" and r.url == url and r.request.resource_type == "document":
            doc = _Document(field)
            blob = r.body()
            _check(len(blob) <= _MAX_READ)
            doc.feed(blob.decode("utf-8"))
            if doc.values == [raw]:
                sources.append(("document", r.url))
        elif media == "application/json" and r.request.resource_type in {"fetch", "xhr"}:
            blob = r.body()
            if len(blob) > _MAX_READ:
                continue
            data = json.loads(blob.decode("utf-8"), object_pairs_hook=_unique)
            if isinstance(data, dict) and key in data:
                _destination(url, r.url, rules, validate_url)
                value = data[key]
                if type(value) is bool and field["type"] == "checkbox":
                    value = str(value).lower()
                if value != raw:
                    return None
                sources.append(("json", r.url))
    _check(len(sources) <= 1)
    return list(sources[0]) if sources else None



# Minimize persistent client-side changes in common page scripts. These
# shims are not a security boundary. Writes are fenced outside the page.
_INIT = """() => {
  const d=Object.getOwnPropertyDescriptor(Document.prototype,'cookie');
  if (d && d.get) Object.defineProperty(Document.prototype,'cookie',
      {get:d.get, set(){}, configurable:false});
  const store=window.localStorage;
  Object.defineProperty(window,'localStorage',{configurable:false,value:new Proxy(store,{
    set:()=>true, deleteProperty:()=>true, defineProperty:()=>false,
    get:(t,k)=>{
      if(['setItem','removeItem','clear'].includes(k)) return ()=>{};
      if(['getItem','key'].includes(k)) return t[k].bind(t);
      return Reflect.get(t,k,t);
    }
  })});
  const stop=()=>{throw new DOMException('Read-only','ReadOnlyError')};
  if(typeof IDBDatabase!=='undefined') {
    const read=IDBDatabase.prototype.transaction;
    Object.defineProperty(IDBDatabase.prototype,'transaction',{configurable:false,
      value:function(names,mode='readonly',...rest){
        if(mode!=='readonly')stop();
        return read.call(this,names,mode,...rest);
      }});
    for(const k of ['put','add','delete','clear']) Object.defineProperty(IDBObjectStore.prototype,k,
      {value:stop,writable:false,configurable:false});
    Object.defineProperty(IDBFactory.prototype,'deleteDatabase',{value:stop,configurable:false});
  }
  if (typeof CookieStore!=='undefined') {
    for(const k of ['set','delete']) Object.defineProperty(CookieStore.prototype,k,
        {value:()=>Promise.reject(new Error()), writable:false, configurable:false});
  }
}"""


class _Trial:
    def __init__(self):
        self.page: Any = None
        self.responses = []
        self.pending: Any = None
        self.cancelled = False
        self.blocked = False
        self.sealed = False
        self.armed = False
        self.simulate: Any = None

    def on_page(self, page):
        self.page = page
        page.add_init_script("(" + _INIT + ")()")
        page.on("response", lambda response: self.responses.append(response))
        page.route("**/*", self._route)

    def _route(self, route):
        request = route.request
        if not self.sealed and request.method in {"GET", "HEAD"}:
            route.fallback()
            return
        if (self.armed and self.pending is None and request.method in _ALLOWED and
                request.resource_type in {"fetch", "xhr"}):
            # Resolve the route locally even when the editor awaits a save
            # response before displaying the next screen. Never continue it.
            self.pending = request
            if self.simulate is None:
                route.abort()
            else:
                try:
                    reply = self.simulate(request)
                except Exception:  # noqa: BLE001 - malformed requests never leave Chromium
                    self.reject(route)
                    return
                route.fulfill(status=200, json=reply, headers={"Cache-Control": "no-store"})
            self.cancelled = True
            return
        self.reject(route)

    def reject(self, route):
        self.blocked = True
        route.abort()

    def seal(self, context):
        self.sealed = True
        context.route("**/*", self.reject)
        context.set_offline(True)

    def finish(self, context):
        try:
            self.close()
        finally:
            if self.sealed:
                context.unroute("**/*", self.reject)
                context.set_offline(False)

    def edit(self, locator, button, field, expected, deadline, remaining):
        self.fill(locator, field, expected, deadline, remaining)
        self.capture(button, deadline, remaining)

    def fill(self, locator, field, expected, deadline, remaining):
        timeout = min(3000, remaining(deadline))
        if field["type"] == "select-one":
            locator.select_option(value=expected, timeout=timeout)
        elif field["type"] == "checkbox":
            locator.set_checked(expected == "true", timeout=timeout)
        else:
            locator.fill(expected, timeout=timeout)
        _check(not self.blocked and locator.evaluate("e => e.checkValidity()"))

    def prepare(self, button, deadline, remaining):
        # Changing focus may trigger blur/change autosaves. Do that while
        # writes are still forbidden, outside the button's capture window.
        _check(not self.blocked and self.sealed and self.pending is None)
        button.focus(timeout=min(2500, remaining(deadline)))
        self.page.wait_for_timeout(100)
        _check(not self.blocked and button.evaluate("e => e === document.activeElement"))

    def capture(self, button, deadline, remaining):
        self.prepare(button, deadline, remaining)
        self.armed = True
        button.click(timeout=min(3500, remaining(deadline)), no_wait_after=True)
        end = min(deadline, time.monotonic() + 3)
        while not self.blocked and self.pending is None and time.monotonic() < end:
            self.page.wait_for_timeout(50)
        self.page.wait_for_timeout(350)
        self.armed = False
        _check(not self.blocked and self.pending is not None and self.cancelled)

    def dispatch(self, authorize, deadline, remaining):
        _check(not self.blocked and remaining(deadline) > 4000)
        _check(authorize() is True)
        _check(not self.blocked and remaining(deadline) > 2000)
        # One transmission through the existing guarded transport. The server
        # response is never rendered or used as evidence of a committed edit.
        try:
            response = self.page.context.request.fetch(
                self.pending, max_redirects=0, max_retries=0, timeout=min(12000, remaining(deadline)))
        except Exception as error:  # noqa: BLE001 - never emit private network errors
            if (remaining(deadline) > 4000 and re.search(
                    r"timeout|timed out|socket hang up|ECONNRESET|connection (?:closed|reset)", str(error), re.IGNORECASE)):
                return False
            raise ValueError(_ERROR) from None
        try:
            if 500 <= response.status < 600 and remaining(deadline) > 4000:
                return False
            _check(200 <= response.status < 300)
            return True
        finally:
            response.dispose()

    def close(self):
        # Never continue the intercepted page request (which would replay a
        # successful fetch). Keep the deny route in place through unload.
        if self.page is not None and not self.page.is_closed():
            self.page.close(run_before_unload=False)


def apply(context, url, action, deadline, *, rules, validate_url, remaining, open_page, authorize, approve, forms):
    """Discover one candidate without network effects, repeat under consent and verify independently."""
    validate_url(url)
    rules.validate_action(url, action)

    def visit(*, initial=False, confirmed=None, verify=False):
        trial = _Trial()
        try:
            page = open_page(context, url, deadline, anonymous=False, dynamic=True, allow_expired=initial,
                             on_page=trial.on_page)
            _check(page == trial.page and not trial.blocked)
            end = min(deadline, time.monotonic() + 5)
            while time.monotonic() < end:
                labels = forms._locator(page, action).count()
                saves = page.get_by_role("button", name=forms._SAVE).count()
                _check(not trial.blocked and labels <= 1 and saves <= 1)
                if (labels and saves and forms._locator(page, action).is_visible()
                        and page.get_by_role("button", name=forms._SAVE).is_enabled()):
                    meta, old, raw, expected, locator, button = _inspect(page, url, action, rules, validate_url, forms)
                    field = meta["fields"][0]
                    source = _proof(trial.responses, page, url, field, raw, rules, validate_url)
                    if source is not None:
                        meta["source"] = source
                        break
                page.wait_for_timeout(125)
            else:
                raise ValueError(_ERROR)
            _check(not trial.blocked and page.url == url)
            if not initial and confirmed is None:
                raise ValueError(_ERROR)
            if verify and confirmed is not None:
                _check(old == action["value"] and raw == expected and meta == confirmed["structure"])
                return None
            if initial and old == action["value"]:
                return None
            if confirmed is not None:
                _check(old == confirmed["old"] and meta == confirmed["structure"])
            # Include workers and any other pages in the network pause. Only
            # this page's higher-priority interception may hold a candidate.
            trial.seal(context)
            trial.edit(locator, button, field, expected, deadline, remaining)
            _check(page.url == url and trial.pending.frame == page.main_frame)
            wire = _wire(trial.pending, url, field, expected, rules, validate_url)
            plan = {"shape": {**meta, **wire}, "old": old, "structure": meta}
            if not initial:
                _check(plan == confirmed)
                return trial.dispatch(authorize, deadline, remaining)
            return plan
        finally:
            trial.finish(context)

    return _complete(visit, action, authorize, approve)


def _complete(visit, action, authorize, approve, *, execute=None):
    """Reuse the same preview, grant and fresh readback protocol for one or many controls."""
    proof = json.dumps(action, ensure_ascii=False)
    candidate = visit(initial=True)
    if candidate is None:
        return "Stond al goed bij controle. " + proof
    _check(callable(approve) and callable(authorize))
    invitation = json.loads(json.dumps({"shape": candidate["shape"], "old": candidate["old"]}))
    _check(approve(invitation) is True)
    if execute is None:
        delivered = visit(confirmed=candidate)
        visit(confirmed=candidate, verify=True)
    else:
        delivered = execute(candidate)
    if delivered is False:
        return "Waarde teruggelezen na verbindingsverlies. " + proof
    return "Opgeslagen en opnieuw gecontroleerd. " + proof
