"""Rank tool metadata locally. A match never grants access or executes a tool."""
from __future__ import annotations

import re
import unicodedata

from eva.application.task_runtime import engine
from eva.application.tool_vocabulary import TOOL_PURPOSES
from eva.operations.hermes_working_memory import _STOPWORDS_NL
from eva.operations.mcp_plugins.catalog import BUILTIN_TOOL_DEFINITIONS, TOOL_GUIDES_NL

_WORDS = re.compile(r"[^\W_]+")
_SKIP = _STOPWORDS_NL | set(
    "de en op om te is in je ik er nu of als bij uit aan me mij al welk welke wanneer bekijk tot moet morgen werken the for and with".split()
)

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
        return engine().tool_search_score(self, name, title, description, operations, substring)


def input_fields(code):
    """Legacy skills may document inputs only via params.get or params[key]."""
    return engine().skill_input_fields(code)


def search_tools(query):
    return engine().search_builtin_tools(Search(query), BUILTIN_TOOL_DEFINITIONS, TOOL_GUIDES_NL, TOOL_PURPOSES)
