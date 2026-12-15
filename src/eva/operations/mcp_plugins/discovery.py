"""Rank tool metadata locally. A match never grants access or executes a tool."""
from __future__ import annotations

import ast
import re
import unicodedata

from eva.operations.hermes_working_memory import _STOPWORDS_NL
from eva.operations.mcp_plugins.catalog import BUILTIN_TOOL_DEFINITIONS, TOOL_GUIDES_NL

_WORDS = re.compile(r"[^\W_]+")
_SKIP = _STOPWORDS_NL | set(
    "de en op om te is in je ik er nu of als bij uit aan me mij al welk welke wanneer the for and with".split()
)

# Describe purposes, never user utterances. Terms in guides, widget themes and
# schema examples are secondary. Leave the bound provider descriptions intact.
_PURPOSE_NL = {
    "read_personal_source": (
        "Lees afspraken in de persoonlijke agenda of kalender (calendar) en recente mail in de inbox "
        "(email). Een afspraak, vergadering of e-mail kan buiten de beperkte selectie e-mails of "
        "agendapunten vallen."
    ),
    "use_vault_service": (
        "Gekoppelde diensten voor bestanden, mappen, apparaten en actuele huisgegevens zoals het weer, "
        "regen, wind, temperatuur (warm of koud), sensoren, lampen en lichten. Gebruik voor "
        "huisgegevens eerst de aangeboden directe bron. Lees bij informatievragen alleen de status."
    ),
    "beheer_dagelijkse_automatiseringen": (
        "Plan dagelijks terugkerende taken en briefings. Verstuur een weerbericht of dagoverzicht "
        "alleen op verzoek."
    ),
    "beheer_gezinsbord": "Beheer de boodschappenlijst, weekfocus en gezinsnotities.",
    "beheer_gezins_kennisbank": "Zoek een opgeslagen recept, handleiding of serienummer voor het gezin.",
    "build_and_run_capability": (
        "Zoek en hergebruik eigen rekenvaardigheden en andere vaardigheden voor berekeningen en omzettingen. "
        "Gebruik action=list met enkele vaktermen in het query-veld van params_json."
    ),
    "maak_en_publiceer_creatie": "Maak of publiceer een dashboard, rapport of webapp.",
    "lees_webpagina_diep": "Lees de inhoud van een openbare pagina of website met een bekende URL.",
    "beheer_werkgeheugen_en_skills": "Laad of bewaar een herbruikbaar stappenplan in Markdown.",
}



def _fold(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))


class Search:
    """Match identifiers verbatim, then rank by distinct words across fields."""

    def __init__(self, text):
        self.text = _fold(text.strip())
        self.terms = {word for word in _WORDS.findall(self.text)
                      if len(word) >= 2 and not word.isdecimal() and word not in _SKIP}
        self.ids = set(re.findall(r"[\w-]+", self.text))

    def score(self, name, title, description, *, operations=(), substring=False):
        if name in self.ids:
            return (3, 0, 0)
        if self.text and self.text in operations:
            return (2, 0, 0)
        headline = _fold(f"{name} {title}")
        body = _fold(description)
        primary = self.terms.intersection(_WORDS.findall(headline))
        matched = primary | self.terms.intersection(_WORDS.findall(body))
        literal = substring and self.text and (self.text in headline or self.text in body)
        if matched or literal:
            return (1, len(matched), len(primary))
        return None


def input_fields(code):
    """Legacy skills may document inputs only via params.get or params[key]."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return ""
    keys = set()
    for entry in tree.body:
        if not (isinstance(entry, ast.FunctionDef) and entry.name == "run_capability" and len(entry.args.args) == 2):
            continue
        argument = entry.args.args[1].arg
        for node in ast.walk(entry):
            if isinstance(node, ast.Subscript):
                obj, key = node.value, node.slice
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr == "get" and node.args):
                obj, key = node.func.value, node.args[0]
            else:
                continue
            if (isinstance(obj, ast.Name) and obj.id == argument and isinstance(key, ast.Constant)
                    and isinstance(key.value, str) and key.value.isidentifier()):
                keys.add(key.value)
    return " ".join(sorted(keys))


def search_tools(query):
    search = Search(query)
    matches = []
    for tool in BUILTIN_TOOL_DEFINITIONS:
        name = tool["name"]
        guide = TOOL_GUIDES_NL.get(name) or str(tool["completion_guidance"])
        schema = tool["input_schema"]
        fields = schema["properties"]
        values = [value for field in fields.values() for value in field.get("enum", ())]
        operations = [value for key in ("actie", "action", "operation")
                      for value in fields.get(key, {}).get("enum", ())]
        purpose = _PURPOSE_NL.get(name, "")
        details = " ".join((tool["description"], guide, tool["completion_guidance"], *schema["required"], *values))
        score = (search.score(name, purpose or tool["description"], details, operations=operations, substring=True)
                 if search.text else (0, 0, 0))
        if score:
            if search.text and purpose:
                guide = f"{purpose} {guide}"
            matches.append((score, {
                "name": name, "operation_kind": tool["operation_kind"], "description": tool["description"],
                "required_params": schema["required"], "guide_nl": guide,
            }))
    # Keep ties, not pages of weaker matches for generic terms in a specific request.
    matches.sort(key=lambda pair: pair[0], reverse=True)
    if not matches:
        return []
    best = matches[0][0]
    return [row for score, row in matches if score == best]
