"""Hermes-style self-maintained Working Memory & On-Demand Learned Skills Library (#15).

Provides two high-leverage, zero-bloat memory mechanisms for Eva2:
1. Bounded Two-Card Working Memory (`hermes-working-memory.json`, `EvaHermesWorkingMemory/v1`):
   - Card A (`environment_and_active_jobs`, max 1,200 chars): coupled systems, LAN/HA/SMB/SSH topology
     notes (secret-free), and ongoing multi-day technical/household follow-up jobs.
   - Card B (`person_preferences`, max 900 chars per person): durable per-person preferences strictly
     isolated across person boundaries (`owner` vs `person:<id>`).
   Loaded into Eva's deterministic prompt-cache prefix (`<0.1ms` mtime-cached) so ongoing work stays
   immediately available the next day without prompt churn.
2. Self-Learning On-Demand Skills Library (`learned-skills/*.md` + `learned-skills-index.json`):
   - Reusable Markdown playbooks created and refined by Eva after solving multi-step tasks.
   - Zero prompt bloat: only a compact 1-line index is shown by default; full skill Markdown is loaded
     on-demand either automatically when turn text matches a skill's triggers or explicitly via tool call.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
from typing import Any, Iterator, Mapping

import yaml

MAX_ENV_CARD_CHARS = 1200
MAX_ENV_CARD_ITEMS = 12
MAX_PERSON_CARD_CHARS = 900
MAX_PERSON_CARD_ITEMS = 10
MAX_SKILL_MARKDOWN_CHARS = 8000
MAX_SKILLS_COUNT = 64

_SKILL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SKILL_ID_RE = _SKILL_ID_RE
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    re.compile(r"\b(?:ghp_|gho_|github_pat_)[A-Za-z0-9_]{20,}"),
    re.compile(r"\bsk-(?:proj-|live-|ant-)[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\b[0-9]{8,10}:AA[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\b"),
)

_STOPWORDS_NL = frozenset(
    {
        "het",
        "een",
        "van",
        "voor",
        "wat",
        "waar",
        "hoe",
        "wie",
        "kan",
        "kun",
        "mijn",
        "onze",
        "ons",
        "met",
        "naar",
        "over",
        "even",
        "eva",
        "wil",
        "heb",
        "hebt",
        "zijn",
        "niet",
        "wel",
        "ook",
        "nog",
        "dan",
        "dat",
        "deze",
        "dit",
        "doe",
        "maak",
        "zet",
    }
)

_MTIME_CACHE_LOCK = threading.Lock()
_MTIME_CACHE: dict[str, tuple[int, int, Any]] = {}
_SKILL_TEXT_CACHE: dict[Path, tuple[tuple[int, ...], str]] = {}
_DROPIN_SKILLS_CACHE: dict[
    str,
    tuple[tuple[int, tuple[tuple[str, tuple[int, ...]], ...]], dict[str, dict[str, Any]]],
] = {}
_MAX_FRONTMATTER_BYTES = 2048
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


def _clone_skill_meta(meta: Mapping[str, Any]) -> dict[str, Any]:
    cloned = dict(meta)
    trigs = cloned.get("triggers")
    if isinstance(trigs, list):
        cloned["triggers"] = list(trigs)
    return cloned


def parse_skill_md_frontmatter(raw_md: str) -> tuple[dict[str, Any], str]:
    """Parse optional `agentskills.io` YAML frontmatter from a `SKILL.md` document safely."""
    text = str(raw_md or "")
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        return {}, text
    raw_yaml = match.group(1)
    body = text[match.end():]
    if len(raw_yaml.encode("utf-8", errors="ignore")) > _MAX_FRONTMATTER_BYTES:
        return {}, body
    try:
        for tok in yaml.scan(raw_yaml, Loader=yaml.SafeLoader):
            if isinstance(tok, (yaml.AnchorToken, yaml.AliasToken)):
                return {}, body
        parsed = yaml.safe_load(raw_yaml)
    except Exception:
        return {}, body
    if not isinstance(parsed, dict):
        return {}, body
    return dict(parsed), body


def _skill_options(document: str) -> dict[str, Any]:
    """Retain portable file metadata. It grants no permissions to the host."""
    fields, _ = parse_skill_md_frontmatter(document)
    if not fields and _FRONTMATTER_RE.match(document):
        raise ValueError("unreadable skill metadata")
    options = {k: fields[k] for k in ("license", "compatibility", "allowed-tools", "metadata") if k in fields}
    for key, value in options.items():
        if key == "metadata":
            if not isinstance(value, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in value.items()
            ):
                raise ValueError("invalid skill metadata")
        elif not isinstance(value, str) or (key == "compatibility" and len(value) > 500):
            raise ValueError("invalid skill option")
    return options


def _merge_skill_options(previous: str, incoming: str) -> dict[str, Any]:
    options = _skill_options(previous)
    new = _skill_options(incoming)
    if "license" in options and "license" in new and options["license"] != new["license"]:
        raise ValueError("conflicting skill license")
    if "metadata" in new:
        previous_meta = options.get("metadata", {})
        for key in ("author", "source"):
            if key in previous_meta and key in new["metadata"] and previous_meta[key] != new["metadata"][key]:
                raise ValueError("conflicting skill origin")
        new["metadata"] = {**previous_meta, **new["metadata"]}
    return {**options, **new}


def format_skill_md(
    *,
    skill_id: str,
    title: str,
    triggers: list[str],
    summary: str,
    version: int,
    body_md: str,
    previous: str = "",
) -> str:
    """Format a skill in the open `agentskills.io` `SKILL.md` standard (YAML frontmatter + Markdown body)."""
    _, stripped_body = parse_skill_md_frontmatter(body_md)
    clean_body = stripped_body.strip()
    frontmatter: dict[str, Any] = {
        "name": skill_id,
        "title": title,
        "description": summary,
        **_merge_skill_options(previous, body_md),
        "triggers": list(triggers),
        "version": int(version),
    }
    yaml_block = yaml.safe_dump(
        frontmatter,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    ).strip()
    if len(yaml_block.encode("utf-8")) > _MAX_FRONTMATTER_BYTES:
        raise ValueError("encoded skill metadata exceeds limit")
    if not clean_body.lstrip().startswith("# "):
        clean_body = f"# {title}\n\n{clean_body}" if clean_body else f"# {title}"
    return f"---\n{yaml_block}\n---\n\n{clean_body.rstrip()}\n"


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _slugify_skill_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return cleaned if _SKILL_ID_RE.fullmatch(cleaned) else ""


def _contains_raw_secret(text: str) -> bool:
    return any(pat.search(text) for pat in _SECRET_PATTERNS)


def _mapping_contains_raw_secret(value: Any, *, _depth: int = 0) -> bool:
    if _depth > 6:
        return False
    if isinstance(value, str):
        return _contains_raw_secret(value)
    if isinstance(value, Mapping):
        return any(
            (isinstance(k, str) and _contains_raw_secret(k))
            or _mapping_contains_raw_secret(v, _depth=_depth + 1)
            for k, v in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_mapping_contains_raw_secret(item, _depth=_depth + 1) for item in value)
    return False


def _skill_doc_contains_raw_secret(raw_text: str, fm: Mapping[str, Any] | None = None) -> bool:
    if _contains_raw_secret(raw_text):
        return True
    parsed_fm = fm if fm is not None else parse_skill_md_frontmatter(raw_text)[0]
    return bool(parsed_fm and _mapping_contains_raw_secret(parsed_fm))


def _ensure_private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if path.stat().st_mode & 0o077:
            os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _atomic_write_private_bytes(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise PermissionError(f"Refusing to write symlink: {path}")
    parent = _ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb", closefd=True) as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def read_json_mtime_cached(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink():
            return None
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    with _MTIME_CACHE_LOCK:
        hit = _MTIME_CACHE.get(key)
        if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            return hit[2] if isinstance(hit[2], dict) else None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    with _MTIME_CACHE_LOCK:
        if len(_MTIME_CACHE) >= 64:
            _MTIME_CACHE.clear()
        _MTIME_CACHE[key] = (st.st_mtime_ns, st.st_size, parsed)
    return parsed


def _skill_identity(st: os.stat_result) -> tuple[int, ...]:
    return (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)


def read_text_mtime_cached(path: Path) -> str | None:
    try:
        if path.is_symlink():
            return None
        st = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= MAX_SKILL_MARKDOWN_CHARS * 4:
        return None
    key = path
    identity = _skill_identity(st)
    with _MTIME_CACHE_LOCK:
        hit = _SKILL_TEXT_CACHE.get(key)
        if hit is not None and hit[0] == identity and isinstance(hit[1], str):
            return hit[1]
    try:
        # Read only one bounded regular file, even if it changed after discovery.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(st, opened):
                return None
            text = stream.read(MAX_SKILL_MARKDOWN_CHARS * 4 + 1).decode("utf-8")
        if not text.strip() or len(text) > MAX_SKILL_MARKDOWN_CHARS:
            return None
    except (OSError, UnicodeError):
        return None
    with _MTIME_CACHE_LOCK:
        if len(_SKILL_TEXT_CACHE) >= 64:
            _SKILL_TEXT_CACHE.clear()
        _SKILL_TEXT_CACHE[key] = (identity, text)
    return text


def normalize_person_key(raw_key: str) -> str:
    clean = (raw_key or "").strip()
    if not clean or clean.lower() in {"owner", "eigenaar", "gezinshoofd"}:
        return "owner"
    if clean.startswith("owner-") or clean == "dashboard:owner":
        return "owner"
    slug = re.sub(r"[^a-z0-9_:-]+", "_", clean.lower()).strip("_:")
    if not slug or slug == "owner":
        return "owner"
    if not slug.startswith("person:"):
        slug = f"person:{slug}"
    return slug[:72]


def resolve_principal_person_key(principal_id: str, mp_dir: Path) -> str | None:
    """Resolve a turn's `principal_id` to `'owner'` or `'person:<id>'` with strict person isolation."""
    pid = (principal_id or "").strip()
    if not pid:
        return None
    low = pid.lower()
    if low.startswith(("guest", "visitor", "household:", "group:")):
        return None
    if low.startswith("owner") or low == "dashboard:owner":
        return "owner"

    # Check sealed owner mandate in `<runtime_root>/private/mcp-owner-mandate.json`
    try:
        if len(mp_dir.parents) >= 2:
            mandate = read_json_mtime_cached(mp_dir.parents[1] / "private" / "mcp-owner-mandate.json")
            if isinstance(mandate, dict):
                owner_pid = str(mandate.get("owner_principal_id") or "").strip()
                if owner_pid and pid == owner_pid:
                    return "owner"
    except Exception:
        pass

    hh = read_json_mtime_cached(mp_dir / "household-head-state.json")
    if isinstance(hh, dict):
        owner_pid2 = str(hh.get("owner_principal_id") or "").strip()
        if owner_pid2 and pid == owner_pid2:
            return "owner"
        for m in hh.get("members") or []:
            if not isinstance(m, dict):
                continue
            if pid in {str(m.get("principal_id") or ""), str(m.get("member_id") or "")}:
                if m.get("role") == "gezinshoofd":
                    return "owner"
                if m.get("role") in ("gast", "bekende"):
                    return None
                break

    return normalize_person_key(pid)


