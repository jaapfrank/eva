"""Static LAN recovery UI that never calls Core, PostgreSQL, or a provider."""

from __future__ import annotations

_RECOVERY_HTML = """<!doctype html>
<html lang="nl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Eva · Lokaal herstel</title>
<style>
  :root { color-scheme: dark; font-family: system-ui, sans-serif; background: #070c18; color: #e2e8f0; }
  main { max-width: 39rem; margin: 10vh auto; padding: 1.5rem; }
  a { display: inline-block; margin: .5rem .85rem .5rem 0; color: #7dd3fc; }
</style></head>
<body><main>
<h1>{heading}</h1>
<p>{explanation}</p>
<nav aria-label="Herstelopties">
  <a href="/beheer">Lokaal beheer openen</a>
  <a href="/internal/v1/dashboard/conversation">Opnieuw proberen</a>
</nav>
</main></body></html>"""


def recovery_html(*, unavailable: bool = False) -> str:
    heading = "Eva is tijdelijk niet bereikbaar" if unavailable else "Lokaal herstel"
    explanation = (
        "De lokale installatiepagina werkt nog. Je hoeft dit apparaat niet opnieuw te koppelen."
        if unavailable else
        "Gebruik lokaal beheer om de installatie te controleren. Deze pagina werkt ook zonder Eva’s kern."
    )
    return _RECOVERY_HTML.replace("{heading}", heading).replace("{explanation}", explanation)


def requests_html_document(accept: str, destination: str) -> bool:
    if destination:
        return destination == "document"
    for item in accept.split(","):
        media, *params = item.lower().split(";")
        if media.strip() != "text/html":
            continue
        quality = next((p.partition("=")[2].strip() for p in params if p.strip().startswith("q=")), "1")
        try:
            if 0 < float(quality) <= 1:
                return True
        except ValueError:
            continue
    return False
