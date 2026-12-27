"""Navigate rendered, same-origin links before the regular, approved editor.

The isolated driver never exports a page, screenshot, selector or URL chosen
by the site. Only the exact action supplied by the owner can be a receipt.
"""

from __future__ import annotations

import base64
import os
import re
import time
from urllib.parse import urlsplit


def _check(ok):
    if not ok:
        raise ValueError("Ik kon de zichtbare route naar het formulier niet eenduidig controleren.")


# Inspect rendered links, not instructions in the page or raw href strings.
# A navigation-only link cannot submit a form, open another tab or download.
_LINKS = r"""links => {
    if (links.length > 500) return null;
    return links.map((a, index) => {
        if (!a.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) ||
            !a.getClientRects().length || a.target && a.target !== '_self' ||
            a.closest('[aria-hidden=true],[aria-disabled=true],[hidden],[inert],form,[contenteditable]') ||
            a.matches('[download],[ping],[onclick],[attributionsrc],[role]:not([role=link])')) return null;
        const text = a.innerText.trim().replace(/\s+/g,' ');
        const name = (a.getAttribute('aria-label')||'').trim();
        if (name && text && name.toLowerCase() !== text.toLowerCase()) return null;
        const label = text || name;
        if (!label || label.length>80 || !a.href || a.href.length>260) return null;
        return {index, label, icon: !text, href:a.href, menu:!!a.closest('nav,[role=navigation]')};
    }).filter(Boolean);
}"""

_HIT = r"""(a, link) => {
    const b=a.getBoundingClientRect();
    const x=b.x+b.width/2, y=b.y+b.height/2;
    const label=a.innerText.trim().replace(/\s+/g,' ') || (a.getAttribute('aria-label')||'').trim();
    return a.href===link.href && label===link.label && b.width>=4 && b.height>=4 &&
      b.width<=900 && b.height<=260 && b.x>=0 && b.y>=0 &&
      b.right<=innerWidth && b.bottom<=innerHeight &&
      a.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}) &&
      a.contains(document.elementFromPoint(x,y));
}"""

# Run only in a separate blank tab. The authenticated page never sees the
# PNG data. Decode with Chromium, so no additional Python imaging dependency.
_PIXELS = """async ([before, hidden]) => {
    async function read(encoded) {
        const bytes=Uint8Array.from(atob(encoded), c=>c.charCodeAt(0));
        const img=await createImageBitmap(new Blob([bytes], {type:'image/png'}));
        const w=img.width, h=img.height;
        if (w*h>250000) throw Error();
        const c=new OffscreenCanvas(w,h).getContext('2d');
        c.drawImage(img,0,0);
        img.close();
        return [w,h,c.getImageData(0,0,w,h).data];
    }
    const [w,h,p]=await read(before), [x,y,q]=await read(hidden);
    if(w!==x || h!==y) return false;
    let visible=0;
    for(let i=0;i<p.length;i+=4)
        if (Math.abs(p[i]-q[i])+Math.abs(p[i+1]-q[i+1])+Math.abs(p[i+2]-q[i+2])>=90) visible++;
    return visible>=10;
}"""


def _visual_check(page, anchor, link, timeout):
    anchor.scroll_into_view_if_needed(timeout=timeout)
    _check(anchor.evaluate(_HIT, link))
    # Compare against the very same crop with its lettering removed. This
    # catches transparent or background-coloured text even on coloured cards.
    hide = ("opacity:0!important" if link["icon"] else
            "-webkit-text-fill-color:transparent!important;text-shadow:none!important;text-decoration:none!important")

    def snapshot(style=None):
        data = anchor.screenshot(animations="disabled", scale="css", timeout=timeout, style=style)
        _check(len(data) <= 1_000_000)
        return base64.b64encode(data).decode("ascii")

    pair = [snapshot(), snapshot("a[href],a[href] *{" + hide + "}")]
    with page.context.new_page() as blank:
        _check(blank.url == "about:blank" and blank.opener() is None)
        _check(blank.evaluate(_PIXELS, pair) is True)
    _check(anchor.evaluate(_HIT, link))


def _capture(page, source, link, timeout):
    """Click offline; release only the verified destination as a fresh GET."""
    anchor = page.locator("a[href]").nth(link["index"])
    received = []
    context = page.context

    def intercept(route):
        req = route.request
        good = (not received and req.method == "GET" and req.url == link["href"]
                and req.is_navigation_request() and req.frame == page.main_frame and not req.redirected_from)
        received.append(good)
        route.fulfill(status=204, body="")

    # Page routes alone would not confine popups or subframes.
    page.route("**/*", intercept)
    context.set_offline(True)
    try:
        _visual_check(page, anchor, link, timeout)
        _check(page.url == source and not received)
        anchor.click(timeout=timeout, no_wait_after=True)
        end = time.monotonic() + min(timeout / 1000, 1)
        while not received and time.monotonic() < end:
            page.wait_for_timeout(30)
        _check(received == [True] and page.url == source)
    finally:
        try:
            page.close(run_before_unload=False)
        finally:
            context.set_offline(False)


