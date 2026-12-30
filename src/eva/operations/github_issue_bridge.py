"""Privacy-safe GitHub Issues bridge for Eva using official GitHub OAuth Device Flow (#29)."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

from eva.operations.installer_identity_storage import atomic_write_private

# Official public GitHub CLI OAuth Device Flow client ID (no client secret required;
# overridable via EVA_GITHUB_OAUTH_CLIENT_ID for a custom GitHub App / OAuth App).
DEFAULT_GITHUB_DEVICE_CLIENT_ID = "178c6fc778ccc68e1d6a"
DEFAULT_GITHUB_DEVICE_SCOPE = "repo"
EVA_REPORTED_LABEL = "gemeld-door-eva"
VALID_KINDS = frozenset({"bug", "enhancement"})
VALID_PRIORITIES = frozenset({"P0-urgent", "P1-hoog", "P2-normaal"})

HttpJsonFn = Callable[
    [str, str, Mapping[str, str], Mapping[str, Any] | None],
    tuple[int, dict[str, Any] | list[Any]],
]

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN " + r"(?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"\b(?:gh" + r"p_|gh" + r"o_|github_" + r"pat_)[A-Za-z0-9_]{16,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bsk-" + r"(?:proj-|live-|ant-)?[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAI" + r"za[0-9A-Za-z_-]{35}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\b[0-9]{8,10}:AA[A-Za-z0-9_-]{33}\b"), "[REDACTED_TELEGRAM_TOKEN]"),
    (re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/-]{16,}\b", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"postgres(?:ql)?://[^\s'\"`]+", re.IGNORECASE), "[REDACTED_DB_DSN]"),
    (
        re.compile(
            r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
        ),
        "[PRIVATE_LAN_IP]",
    ),
    (re.compile(r"\b[a-zA-Z0-9-]+\.[a-zA-Z0-9-]+\.ts\.net\b", re.IGNORECASE), "[PRIVATE_TAILSCALE_HOST]"),
    (re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"'`]+"), r"C:\\Users\\[USER]"),
    (re.compile(r"/home/[a-zA-Z0-9._-]+/"), "/home/[USER]/"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED_EMAIL]"),
)

_STOPWORDS = frozenset(
    "de het een en van op in te voor met bij naar uit aan als dat die dit niet wel ook "
    "nog maar kan wordt zijn eva bug idee issue the and for with".split()
)


def _redactor(extra_redactions: Iterable[str]) -> Callable[[str], str]:
    names = {str(name or "").strip() for name in extra_redactions}
    personal = tuple(
        (re.compile(rf"\b{re.escape(name)}\b", re.IGNORECASE), "[GEZINSLID]")
        for name in sorted(names, key=len, reverse=True) if len(name) >= 3
    )
    patterns = _SECRET_PATTERNS + personal

    def clean(text: str) -> str:
        value = str(text or "")
        for pattern, replacement in patterns:
            value = pattern.sub(replacement, value)
        return value.strip()

    return clean


def sanitize_github_text(text: str, *, extra_redactions: Iterable[str] = ()) -> str:
    """Strip credentials, private network addresses and household names before upload."""
    return _redactor(extra_redactions)(text)


def _terms(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", text)) - _STOPWORDS


def _similarity(left: set[str], right: set[str]) -> float:
    shared = len(left & right)
    return shared / (len(left) + len(right) - shared) if shared else 0.0


def title_similarity(title_a: str, title_b: str) -> float:
    """Compute Jaccard similarity over significant keywords for issue deduplication."""
    return _similarity(_terms(str(title_a or "").lower()), _terms(str(title_b or "").lower()))


def _issue_match(title: str, titles: list[str], threshold: float) -> int | None:
    if not titles:
        return None
    # The installer also runs with just the standard library.
    try:
        import eva_text_rs
    except ModuleNotFoundError as exc:
        if exc.name != "eva_text_rs":
            raise
        eva_text_rs = None
    query = title.lower()
    candidates = [s.lower() for s in titles]
    match = getattr(eva_text_rs, "github_issue_match", None)
    if match is not None and getattr(eva_text_rs, 'INTERFACE_VERSION', None) == 1:
        return match(query, candidates, threshold, _STOPWORDS)
    tokens = _terms(query)
    best = None
    score = 0.0
    for index, candidate in enumerate(candidates):
        similarity = _similarity(tokens, _terms(candidate))
        if similarity >= threshold and similarity > score:
            best, score = index, similarity
            if score == 1.0:
                break
    return best


def _default_http_json(
    method: str,
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any] | None,
) -> tuple[int, dict[str, Any] | list[Any]]:
    req_headers = {"Accept": "application/json", "User-Agent": "Eva2-GitHub-Issues-Bridge/1.0"}
    req_headers.update({str(k): str(v) for k, v in headers.items()})
    data_bytes: bytes | None = None
    if payload is not None:
        if req_headers.get("Content-Type", "").startswith("application/x-www-form-urlencoded"):
            data_bytes = urlparse.urlencode({k: str(v) for k, v in payload.items()}).encode("utf-8")
        else:
            req_headers.setdefault("Content-Type", "application/json")
            data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urlrequest.Request(url, data=data_bytes, headers=req_headers, method=method.upper())
    try:
        with urlrequest.urlopen(req, timeout=15.0) as resp:  # noqa: S310
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return int(resp.status), parsed if isinstance(parsed, (dict, list)) else {}
    except urlerror.HTTPError as exc:
        raw_err = exc.read().decode("utf-8", errors="replace")
        try:
            parsed_err = json.loads(raw_err) if raw_err.strip() else {}
        except ValueError:
            parsed_err = {"message": raw_err[:240]}
        return int(exc.code), parsed_err if isinstance(parsed_err, (dict, list)) else {"message": str(exc)}
    except OSError as exc:
        return 0, {"message": str(exc)}


def _parse_github_owner_repo(remote_url: str) -> str | None:
    raw = str(remote_url or "").strip()
    m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", raw)
    return m.group(1) if m else None


class GitHubIssueBridge:
    """Handles official GitHub OAuth Device Login and privacy-safe issue creation/deduplication."""

    def __init__(
        self,
        *,
        runtime_root: Path,
        repo_root: Path | None = None,
        http_json: HttpJsonFn | None = None,
        vault_token_loader: Callable[[], str | None] | None = None,
        extra_redactions_loader: Callable[[], Iterable[str]] | None = None,
    ) -> None:
        self.runtime_root = Path(runtime_root)
        self.repo_root = Path(repo_root) if repo_root is not None else None
        self._http_json: HttpJsonFn = http_json or _default_http_json
        self._vault_token_loader = vault_token_loader
        self._extra_redactions_loader = extra_redactions_loader

    @property
    def token_file(self) -> Path:
        return self.runtime_root / "secrets" / "github-issues-token"

    @property
    def pending_login_file(self) -> Path:
        return self.runtime_root / "private" / "github-device-login.json"

    def _client_id(self) -> str:
        return (os.environ.get("EVA_GITHUB_OAUTH_CLIENT_ID") or DEFAULT_GITHUB_DEVICE_CLIENT_ID).strip()

    def _redaction_terms(self) -> tuple[str, ...]:
        terms: list[str] = []
        if self._extra_redactions_loader is not None:
            try:
                terms.extend(str(x).strip() for x in self._extra_redactions_loader() if str(x).strip())
            except Exception:
                pass
        hh_file = self.runtime_root / "work" / "model-providers" / "household-head-state.json"
        if hh_file.is_file():
            try:
                hh = json.loads(hh_file.read_text(encoding="utf-8"))
                for member in hh.get("members") or []:
                    if isinstance(member, Mapping):
                        nm = str(member.get("display_name") or "").strip()
                        if nm:
                            terms.append(nm)
            except (OSError, ValueError):
                pass
        return tuple(dict.fromkeys(terms))

    def resolve_repo(self, explicit_repo: str = "") -> str:
        cand = str(explicit_repo or os.environ.get("EVA_GITHUB_ISSUES_REPO") or "").strip()
        if cand and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", cand):
            return cand
        for probe_dir in dict.fromkeys((self.repo_root, Path("/opt/eva2"))):
            if probe_dir is None or not probe_dir.is_dir():
                continue
            try:
                out = subprocess.check_output(  # noqa: S603, S607
                    ["git", "-C", str(probe_dir), "remote", "get-url", "origin"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                )
                parsed = _parse_github_owner_repo(out)
                if parsed:
                    return parsed
            except (OSError, subprocess.SubprocessError):
                continue
        return ""

    def _load_token(self) -> str | None:
        if self.token_file.is_file():
            try:
                tok = self.token_file.read_text(encoding="utf-8").strip()
                if tok:
                    return tok
            except OSError:
                pass
        if self._vault_token_loader is not None:
            try:
                vt = self._vault_token_loader()
                if vt and vt.strip():
                    return vt.strip()
            except Exception:
                pass
        return None

    def _save_token(self, token: str) -> None:
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_private(self.token_file, (token.strip() + "\n").encode("utf-8"))

    def _read_pending_login(self) -> dict[str, Any]:
        if not self.pending_login_file.is_file():
            return {}
        try:
            raw = json.loads(self.pending_login_file.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_pending_login(self, data: Mapping[str, Any]) -> None:
        self.pending_login_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_private(
            self.pending_login_file,
            json.dumps(dict(data), ensure_ascii=False, sort_keys=True).encode("utf-8"),
        )

    def _clear_pending_login(self) -> None:
        try:
            if self.pending_login_file.is_file():
                self.pending_login_file.unlink()
        except OSError:
            pass

    def _api_headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def status(self, *, repo: str = "") -> dict[str, Any]:
        resolved_repo = self.resolve_repo(repo)
        token = self._load_token()
        if not token:
            pending = self._read_pending_login()
            return {
                "ok": True,
                "authenticated": False,
                "repo": resolved_repo,
                "pending_login": bool(pending.get("user_code")),
                "verification_uri": pending.get("verification_uri") or "",
                "user_code": pending.get("user_code") or "",
                "message_nl": (
                    f"Inlogcode wacht op bevestiging ({pending.get('user_code')} op {pending.get('verification_uri')})."
                    if pending.get("user_code")
                    else "GitHub is nog niet gekoppeld. Start 'start_inloglink' om een officiële GitHub-inloglink + code te genereren."
                ),
            }
        code, payload = self._http_json("GET", "https://api.github.com/user", self._api_headers(token), None)
        if code == 200 and isinstance(payload, dict):
            login = str(payload.get("login") or "")
            return {
                "ok": True,
                "authenticated": True,
                "viewer_login": login,
                "repo": resolved_repo,
                "message_nl": f"GitHub is gekoppeld als @{login} voor {resolved_repo or 'onbekende repo'}.",
            }
        return {
            "ok": False,
            "authenticated": False,
            "repo": resolved_repo,
            "http_status": code,
            "message_nl": "Opgeslagen GitHub-toegang is verlopen of ingetrokken. Start 'start_inloglink' om opnieuw in te loggen.",
        }

    def start_device_login(self, *, repo: str = "") -> dict[str, Any]:
        """Start GitHub's official OAuth Device Flow so the owner logs in via browser link + 8-char code."""
        resolved_repo = self.resolve_repo(repo)
        code, payload = self._http_json(
            "POST",
            "https://github.com/login/device/code",
            {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            {"client_id": self._client_id(), "scope": DEFAULT_GITHUB_DEVICE_SCOPE},
        )
        if code != 200 or not isinstance(payload, dict) or not payload.get("device_code") or not payload.get("user_code"):
            err_msg = str(payload.get("error_description") or payload.get("message") or f"HTTP {code}") if isinstance(payload, dict) else f"HTTP {code}"
            return {
                "ok": False,
                "message_nl": f"Kon geen officiële GitHub-inloglink starten: {err_msg}",
            }
        verification_uri = str(payload.get("verification_uri") or "https://github.com/login/device")
        user_code = str(payload["user_code"]).strip()
        expires_in = int(payload.get("expires_in") or 900)
        interval = int(payload.get("interval") or 5)
        self._save_pending_login(
            {
                "device_code": str(payload["device_code"]),
                "user_code": user_code,
                "verification_uri": verification_uri,
                "interval": interval,
                "expires_in": expires_in,
                "created_at": datetime.now(tz=UTC).isoformat(),
                "repo": resolved_repo,
            }
        )
        return {
            "ok": True,
            "pending_owner_login": True,
            "verification_uri": verification_uri,
            "user_code": user_code,
            "expires_in": expires_in,
            "repo": resolved_repo,
            "message_nl": (
                f"Open {verification_uri}, log zelf in op GitHub en vul code {user_code} in. "
                "Zeg daarna 'voltooi inlog' of laat mij de koppeling afronden — je hoeft geen token te kopiëren."
            ),
        }

    def complete_device_login(self, *, repo: str = "") -> dict[str, Any]:
        """Exchange the pending device_code for a GitHub token and store it privately without returning it."""
        pending = self._read_pending_login()
        device_code = str(pending.get("device_code") or "").strip()
        if not device_code:
            return {
                "ok": False,
                "message_nl": "Er staat geen openstaande GitHub-inlogcode klaar. Start eerst 'start_inloglink'.",
            }
        code, payload = self._http_json(
            "POST",
            "https://github.com/login/oauth/access_token",
            {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            {
                "client_id": self._client_id(),
                "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
        )
        if not isinstance(payload, dict):
            return {"ok": False, "message_nl": f"Onverwacht antwoord van GitHub (HTTP {code})."}
        token = str(payload.get("access_token") or "").strip()
        if token:
            self._save_token(token)
            self._clear_pending_login()
            st = self.status(repo=repo or str(pending.get("repo") or ""))
            return {
                "ok": True,
                "authenticated": True,
                "viewer_login": st.get("viewer_login") or "",
                "repo": st.get("repo") or self.resolve_repo(repo),
                "message_nl": (
                    f"GitHub-koppeling gelukt (ingelogd als @{st.get('viewer_login') or 'gebruiker'}) "
                    "en veilig in mijn kluis opgeslagen. Ik kan nu direct geschoonde issues aanmaken."
                ),
            }
        err = str(payload.get("error") or "")
        if err in {"authorization_pending", "slow_down"}:
            return {
                "ok": False,
                "pending_owner_login": True,
                "verification_uri": str(pending.get("verification_uri") or "https://github.com/login/device"),
                "user_code": str(pending.get("user_code") or ""),
                "message_nl": (
                    f"GitHub wacht nog op jouw goedkeuring voor code {pending.get('user_code')} "
                    f"op {pending.get('verification_uri')}."
                ),
            }
        if err in {"expired_token", "access_denied"}:
            self._clear_pending_login()
            return {
                "ok": False,
                "message_nl": "De GitHub-inlogcode is verlopen of geweigerd. Start 'start_inloglink' voor een nieuwe code.",
            }
        return {
            "ok": False,
            "message_nl": f"GitHub-koppeling nog niet afgerond: {payload.get('error_description') or err or f'HTTP {code}'}",
        }

    def _open_issues(self, resolved_repo: str, token: str, limit: int) -> tuple[int, list[Mapping] | None]:
        per_page = max(1, min(int(limit), 50))
        url = f"https://api.github.com/repos/{resolved_repo}/issues?state=open&per_page={per_page}"
        code, payload = self._http_json("GET", url, self._api_headers(token), None)
        if code != 200 or not isinstance(payload, list):
            return code, None
        return code, [
            item for item in payload
            if isinstance(item, Mapping) and "pull_request" not in item and "number" in item
        ]

    def list_open_issues(self, *, repo: str = "", limit: int = 30) -> dict[str, Any]:
        resolved_repo = self.resolve_repo(repo)
        if not resolved_repo:
            return {"ok": False, "message_nl": "Geen GitHub-repository geconfigureerd (owner/repo)."}
        token = self._load_token()
        if not token:
            return {
                "ok": False,
                "needs_login": True,
                "message_nl": "GitHub is nog niet gekoppeld. Gebruik eerst actie 'start_inloglink'.",
            }
        code, rows = self._open_issues(resolved_repo, token, limit)
        if rows is None:
            return {"ok": False, "http_status": code, "message_nl": f"Kon open issues niet ophalen (HTTP {code})."}
        issues = [
            {
                "number": int(item["number"]),
                "title": str(item.get("title") or ""),
                "url": str(item.get("html_url") or ""),
                "labels": [str(lb.get("name") or "") for lb in (item.get("labels") or []) if isinstance(lb, Mapping)],
            }
            for item in rows
        ]
        return {
            "ok": True,
            "repo": resolved_repo,
            "count": len(issues),
            "issues": issues,
            "message_nl": f"{len(issues)} open issues gevonden in {resolved_repo}.",
        }

    def report_or_update_issue(
        self,
        *,
        title: str,
        body: str,
        kind: str = "bug",
        priority: str = "P1-hoog",
        extra_labels: Iterable[str] = (),
        issue_number: int | None = None,
        repo: str = "",
        dedup_threshold: float = 0.50,
    ) -> dict[str, Any]:
        """Sanitize, deduplicate against open issues, and create a new GitHub issue or comment on a match."""
        resolved_repo = self.resolve_repo(repo)
        if not resolved_repo:
            return {"ok": False, "message_nl": "Geen GitHub-repository geconfigureerd (owner/repo)."}
        token = self._load_token()
        if not token:
            return {
                "ok": False,
                "needs_login": True,
                "message_nl": "GitHub is nog niet gekoppeld. Start eerst 'start_inloglink' om in te loggen.",
            }
        clean = _redactor(self._redaction_terms())
        clean_title = clean(title)[:180]
        clean_body = clean(body)[:6000]
        if not clean_title and issue_number is None:
            return {"ok": False, "message_nl": "Geef een duidelijke titel voor het GitHub-issue."}

        target_num = int(issue_number) if issue_number and int(issue_number) > 0 else None
        matched_title = ""
        if target_num is None:
            _, rows = self._open_issues(resolved_repo, token, 50)
            if rows:
                titles = [str(row.get("title") or "") for row in rows]
                index = _issue_match(clean_title, titles, dedup_threshold)
                if index is not None:
                    target_num = int(rows[index]["number"])
                    matched_title = titles[index]

        if target_num is not None:
            comment_text = (
                f"**Aanvulling gemeld door Eva:**\n\n{clean_body or clean_title}"
            )
            url = f"https://api.github.com/repos/{resolved_repo}/issues/{target_num}/comments"
            code, payload = self._http_json("POST", url, self._api_headers(token), {"body": comment_text})
            if code in {200, 201} and isinstance(payload, dict):
                issue_url = f"https://github.com/{resolved_repo}/issues/{target_num}"
                return {
                    "ok": True,
                    "action": "commented_existing",
                    "repo": resolved_repo,
                    "issue_number": target_num,
                    "title": matched_title or clean_title,
                    "url": str(payload.get("html_url") or issue_url),
                    "sanitized": True,
                    "message_nl": f"Bestaand open issue #{target_num} aangevuld (duplicaat voorkomen): {issue_url}",
                }
            return {
                "ok": False,
                "http_status": code,
                "message_nl": f"Kon reactie op issue #{target_num} niet plaatsen (HTTP {code}).",
            }

        eff_kind = kind if kind in VALID_KINDS else "bug"
        labels: list[str] = [eff_kind, EVA_REPORTED_LABEL]
        if priority in VALID_PRIORITIES:
            labels.append(priority)
        for lbl in extra_labels:
            clean_lbl = clean(lbl)
            if clean_lbl and clean_lbl not in labels and len(clean_lbl) <= 40:
                labels.append(clean_lbl)

        full_body = (
            f"{clean_body}\n\n---\n*Automatisch geschoond en aangemaakt door Eva via `beheer_github_issues`.*"
            if clean_body
            else "*Automatisch geschoond en aangemaakt door Eva via `beheer_github_issues`.*"
        )
        url = f"https://api.github.com/repos/{resolved_repo}/issues"
        code, payload = self._http_json(
            "POST",
            url,
            self._api_headers(token),
            {"title": clean_title, "body": full_body, "labels": labels},
        )
        if code in {200, 201} and isinstance(payload, dict) and payload.get("number"):
            num = int(payload["number"])
            issue_url = str(payload.get("html_url") or f"https://github.com/{resolved_repo}/issues/{num}")
            return {
                "ok": True,
                "action": "created",
                "repo": resolved_repo,
                "issue_number": num,
                "title": clean_title,
                "url": issue_url,
                "labels": labels,
                "sanitized": True,
                "message_nl": f"GitHub-issue #{num} aangemaakt: {issue_url}",
            }
        err_msg = str(payload.get("message") or f"HTTP {code}") if isinstance(payload, dict) else f"HTTP {code}"
        return {
            "ok": False,
            "http_status": code,
            "message_nl": f"GitHub-issue aanmaken mislukt ({err_msg}).",
        }
