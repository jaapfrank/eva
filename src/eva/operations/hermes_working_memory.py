"""Per-person working cards and a private on-demand skill library.

The store owns filesystem checks, decoding, locking and private writes.
Card limits, edits, matching and prompt projections run in the native engine.
"""

from __future__ import annotations

import json
import os
import re
import stat
import threading
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from eva.application.task_runtime import engine
from eva.operations.private_file_owner import ensure_private_dir, write_private_state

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

_STOPWORDS_NL = frozenset({
    "het", "een", "van", "voor", "wat", "waar", "hoe", "wie", "kan", "kun", "mijn", "onze",
    "ons", "met", "naar", "over", "even", "eva", "wil", "heb", "hebt", "zijn", "niet", "wel",
    "ook", "nog", "dan", "dat", "deze", "dit", "doe", "maak", "zet",
})

_MTIME_CACHE_LOCK = threading.Lock()
_MTIME_CACHE: dict[Path, tuple[tuple[int, ...], dict[str, Any]]] = {}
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


def _skill_options(document: str) -> tuple[dict[str, Any], str]:
    """Retain portable file metadata. It grants no permissions to the host."""
    fields, body = parse_skill_md_frontmatter(document)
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
    return options, body


def _merge_skill_options(previous: str, incoming: str) -> tuple[dict[str, Any], str]:
    options, _ = _skill_options(previous)
    new, body = _skill_options(incoming)
    if "license" in options and "license" in new and options["license"] != new["license"]:
        raise ValueError("conflicting skill license")
    if "metadata" in new:
        previous_meta = options.get("metadata", {})
        for key in ("author", "source"):
            if key in previous_meta and key in new["metadata"] and previous_meta[key] != new["metadata"][key]:
                raise ValueError("conflicting skill origin")
        new["metadata"] = {**previous_meta, **new["metadata"]}
    return {**options, **new}, body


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
    options, stripped_body = _merge_skill_options(previous, body_md)
    clean_body = stripped_body.strip()
    frontmatter: dict[str, Any] = {
        "name": skill_id,
        "title": title,
        "description": summary,
        **options,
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


def _file_identity(st: os.stat_result) -> tuple[int, ...]:
    # An atomic replacement can preserve both size and modification time.
    return (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)


def _read_regular(path: Path, expected: os.stat_result, limit: int = -1) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or _file_identity(opened) != _file_identity(expected):
            raise OSError("file changed before reading")
        return stream.read(limit).decode("utf-8")


def read_json_mtime_cached(path: Path) -> dict[str, Any] | None:
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            return None
        identity = _file_identity(st)
        with _MTIME_CACHE_LOCK:
            hit = _MTIME_CACHE.get(path)
            if hit is not None and hit[0] == identity:
                return hit[1]
        parsed = json.loads(_read_regular(path, st))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    with _MTIME_CACHE_LOCK:
        if len(_MTIME_CACHE) >= 64:
            _MTIME_CACHE.clear()
        _MTIME_CACHE[path] = (identity, parsed)
    return parsed


def read_text_mtime_cached(path: Path) -> str | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= MAX_SKILL_MARKDOWN_CHARS * 4:
        return None
    key = path
    identity = _file_identity(st)
    with _MTIME_CACHE_LOCK:
        hit = _SKILL_TEXT_CACHE.get(key)
        if hit is not None and hit[0] == identity and isinstance(hit[1], str):
            return hit[1]
    try:
        text = _read_regular(path, st, MAX_SKILL_MARKDOWN_CHARS * 4 + 1)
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
    return engine().working_person_key(raw_key or "")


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
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not stat.S_ISREG(info.st_mode):
        return True
    try:
        doc = json.loads(_read_regular(path, info))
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
        self.mp_dir = ensure_private_dir(mp_dir)
        self.memory_file = self.mp_dir / "hermes-working-memory.json"
        self.skills_dir = ensure_private_dir(self.mp_dir / "learned-skills")
        self.skills_index_file = self.mp_dir / "learned-skills-index.json"
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Working Memory (2 compact cards)
    # ------------------------------------------------------------------

    def load_working_memory(self) -> dict[str, Any]:
        raw = read_json_mtime_cached(self.memory_file)
        if not isinstance(raw, dict):
            raw = {}
        env, prefs = engine().working_cards(raw, MAX_ENV_CARD_ITEMS, MAX_PERSON_CARD_ITEMS)
        return {
            "contract": "EvaHermesWorkingMemory/v1",
            "updated_at": str(raw.get("updated_at") or _utc_now_iso()),
            "environment_and_active_jobs": env,
            "person_preferences": prefs,
        }

    def _save_working_memory_unlocked(self, doc: dict[str, Any]) -> None:
        doc["contract"] = "EvaHermesWorkingMemory/v1"
        doc["updated_at"] = _utc_now_iso()
        encoded = (json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        write_private_state(self.memory_file, encoded)

    def _edit_card(
        self, person: str | None, operation: str, entry: str, match: str,
    ) -> dict[str, Any]:
        limits = (
            (MAX_ENV_CARD_ITEMS, MAX_ENV_CARD_CHARS) if person is None
            else (MAX_PERSON_CARD_ITEMS, MAX_PERSON_CARD_CHARS)
        )
        with self._lock:
            doc = self.load_working_memory()
            result = engine().working_edit(doc, operation, entry or "", match or "", limits, _contains_raw_secret, person)
            if result["ok"]:
                self._save_working_memory_unlocked(doc)
            return result

    def update_environment_card(
        self,
        *,
        operation: str = "voeg_toe_of_werk_bij",
        entry_text: str = "",
        match_or_replace: str = "",
    ) -> dict[str, Any]:
        return self._edit_card(None, operation, entry_text, match_or_replace)

    def update_person_card(
        self,
        *,
        person_key: str = "owner",
        operation: str = "voeg_toe_of_werk_bij",
        entry_text: str = "",
        match_or_replace: str = "",
    ) -> dict[str, Any]:
        return self._edit_card(person_key or "owner", operation, entry_text, match_or_replace)

    def status_snapshot(self, *, person_key: str | None = None) -> dict[str, Any]:
        return engine().working_status(
            self.load_working_memory(), self.list_skills(), MAX_ENV_CARD_CHARS, MAX_PERSON_CARD_CHARS, person_key,
        )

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
            dir_st = self.skills_dir.lstat()
            if not stat.S_ISDIR(dir_st.st_mode):
                return {}
            subdirs: list[tuple[str, Path, os.stat_result]] = []
            for child in sorted(self.skills_dir.iterdir(), key=lambda p: p.name):
                name = child.name
                if not _SKILL_ID_RE.fullmatch(name):
                    continue
                try:
                    if not stat.S_ISDIR(child.lstat().st_mode):
                        continue
                    skill_md = child / "SKILL.md"
                    st = skill_md.lstat()
                except (FileNotFoundError, NotADirectoryError):
                    continue
                if stat.S_ISREG(st.st_mode) and 0 < st.st_size <= MAX_SKILL_MARKDOWN_CHARS * 4:
                    subdirs.append((name, skill_md, st))
        except OSError:
            return {}

        if not subdirs:
            return {}

        sig = (
            dir_st.st_mtime_ns,
            tuple((name, _file_identity(info)) for name, _, info in subdirs),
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
            if fm and _mapping_contains_raw_secret(fm):
                continue
            title, name, desc = fm.get("title"), fm.get("name"), fm.get("description")
            fields = engine().working_skill_fields(
                (title if isinstance(title, str) else "") or (name if isinstance(name, str) else "") or sid,
                desc if isinstance(desc, str) else "", body, sid, fm.get("triggers"), True,
                _STOPWORDS_NL, _contains_raw_secret,
            )
            if fields is None:
                continue
            clean_title, clean_summary, trigs = fields
            ver_raw = fm.get("version", 1)
            version = int(ver_raw) if isinstance(ver_raw, int) and not isinstance(ver_raw, bool) and ver_raw >= 1 else 1
            updated_iso = datetime.fromtimestamp(info.st_mtime_ns / 1_000_000_000, tz=UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            discovered[sid] = {
                "skill_id": sid,
                "title": clean_title,
                "triggers": trigs,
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
        write_private_state(self.skills_index_file, encoded)

    def list_skills(self) -> list[dict[str, Any]]:
        return engine().working_list(self._load_skills_index())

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
        clean_md = (content_md or "").strip()
        if not _SKILL_ID_RE.fullmatch(sid) or not clean_md:
            return {"ok": False, "message_nl": "Geef een naam van 1 tot 64 tekens en een concreet stappenplan op."}
        if len(clean_md) > MAX_SKILL_MARKDOWN_CHARS:
            return {
                "ok": False,
                "message_nl": f"Skill-inhoud is te groot ({len(clean_md)}/{MAX_SKILL_MARKDOWN_CHARS} tekens). Houd het recept compact.",
            }
        fields = engine().working_skill_fields(
            title or sid, summary or "", "", sid, triggers, False, _STOPWORDS_NL, _contains_raw_secret,
        )
        if fields is None or _skill_doc_contains_raw_secret(clean_md):
            return {
                "ok": False,
                "message_nl": "Geweigerd: sla geen ruwe wachtwoorden of API-sleutels op in een skill (verwijs naar het kluis-ID).",
            }
        clean_title, clean_summary, norm_trigs = fields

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
            write_private_state(md_path, full_doc.encode("utf-8"))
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
                matches = self.match_skills_for_text(
                    target, limit=1, max_chars_per_skill=MAX_SKILL_MARKDOWN_CHARS, _skills_map=skills_map,
                )
                if matches:
                    meta = skills_map.get(matches[0]["skill_id"])
            if meta is None:
                return {
                    "ok": False,
                    "available_skills": [s["skill_id"] for s in engine().working_list(skills_map)[:16]],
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

    def iter_prompt_skill_lines(self, query_text: str) -> Iterator[str]:
        """Use one index snapshot for the catalog and this turn's on-demand matches."""
        skills_map = self._load_skills_index()
        catalog = engine().working_catalog(skills_map)
        if catalog:
            yield (
                "Zelfgeleerde on-demand Skills-bibliotheek (laad volledig stappenplan alleen wanneer nodig via "
                "`beheer_werkgeheugen_en_skills(actie='laad_skill', doel_of_skill_id=...)`): "
                + catalog
            )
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
        """Only open the Markdown files selected by the native ranker."""
        scored = engine().working_rank(
            query_text or "", max(1, limit), _STOPWORDS_NL, self._load_skills_index, _skills_map,
        )
        results: list[dict[str, Any]] = []
        for score, meta in scored:
            sid = str(meta["skill_id"])
            md_path = self._resolve_skill_md_path(sid)
            if md_path is None:
                continue
            md = (read_text_mtime_cached(md_path) or "").strip()
            if not md or _contains_raw_secret(md):
                continue
            fm, body = parse_skill_md_frontmatter(md)
            if (fm and _mapping_contains_raw_secret(fm)) or not body.strip():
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

    sections = engine().working_prefix(raw, person_key, MAX_ENV_CARD_ITEMS, MAX_PERSON_CARD_ITEMS)
    if not sections:
        return ""
    return "Parate werkgeheugenkaarten (stabiel prefix):\n" + sections + "\n\n"