def _allowed(link, start, validate_url, rules):
    label = link["label"]
    target = link["href"]
    try:
        validate_url(target)
    except ValueError:
        return False
    path = urlsplit(target).path
    return (urlsplit(start).netloc == urlsplit(target).netloc and label.isprintable()
            and not rules.risky_target(label) and not rules.risky_target(path)
            and not re.search(r"(?i)\b(?:approve|reject|unsubscribe|confirm|accept|disconnect|"
                              r"bevestig|ontkoppel|accepteer|download|execute|run)\b", label+" "+path))


def _next(page, pending, fields, visited, rules, validate_url):
    all_links = page.locator("a[href]").evaluate_all(_LINKS)
    _check(isinstance(all_links, list))
    if pending:
        exact = [link for link in all_links if link["label"].casefold() == pending[0].casefold()]
        if exact:
            _check(len(exact) == 1 and _allowed(exact[0], page.url, validate_url, rules))
            _check(exact[0]["href"] not in visited)
            return exact[0], pending[1:]
    links = [a for a in all_links if a["href"] not in visited and _allowed(a, page.url, validate_url, rules)]
    # Prefer links sharing a word or stem with the requested field/destination.
    # Otherwise continue through a unique menu item. Never guess between peers.
    terms = [word for name in (*pending, *fields) for word in re.findall(r"\w+", name.casefold())]

    def score(a):
        words = re.findall(r"\w+", a["label"].casefold())
        return max((len(os.path.commonprefix((word, term))) for word in words for term in terms), default=0)

    scores = [score(a) for a in links]
    best = max(scores, default=0)
    if best >= 4:
        links = [a for a, n in zip(links, scores) if n == best]
    elif len(links) > 1:
        links = [a for a in links if a["menu"]]
    _check(len(links) == 1)
    return links[0], pending


def _pin_navigation(page, target, timeout):
    """A browser redirect normally bypasses Playwright's next route check.

    Fetch the selected document once without following a redirect. Keep the
    URL pinned even for subsequent script-initiated or meta refresh navigations.
    Subresources and intercepted form submissions keep their original guards.
    """
    dispatched = False

    def document(route):
        nonlocal dispatched
        request = route.request
        if not request.is_navigation_request():
            route.fallback()
            return
        if (dispatched or request.url != target or request.method != "GET"
                or request.redirected_from or request.frame != page.main_frame):
            route.abort()
            return
        dispatched = True
        try:
            response = route.fetch(max_redirects=0, max_retries=0, timeout=timeout)
        except Exception:  # noqa: BLE001 - never trace an authenticated request
            route.abort()
            return
        try:
            if response.status == 200 and response.url == target:
                route.fulfill(response=response)
            else:
                route.abort()
        finally:
            response.dispose()

    page.route("**/*", document)


def _fields_here(page, forms, action):
    return any(forms._locator(page, step).count() for step in forms._steps(action))


class _LookFurther(Exception):
    """No requested field at this address. The browser has not armed a write."""


def apply(context, url, action, deadline, *, browser, probe, authorize, known):
    forms = browser._sibling("website_forms")
    rules = browser._sibling("website_action")
    fields = [step["field"] for step in forms._steps(action)]

    def visit(ctx, target, until, *, on_page=None, **options):
        def attach(page):
            if target != url:
                _pin_navigation(page, target, min(12000, browser._remaining(until)))
            if on_page:
                on_page(page)

        try:
            return browser._read(ctx, target, until, on_page=attach, **options)
        except browser.SessionExpired:
            raise
        except Exception:  # noqa: BLE001 - navigation errors include private URLs
            raise ValueError("Ik kon de zichtbare bestemming niet verifiëren.") from None

    def discover():
        path = []
        pending = action.get("via", ())
        visited = {url}
        current = url
        for depth in range(6):
            with visit(context, current, deadline, anonymous=False, dynamic=True, allow_expired=depth == 0) as page:
                here = _fields_here(page, forms, action)
                if here and not pending:
                    return path
                _check(depth < 5)
                link, pending = _next(page, pending, fields, visited, rules, browser.validate_url)
                _capture(page, current, link, min(3000, browser._remaining(deadline)))
                current = link["href"]
                visited.add(current)
                path.append((link["label"], current))
        raise ValueError

    def initial(*args, **kwargs):
        page = browser._read(*args, **kwargs)
        if (kwargs.get("allow_expired") and (kwargs.get("dynamic") or not forms._scripted(page, action))
                and not _fields_here(page, forms, action) and page.locator("a[href]").count()):
            page.close()
            raise _LookFurther
        return page

    def edit(destination, opener, **navigation):
        return forms.apply(context, destination, action, deadline, rules=rules, validate_url=browser.validate_url,
                           click=browser._await_click, remaining=browser._remaining, open_page=opener,
                           authorize=authorize, known=known, preview=browser._PreviewRequired,
                           dynamic=browser._sibling("website_dynamic"), forms=forms, **navigation,
                           wizard=browser._sibling("website_wizard") if "steps" in action else None)

    if "via" not in action:
        try:
            return edit(url, initial)
        except _LookFurther:
            pass
    path = discover()
    _check(path)
    destination = path[-1][1]
    probe(destination)
    return edit(destination, visit, route=[("", url), *path], recheck=lambda: discover() == path)