def guest_file_blocks_private_view(path: Path, group: str, flag: str) -> bool:
    """Optional before setup. A damaged or unreadable switch grants no access."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not stat.S_ISREG(mode):
        return True
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return True
    if not isinstance(doc, dict):
        return True
    section = doc.get(group, {})
    return (not isinstance(section, dict) or doc.get("guest_mode_active", False) is not False
            or section.get(flag, False) is not False)


def is_guest_mode_active_in_mp_dir(mp_dir: Path) -> bool:
    from eva.operations.personal_calendar_routes import _is_guest_mode

    if guest_file_blocks_private_view(mp_dir / "household-head-state.json", "guest_shield", "manual_enabled"):
        return True
    # The wizard persists its switch in appliance-state, independently of the household profile.
    return mp_dir.parts[-2:] == ("work", "model-providers") and _is_guest_mode(mp_dir.parent.parent)


class HermesWorkingMemoryStore:
    """Atomic, character-bounded two-card working memory + on-demand Markdown skills library."""

    def __init__(self, mp_dir: Path) -> None:
        self.mp_dir = _ensure_private_dir(mp_dir)
        self.memory_file = self.mp_dir / "hermes-working-memory.json"
        self.skills_dir = _ensure_private_dir(self.mp_dir / "learned-skills")
        self.skills_index_file = self.mp_dir / "learned-skills-index.json"
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Working Memory (2 compact cards)
    # ------------------------------------------------------------------

    def _default_memory_doc(self) -> dict[str, Any]:
        return {
            "contract": "EvaHermesWorkingMemory/v1",
            "updated_at": _utc_now_iso(),
            "environment_and_active_jobs": [],
            "person_preferences": {},
        }

    def load_working_memory(self) -> dict[str, Any]:
        raw = read_json_mtime_cached(self.memory_file)
        if not isinstance(raw, dict):
            return self._default_memory_doc()
        env_raw = raw.get("environment_and_active_jobs")
        env_items = [
            str(x).strip()
            for x in (env_raw if isinstance(env_raw, list) else [])
            if isinstance(x, str) and str(x).strip()
        ][:MAX_ENV_CARD_ITEMS]
        prefs_raw = raw.get("person_preferences")
        prefs: dict[str, list[str]] = {}
        if isinstance(prefs_raw, dict):
            for k, v in prefs_raw.items():
                if not isinstance(k, str) or not isinstance(v, list):
                    continue
                pkey = normalize_person_key(k)
                cleaned_v = [
                    str(item).strip()
                    for item in v
                    if isinstance(item, str) and str(item).strip()
                ][:MAX_PERSON_CARD_ITEMS]
                if cleaned_v:
                    prefs[pkey] = cleaned_v
        return {
            "contract": "EvaHermesWorkingMemory/v1",
            "updated_at": str(raw.get("updated_at") or _utc_now_iso()),
            "environment_and_active_jobs": env_items,
            "person_preferences": prefs,
        }

    def _save_working_memory_unlocked(self, doc: dict[str, Any]) -> None:
        doc["contract"] = "EvaHermesWorkingMemory/v1"
        doc["updated_at"] = _utc_now_iso()
        encoded = (json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_private_bytes(self.memory_file, encoded)

    @staticmethod
    def _joined_chars(items: list[str]) -> int:
        return sum(len(x) for x in items) + max(0, len(items) - 1) * 3

    def _mutate_card_items(
        self,
        existing: list[str],
        *,
        operation: str,
        entry_text: str,
        match_or_replace: str,
        max_chars: int,
        max_items: int,
    ) -> tuple[bool, list[str], str]:
        clean_entry = re.sub(r"\s+", " ", (entry_text or "")).strip()
        clean_match = re.sub(r"\s+", " ", (match_or_replace or "")).strip().lower()
        if clean_entry and _contains_raw_secret(clean_entry):
            return False, existing, "Geweigerd: sla nooit ruwe API-sleutels, tokens of wachtwoorden op in het werkgeheugen (gebruik de kluis)."

        items = list(existing)
        if operation == "verwijder_regel":
            target = clean_match or clean_entry.lower()
            if not target:
                return False, existing, "Geef een zoekterm of tekst op om een regel uit de kaart te verwijderen."
            kept = [x for x in items if target not in x.lower()]
            if len(kept) == len(items):
                return False, existing, f"Geen regel gevonden met '{target[:60]}'."
            return True, kept, f"{len(items) - len(kept)} regel(s) opgeschoond."

        if operation == "vervang_hele_kaart":
            raw_lines = [
                re.sub(r"\s+", " ", ln.lstrip("-*• ").strip())
                for ln in (entry_text or "").splitlines()
                if ln.strip()
            ]
            deduped: list[str] = []
            seen: set[str] = set()
            for ln in raw_lines[:max_items]:
                if _contains_raw_secret(ln):
                    return False, existing, "Geweigerd: ruwe secret gedetecteerd."
                if ln.lower() not in seen:
                    seen.add(ln.lower())
                    deduped.append(ln)
            used = self._joined_chars(deduped)
            if used > max_chars:
                return (
                    False,
                    existing,
                    f"Kaart overschrijdt de limiet ({used}/{max_chars} tekens). Maak de punten compacter.",
                )
            return True, deduped, f"Kaart vervangen ({len(deduped)} regels, {used}/{max_chars} tekens)."

        # Default: voeg_toe_of_werk_bij
        if not clean_entry:
            return False, existing, "Geef een concrete tekst op voor het werkgeheugen."

        replaced = False
        topic_prefix = clean_entry.split(":", 1)[0].strip().lower() if ":" in clean_entry else ""
        new_items: list[str] = []
        for cur in items:
            cur_low = cur.lower()
            cur_prefix = cur.split(":", 1)[0].strip().lower() if ":" in cur else ""
            if not replaced and (
                (clean_match and clean_match in cur_low)
                or (topic_prefix and len(topic_prefix) >= 4 and cur_prefix == topic_prefix)
                or cur_low == clean_entry.lower()
            ):
                new_items.append(clean_entry)
                replaced = True
            else:
                new_items.append(cur)
        if not replaced:
            if len(new_items) >= max_items:
                return (
                    False,
                    existing,
                    f"Kaart telt al het maximum van {max_items} regels. Verwijder of bundel eerst afgeronde punten.",
                )
            new_items.append(clean_entry)

        used = self._joined_chars(new_items)
        if used > max_chars:
            return (
                False,
                existing,
                f"Limiet bereikt ({used}/{max_chars} tekens). Schoon eerst afgeronde klussen op of formuleer korter.",
            )
        verb = "bijgewerkt" if replaced else "toegevoegd"
        return True, new_items, f"Werkgeheugen {verb} ({used}/{max_chars} tekens in gebruik)."

    def update_environment_card(
        self,
        *,
        operation: str = "voeg_toe_of_werk_bij",
        entry_text: str = "",
        match_or_replace: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            doc = self.load_working_memory()
            ok, updated, msg = self._mutate_card_items(
                doc["environment_and_active_jobs"],
                operation=operation,
                entry_text=entry_text,
                match_or_replace=match_or_replace,
                max_chars=MAX_ENV_CARD_CHARS,
                max_items=MAX_ENV_CARD_ITEMS,
            )
            if ok:
                doc["environment_and_active_jobs"] = updated
                self._save_working_memory_unlocked(doc)
            used = self._joined_chars(doc["environment_and_active_jobs"])
            return {
                "ok": ok,
                "card": "environment_and_active_jobs",
                "items": doc["environment_and_active_jobs"],
                "used_chars": used,
                "max_chars": MAX_ENV_CARD_CHARS,
                "summary_nl": msg,
                "message_nl": msg,
            }

    def update_person_card(
        self,
        *,
        person_key: str = "owner",
        operation: str = "voeg_toe_of_werk_bij",
        entry_text: str = "",
        match_or_replace: str = "",
    ) -> dict[str, Any]:
        pkey = normalize_person_key(person_key)
        with self._lock:
            doc = self.load_working_memory()
            prefs = dict(doc.get("person_preferences") or {})
            cur_list = list(prefs.get(pkey) or [])
            ok, updated, msg = self._mutate_card_items(
                cur_list,
                operation=operation,
                entry_text=entry_text,
                match_or_replace=match_or_replace,
                max_chars=MAX_PERSON_CARD_CHARS,
                max_items=MAX_PERSON_CARD_ITEMS,
            )
            if ok:
                if updated:
                    prefs[pkey] = updated
                else:
                    prefs.pop(pkey, None)
                doc["person_preferences"] = prefs
                self._save_working_memory_unlocked(doc)
            final_list = list(prefs.get(pkey) or [])
            used = self._joined_chars(final_list)
            return {
                "ok": ok,
                "card": "person_preferences",
                "person_key": pkey,
                "items": final_list,
                "used_chars": used,
                "max_chars": MAX_PERSON_CARD_CHARS,
                "summary_nl": msg,
                "message_nl": msg,
            }

    def status_snapshot(self, *, person_key: str | None = None) -> dict[str, Any]:
        doc = self.load_working_memory()
        env_items = doc["environment_and_active_jobs"]
        prefs = doc["person_preferences"]
        if person_key is not None:
            pkey = normalize_person_key(person_key)
            scoped_prefs = {pkey: list(prefs.get(pkey) or [])}
        else:
            scoped_prefs = prefs
        skills = self.list_skills()
        return {
            "ok": True,
            "contract": "EvaHermesWorkingMemory/v1",
            "environment_and_active_jobs": {
                "items": env_items,
                "used_chars": self._joined_chars(env_items),
                "max_chars": MAX_ENV_CARD_CHARS,
            },
            "person_preferences": {
                k: {
                    "items": v,
                    "used_chars": self._joined_chars(v),
                    "max_chars": MAX_PERSON_CARD_CHARS,
                }
                for k, v in scoped_prefs.items()
            },
            "skills_count": len(skills),
            "skills": skills,
            "summary_nl": (
                f"Werkgeheugen geladen ({len(env_items)} klus/omgevingsregels, "
                f"{len(skills)} herbruikbare skills)."
            ),
        }

    # ------------------------------------------------------------------
    # Self-Learning On-Demand Skills Library (`agentskills.io` `SKILL.md` + legacy `*.md`)
    # ------------------------------------------------------------------

    def _resolve_skill_md_path(self, sid: str) -> Path | None:
        if not isinstance(sid, str) or not _SKILL_ID_RE.fullmatch(sid):
            return None
        if self.skills_dir.is_symlink():
            return None
        folder = self.skills_dir / sid
        skill_md = folder / "SKILL.md"
        try:
            if not folder.is_symlink() and folder.is_dir() and not skill_md.is_symlink() and skill_md.is_file():
                return skill_md
        except OSError:
            pass
        legacy_md = self.skills_dir / f"{sid}.md"
        try:
            if not legacy_md.is_symlink() and legacy_md.is_file():
                return legacy_md
        except OSError:
            pass
        return None

    def _discover_dropin_skill_dirs(self) -> dict[str, dict[str, Any]]:
        """Mtime-cached discovery of drop-in open-source `learned-skills/<slug>/SKILL.md` directories."""
        try:
            if self.skills_dir.is_symlink() or not self.skills_dir.is_dir():
                return {}
            dir_st = self.skills_dir.stat()
            subdirs: list[tuple[str, Path, os.stat_result]] = []
            for child in sorted(self.skills_dir.iterdir(), key=lambda p: p.name):
                name = child.name
                if not _SKILL_ID_RE.fullmatch(name) or child.is_symlink() or not child.is_dir():
                    continue
                skill_md = child / "SKILL.md"
                if skill_md.is_symlink() or not skill_md.is_file():
                    continue
                st = skill_md.stat()
                if st.st_size <= 0 or st.st_size > MAX_SKILL_MARKDOWN_CHARS * 4:
                    continue
                subdirs.append((name, skill_md, st))
        except OSError:
            return {}

        if not subdirs:
            return {}

        sig = (
            dir_st.st_mtime_ns,
            tuple((name, _skill_identity(info)) for name, _, info in subdirs),
        )
        cache_key = str(self.skills_dir)
        with _MTIME_CACHE_LOCK:
            cached = _DROPIN_SKILLS_CACHE.get(cache_key)
            if cached is not None and cached[0] == sig:
                return {k: _clone_skill_meta(v) for k, v in cached[1].items()}

        discovered: dict[str, dict[str, Any]] = {}
        for sid, skill_md, info in subdirs:
            if len(discovered) >= MAX_SKILLS_COUNT:
                break
            raw_text = read_text_mtime_cached(skill_md)
            if not raw_text:
                continue
            if _contains_raw_secret(raw_text):
                continue
            fm, body = parse_skill_md_frontmatter(raw_text)
            if _skill_doc_contains_raw_secret(raw_text, fm):
                continue
            title_val = fm.get("title")
            name_val = fm.get("name")
            desc_val = fm.get("description")
            title_cand = title_val if isinstance(title_val, str) else None
            name_cand = name_val if isinstance(name_val, str) else None
            raw_title = (title_cand or name_cand or sid).strip()
            clean_title = re.sub(r"\s+", " ", raw_title)[:100] or sid
            raw_desc = desc_val.strip() if isinstance(desc_val, str) else ""
            if not raw_desc:
                first_line = next((ln.lstrip("# ").strip() for ln in body.splitlines() if ln.strip()), clean_title)
                raw_desc = first_line
            clean_summary = re.sub(r"\s+", " ", raw_desc)[:200] or clean_title
            raw_trigs = fm.get("triggers")
            trigs: list[str] = []
            if isinstance(raw_trigs, list):
                trigs = [t.strip().lower()[:60] for t in raw_trigs[:10] if isinstance(t, str) and t.strip()]
            elif isinstance(raw_trigs, str):
                trigs = [t.strip().lower()[:60] for t in re.split(r"[,;\n]+", raw_trigs) if t.strip()][:10]
            if not trigs:
                trigs = [
                    w for w in re.split(r"\W+", f"{clean_title} {clean_summary}".lower())
                    if len(w) >= 3 and w not in _STOPWORDS_NL
                ][:5]
            if (
                _contains_raw_secret(clean_title)
                or _contains_raw_secret(clean_summary)
                or any(_contains_raw_secret(t) for t in trigs)
            ):
                continue
            ver_raw = fm.get("version", 1)
            version = int(ver_raw) if isinstance(ver_raw, int) and not isinstance(ver_raw, bool) and ver_raw >= 1 else 1
            updated_iso = datetime.fromtimestamp(info.st_mtime_ns / 1_000_000_000, tz=UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            discovered[sid] = {
                "skill_id": sid,
                "title": clean_title,
                "triggers": list(dict.fromkeys(trigs)),
                "summary": clean_summary,
                "version": version,
                "usage_count": 0,
                "updated_at": updated_iso,
                "format": "agentskills_v1",
                "source": "dropin_skill_md",
            }

        with _MTIME_CACHE_LOCK:
            if len(_DROPIN_SKILLS_CACHE) >= 64:
                _DROPIN_SKILLS_CACHE.clear()
            _DROPIN_SKILLS_CACHE[cache_key] = (sig, {k: _clone_skill_meta(v) for k, v in discovered.items()})
        return discovered

    def _read_persisted_skills_index(self) -> dict[str, dict[str, Any]]:
        raw = read_json_mtime_cached(self.skills_index_file)
        out: dict[str, dict[str, Any]] = {}
        if isinstance(raw, dict):
            skills_raw = raw.get("skills")
            if isinstance(skills_raw, dict):
                for sid, meta in skills_raw.items():
                    if isinstance(sid, str) and _SKILL_ID_RE.fullmatch(sid) and isinstance(meta, dict):
                        out[sid] = _clone_skill_meta(meta)
        return out

    def _load_skills_index(self) -> dict[str, dict[str, Any]]:
        persisted = self._read_persisted_skills_index()
        discovered = self._discover_dropin_skill_dirs()
        out: dict[str, dict[str, Any]] = {}
        for sid, meta in persisted.items():
            if meta.get("source") == "dropin_skill_md":
                live_dropin = discovered.get(sid)
                if live_dropin is None:
                    continue
                refreshed = _clone_skill_meta(live_dropin)
                refreshed["usage_count"] = int(meta.get("usage_count") or 0)
                out[sid] = refreshed
            else:
                out[sid] = meta
        for sid, meta in discovered.items():
            if sid not in out and len(out) < MAX_SKILLS_COUNT:
                out[sid] = meta
        return out

    def _save_skills_index_unlocked(self, skills_map: dict[str, dict[str, Any]]) -> None:
        payload = {
            "contract": "EvaLearnedSkillsIndex/v1",
            "updated_at": _utc_now_iso(),
            "skills": skills_map,
        }
        encoded = (json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_private_bytes(self.skills_index_file, encoded)

    def list_skills(self) -> list[dict[str, Any]]:
        return self._listed_skills(self._load_skills_index())

    @staticmethod
    def _listed_skills(skills_map: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        rows = sorted(
            skills_map.values(),
            key=lambda x: str(x.get("updated_at") or ""),
            reverse=True,
        )
        return [
            {
                "skill_id": str(r.get("skill_id") or ""),
                "title": str(r.get("title") or ""),
                "triggers": list(r.get("triggers") or []),
                "summary": str(r.get("summary") or ""),
                "version": int(r.get("version") or 1),
                "usage_count": int(r.get("usage_count") or 0),
                "updated_at": str(r.get("updated_at") or ""),
            }
            for r in rows
            if r.get("skill_id")
        ]

    def save_skill(
        self,
        *,
        skill_id: str,
        title: str,
        triggers: list[str] | str,
        summary: str,
        content_md: str,
    ) -> dict[str, Any]:
        sid = skill_id if skill_id else _slugify_skill_id(title)
        clean_title = re.sub(r"\s+", " ", (title or sid)).strip()[:100]
        clean_summary = re.sub(r"\s+", " ", (summary or clean_title)).strip()[:200]
        clean_md = (content_md or "").strip()
        if not _SKILL_ID_RE.fullmatch(sid) or not clean_md:
            return {"ok": False, "message_nl": "Geef een naam van 1 tot 64 tekens en een concreet stappenplan op."}
        if len(clean_md) > MAX_SKILL_MARKDOWN_CHARS:
            return {
                "ok": False,
                "message_nl": f"Skill-inhoud is te groot ({len(clean_md)}/{MAX_SKILL_MARKDOWN_CHARS} tekens). Houd het recept compact.",
            }
        if isinstance(triggers, str):
            raw_trigs = [t.strip() for t in re.split(r"[,;\n]+", triggers) if t.strip()]
        else:
            raw_trigs = [str(t).strip() for t in triggers if str(t).strip()]
        if (
            _skill_doc_contains_raw_secret(clean_md)
            or _contains_raw_secret(clean_summary)
            or _contains_raw_secret(clean_title)
            or any(_contains_raw_secret(t) for t in raw_trigs)
        ):
            return {
                "ok": False,
                "message_nl": "Geweigerd: sla geen ruwe wachtwoorden of API-sleutels op in een skill (verwijs naar het kluis-ID).",
            }
        norm_trigs: list[str] = []
        seen_t: set[str] = set()
        for t in raw_trigs[:10]:
            tl = t.lower()[:60]
            if tl and tl not in seen_t:
                seen_t.add(tl)
                norm_trigs.append(tl)
        if not norm_trigs:
            norm_trigs = [w for w in re.split(r"\W+", clean_title.lower()) if len(w) >= 3 and w not in _STOPWORDS_NL][:5]

        with self._lock:
            skills_map = self._load_skills_index()
            if sid not in skills_map and len(skills_map) >= MAX_SKILLS_COUNT:
                return {
                    "ok": False,
                    "message_nl": f"Skills-bibliotheek bevat al {MAX_SKILLS_COUNT} skills; verwijder of bundel eerst een verouderde skill.",
                }
            prev = skills_map.get(sid)
            version = (int(prev.get("version") or 1) + 1) if isinstance(prev, dict) else 1
            usage_count = int(prev.get("usage_count") or 0) if isinstance(prev, dict) else 0
            now_iso = _utc_now_iso()

            if self.skills_dir.is_symlink():
                return {"ok": False, "message_nl": "Geweigerd: skills-map is een symlink."}
            skill_folder = self.skills_dir / sid
            if skill_folder.is_symlink() or (skill_folder.exists() and not skill_folder.is_dir()):
                return {"ok": False, "message_nl": f"Geweigerd: skill-map '{sid}' is geen reguliere map."}
            md_path = skill_folder / "SKILL.md"
            if md_path.is_symlink() or (md_path.exists() and not md_path.is_file()):
                return {"ok": False, "message_nl": f"Geweigerd: skill-bestand '{sid}/SKILL.md' is een symlink of ongeldig."}
            existing = self._resolve_skill_md_path(sid)
            previous = read_text_mtime_cached(existing) if existing else ""
            if previous is None:
                return {"ok": False, "message_nl": "Het bestaande stappenplan kon niet veilig worden gelezen."}
            try:
                full_doc = format_skill_md(
                    skill_id=sid, title=clean_title, triggers=norm_trigs,
                    summary=clean_summary, version=version, body_md=clean_md, previous=previous,
                )
            except ValueError:
                return {"ok": False, "message_nl": "Controleer de licentie en kopgegevens. Het bestand is niet gewijzigd."}
            if _skill_doc_contains_raw_secret(full_doc):
                return {
                    "ok": False,
                    "message_nl": "Geweigerd: sla geen ruwe wachtwoorden of API-sleutels op in een skill (verwijs naar het kluis-ID).",
                }
            if len(full_doc) > MAX_SKILL_MARKDOWN_CHARS:
                return {
                    "ok": False,
                    "message_nl": f"Skill-inhoud inclusief frontmatter is te groot ({len(full_doc)}/{MAX_SKILL_MARKDOWN_CHARS} tekens).",
                }
            _atomic_write_private_bytes(md_path, full_doc.encode("utf-8"))
            legacy_flat = self.skills_dir / f"{sid}.md"
            if legacy_flat.is_file() and not legacy_flat.is_symlink():
                legacy_flat.unlink(missing_ok=True)

            meta = {
                "skill_id": sid,
                "title": clean_title,
                "triggers": norm_trigs,
                "summary": clean_summary,
                "version": version,
                "usage_count": usage_count,
                "updated_at": now_iso,
                "format": "agentskills_v1",
            }
            persisted = self._read_persisted_skills_index()
            persisted[sid] = meta
            self._save_skills_index_unlocked(persisted)

        verb = "bijgewerkt naar v" + str(version) if version > 1 else "opgeslagen"
        msg = f"Herbruikbare skill '{clean_title}' (`{sid}`) {verb}."
        return {
            "ok": True,
            "skill": meta,
            "summary_nl": msg,
            "message_nl": msg,
        }

    def load_skill(self, skill_id_or_query: str, *, bump_usage: bool = True) -> dict[str, Any]:
        target = (skill_id_or_query or "").strip()
        if not target:
            return {"ok": False, "message_nl": "Geef een `skill_id` of zoekterm op om te laden."}
        sid_candidate = _slugify_skill_id(target)
        with self._lock:
            skills_map = self._load_skills_index()
            meta = skills_map.get(target.lower()) or skills_map.get(sid_candidate)
            if meta is None:
                matches = self.match_skills_for_text(target, limit=1, max_chars_per_skill=MAX_SKILL_MARKDOWN_CHARS)
                if matches:
                    meta = skills_map.get(matches[0]["skill_id"])
            if meta is None:
                return {
                    "ok": False,
                    "available_skills": [s["skill_id"] for s in self.list_skills()[:16]],
                    "message_nl": f"Geen skill gevonden voor '{target[:60]}'.",
                }
            sid = str(meta["skill_id"])
            md_path = self._resolve_skill_md_path(sid)
            content = (read_text_mtime_cached(md_path) or "") if md_path is not None else ""
            if not content:
                return {"ok": False, "message_nl": "Het stappenplan ontbreekt of kan niet veilig worden gelezen."}
            if _skill_doc_contains_raw_secret(content):
                return {"ok": False, "message_nl": f"Skill '{sid}' bevat een ruw geheim en wordt niet geladen."}
            if bump_usage:
                meta = _clone_skill_meta(meta)
                meta["usage_count"] = int(meta.get("usage_count") or 0) + 1
                persisted = self._read_persisted_skills_index()
                persisted[sid] = meta
                self._save_skills_index_unlocked(persisted)
        return {
            "ok": True,
            "skill": meta,
            "content_md": content,
            "summary_nl": f"Skill '{meta.get('title')}' (`{sid}`, v{meta.get('version', 1)}) on-demand geladen.",
            "message_nl": f"Skill '{meta.get('title')}' geladen.",
        }

    def delete_skill(self, skill_id: str) -> dict[str, Any]:
        with self._lock:
            skills_map = self._load_skills_index()
            target_id = skill_id.strip().lower()
            if target_id not in skills_map:
                return {"ok": False, "message_nl": f"Skill '{skill_id}' bestaat niet."}
            removed = skills_map.pop(target_id)
            persisted = self._read_persisted_skills_index()
            if target_id in persisted:
                persisted.pop(target_id)
                self._save_skills_index_unlocked(persisted)
            legacy_flat = self.skills_dir / f"{target_id}.md"
            if not legacy_flat.is_symlink():
                legacy_flat.unlink(missing_ok=True)
            skill_folder = self.skills_dir / target_id
            if not skill_folder.is_symlink() and skill_folder.is_dir():
                skill_md = skill_folder / "SKILL.md"
                if not skill_md.is_symlink():
                    skill_md.unlink(missing_ok=True)
                try:
                    skill_folder.rmdir()
                except OSError:
                    pass
        msg = f"Skill '{removed.get('title', target_id)}' verwijderd."
        return {"ok": True, "removed_skill_id": target_id, "summary_nl": msg, "message_nl": msg}

    @staticmethod
    def _compact_catalog_line(skills: list[dict[str, Any]]) -> str:
        if not skills:
            return ""
        parts = []
        for s in skills:
            trigs = ", ".join((s.get("triggers") or [])[:3])
            parts.append(f"{s['skill_id']} ({s['title']}{': ' + trigs if trigs else ''})")
        return (
            "Zelfgeleerde on-demand Skills-bibliotheek (laad volledig stappenplan alleen wanneer nodig via "
            "`beheer_werkgeheugen_en_skills(actie='laad_skill', doel_of_skill_id=...)`): "
            + " ; ".join(parts)
        )

    def iter_prompt_skill_lines(self, query_text: str) -> Iterator[str]:
        """Use one index snapshot for the catalog and this turn's on-demand matches."""
        skills_map = self._load_skills_index()
        catalog = self._compact_catalog_line(self._listed_skills(skills_map)[:12])
        if catalog:
            yield catalog
        for match in self.match_skills_for_text(
            query_text, limit=2, max_chars_per_skill=1500, _skills_map=skills_map,
        ):
            yield (
                f"On-demand geladen eigen Skill '{match['title']}' (`{match['skill_id']}`, v{match['version']} — controleer of de stappen passen en toegestaan zijn):\n"
                + str(match["content_md"])
            )

    def match_skills_for_text(
        self,
        query_text: str,
        *,
        limit: int = 2,
        max_chars_per_skill: int = 1600,
        _skills_map: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Fast `<0.2ms` mtime-cached trigger matcher; loads `.md` ONLY for genuinely matching skills."""
        q_low = (query_text or "").strip().lower()
        if len(q_low) < 4:
            return []
        q_tokens = {
            w
            for w in re.split(r"\W+", q_low)
            if len(w) >= 3 and w not in _STOPWORDS_NL
        }
        if not q_tokens:
            return []

        skills_map = self._load_skills_index() if _skills_map is None else _skills_map
        if not skills_map:
            return []

        scored: list[tuple[int, dict[str, Any]]] = []
        for sid, meta in skills_map.items():
            score = 0
            title_low = str(meta.get("title") or "").lower()
            summary_low = str(meta.get("summary") or "").lower()
            sid_words = set(re.split(r"[_-]+", sid.lower()))
            if sid in q_low and (len(sid) >= 3 or re.search(rf"\b{re.escape(sid)}\b", q_low)):
                score += 80
            if title_low and len(title_low) >= 4 and title_low in q_low:
                score += 70
            for trig in meta.get("triggers") or []:
                trig_low = str(trig).strip().lower()
                if not trig_low:
                    continue
                if trig_low in q_low and (len(trig_low) >= 3 or re.search(rf"\b{re.escape(trig_low)}\b", q_low)):
                    score += 45 if " " in trig_low else 30
                else:
                    trig_toks = {w for w in re.split(r"\W+", trig_low) if len(w) >= 3 and w not in _STOPWORDS_NL}
                    overlap = len(q_tokens & trig_toks)
                    if overlap >= 2:
                        score += overlap * 18
            hay_toks = (
                {w for w in re.split(r"\W+", f"{title_low} {summary_low}") if len(w) >= 3 and w not in _STOPWORDS_NL}
                | sid_words
            )
            score += len(q_tokens & hay_toks) * 12
            if score >= 28:
                scored.append((score, meta))

        if not scored:
            return []
        scored.sort(key=lambda pair: (-pair[0], str(pair[1].get("updated_at") or "")))
        results: list[dict[str, Any]] = []
        for score, meta in scored[: max(1, limit)]:
            sid = str(meta["skill_id"])
            md_path = self._resolve_skill_md_path(sid)
            if md_path is None:
                continue
            md = (read_text_mtime_cached(md_path) or "").strip()
            if not md or _skill_doc_contains_raw_secret(md):
                continue
            _, body = parse_skill_md_frontmatter(md)
            if not body.strip():
                continue
            results.append(
                {
                    "skill_id": sid,
                    "title": str(meta.get("title") or sid),
                    "version": int(meta.get("version") or 1),
                    "score": score,
                    "content_md": body.strip()[:max_chars_per_skill],
                }
            )
        return results


def render_prompt_prefix_working_memory(*, mp_dir: Path, principal_id: str, audience_kind: str) -> str:
    """Render Eva's deterministic prompt-prefix Working Memory (`<0.1ms` mtime-cached) with strict person isolation."""
    if audience_kind != "private_person":
        return ""
    if is_guest_mode_active_in_mp_dir(mp_dir):
        return ""
    person_key = resolve_principal_person_key(principal_id, mp_dir)
    if person_key is None:
        return ""

    raw = read_json_mtime_cached(mp_dir / "hermes-working-memory.json")
    if not isinstance(raw, dict):
        return ""

    sections: list[str] = []
    if person_key == "owner":
        env_raw = raw.get("environment_and_active_jobs")
        if isinstance(env_raw, list):
            env_lines = [str(x).strip()[:280] for x in env_raw[:MAX_ENV_CARD_ITEMS] if isinstance(x, str) and str(x).strip()]
            if env_lines:
                sections.append(
                    "Kaart 1 — Omgeving & lopende klussen (door jou zelf actueel gehouden via `beheer_werkgeheugen_en_skills`):\n"
                    + "\n".join(f"  - {ln}" for ln in env_lines)
                )

    prefs_map = raw.get("person_preferences")
    if isinstance(prefs_map, dict):
        person_list = prefs_map.get(person_key)
        if isinstance(person_list, list):
            pref_lines = [
                str(x).strip()[:240]
                for x in person_list[:MAX_PERSON_CARD_ITEMS]
                if isinstance(x, str) and str(x).strip()
            ]
            if pref_lines:
                sections.append(
                    f"Kaart 2 — Werkvoorkeuren voor deze persoon ({person_key}, strikt persoonlijk):\n"
                    + "\n".join(f"  - {ln}" for ln in pref_lines)
                )

    if not sections:
        return ""
    return "Parate Hermes-werkgeheugenkaarten (stabiel prefix):\n" + "\n".join(sections) + "\n\n"
