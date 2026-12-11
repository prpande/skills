from __future__ import annotations

import argparse
import base64
import contextlib
import datetime
import http.client
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
from urllib.parse import quote, unquote, urlencode, urlsplit

REQUIRED_SECTIONS = ("Summary", "Steps to reproduce", "Actual", "Expected", "Impact")
OPTIONAL_SECTIONS = ("Related",)

DASH = re.compile("[–—]")
GITHUB_REF = re.compile(r"https://github\.com/[^/]+/[^/]+/(?:blob|tree)/([^/?#\"'\s]+)")
SHA40 = re.compile(r"^[0-9a-f]{40}$")
CREDENTIAL_NAME = re.compile(
    r"(?i)(token|secret|password|passwd|pwd|authorization|bearer|signature|^sig$|^code$|(^|[_-])(api|access|subscription)?[_-]?key$)")
CREDENTIAL_VALUE = re.compile(r"^[A-Za-z0-9+/_=-]{40,}$")
GUID = re.compile(r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b")
LONG_TOKEN = re.compile(r"\b(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{32,}\b")
SECRET_ASSIGNMENT = re.compile(r"(?i)\b(password|passwd|pwd|secret|authorization|bearer)\s*[:=]\s*\S+")
TEXT_URL = re.compile(r"(?i)https?://[^\s\"'<>]+")
URL_USERINFO = re.compile(r"(?i)^([a-z][a-z0-9+.-]*://)[^/?#@]*@")
URL_PARAM_VALUE = re.compile(r"([?#&;][^=&;#?]*=)[^&;#]*")
MASK = "***"
URL_TRAILING = ".,;)]!?\"'"
URL_ATTRIBUTES = ("href", "src", "srcset", "action", "data", "poster")
AZURE_REPOS_COMMIT = re.compile(r"^GC[0-9a-f]{40}$")
BARE_AMPERSAND = re.compile(r"&(?!(?:[A-Za-z][A-Za-z0-9]*|#[0-9]+|#[xX][0-9A-Fa-f]+);)")
BLOCK_TAGS = ("p", "li", "br", "div", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol",
              "table", "td", "th", "blockquote", "pre")


@dataclass
class Parsed:
    sections: list[tuple[str, str]] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    text: str = ""


@dataclass
class LintResult:
    errors: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)


class _Collector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parsed = Parsed()
        self._chunks: list[str] = []
        self._heading: list[str] | None = None
        self._section_body: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        for attribute, value in attrs:
            if attribute not in URL_ATTRIBUTES:
                continue
            value = (value or "").strip()
            if attribute == "srcset":
                candidates = [c.split()[0] for c in value.split(",") if c.strip()]
            else:
                candidates = [value] if value else []
            self.parsed.links.extend(candidates)
        if tag == "hr":
            self._close_section()
        if tag == "h3":
            self._close_section()
            self._heading = []
        elif tag in BLOCK_TAGS:
            self._emit(" ")

    def handle_endtag(self, tag):
        if tag == "h3" and self._heading is not None:
            name = " ".join("".join(self._heading).split())
            self.parsed.sections.append((name, ""))
            self._heading = None
            self._section_body = []
        elif tag in BLOCK_TAGS:
            self._emit(" ")

    def handle_data(self, data):
        if self._heading is not None:
            self._heading.append(data)
        self._emit(data)

    def _emit(self, data):
        self._chunks.append(data)
        if self._section_body is not None and self._heading is None:
            self._section_body.append(data)

    def _close_section(self):
        if self._section_body is not None and self.parsed.sections:
            name, _ = self.parsed.sections[-1]
            self.parsed.sections[-1] = (name, " ".join("".join(self._section_body).split()))
        self._section_body = None

    def close(self):
        super().close()
        self._close_section()
        self.parsed.text = " ".join("".join(self._chunks).split())


def parse_html(html: str) -> Parsed:
    collector = _Collector()
    try:
        collector.feed(BARE_AMPERSAND.sub("&amp;", html))
        collector.close()
    except (AssertionError, ValueError):
        return Parsed(text=" ".join(unescape(re.sub(r"<[^>]*>", " ", html)).split()))
    return collector.parsed


def _urls(parsed: Parsed) -> list[str]:
    seen: list[str] = []
    text_urls = [url.rstrip(URL_TRAILING) for url in TEXT_URL.findall(parsed.text)]
    for url in parsed.links + text_urls:
        if url not in seen:
            seen.append(url)
    return seen


def _credential_problem(url: str) -> str | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return "malformed URL"
    if "@" in parts.netloc:
        return "user info in URL"
    for pair in re.split(r"[&;]", f"{parts.query}&{parts.fragment}"):
        name, has_value, value = pair.partition("=")
        if not has_value:
            continue
        name, value = unquote(name), unquote(value)
        if name.lower() == "version" and AZURE_REPOS_COMMIT.match(value):
            continue
        if CREDENTIAL_NAME.search(name) or CREDENTIAL_VALUE.match(value):
            return f"credential-shaped query parameter '{name}'"
    return None


def _section_errors(sections: list[tuple[str, str]]) -> list[str]:
    errors = []
    known = {name.lower(): name for name in REQUIRED_SECTIONS + OPTIONAL_SECTIONS}
    present = [(known[name.lower()], text) for name, text in sections if name.lower() in known]
    names = [name for name, _ in present]
    for required in REQUIRED_SECTIONS:
        if required not in names:
            errors.append(f"missing section: {required}")
    for name, text in present:
        if name in REQUIRED_SECTIONS and not text:
            errors.append(f"empty section: {name}")
    expected_order = [n for n in REQUIRED_SECTIONS + OPTIONAL_SECTIONS if n in names]
    if names != expected_order:
        errors.append("sections out of order: expected " + ", ".join(REQUIRED_SECTIONS + OPTIONAL_SECTIONS))
    return errors


def _snippet(text: str, start: int, end: int) -> str:
    return text[max(0, start - 20):end + 20]


def _masked_url(url: str) -> str:
    return URL_PARAM_VALUE.sub(rf"\g<1>{MASK}", URL_USERINFO.sub(rf"\g<1>{MASK}@", url))


def _masked_token(value: str) -> str:
    return value if SHA40.match(value) else f"{value[:4]}{MASK}"


def _masked_text(text: str) -> str:
    text = TEXT_URL.sub(lambda m: _masked_url(m.group(0)), text)
    text = SECRET_ASSIGNMENT.sub(lambda m: f"{m.group(1)}={MASK}", text)
    return LONG_TOKEN.sub(lambda m: _masked_token(m.group(0)), text)


def lint(html: str, *, sections: bool = True) -> LintResult:
    parsed = parse_html(html)
    result = LintResult()

    source = _masked_text(parsed.text if DASH.search(parsed.text) else html)
    dash = DASH.search(source)
    if dash:
        result.errors.append(f'em or en dash: "{_snippet(source, dash.start(), dash.end())}"')
    elif DASH.search(parsed.text) or DASH.search(html):
        result.errors.append("em or en dash inside a masked value")

    for url in _urls(parsed):
        ref = GITHUB_REF.match(url)
        permalink = bool(ref and SHA40.match(ref.group(1)))
        if ref and not permalink:
            result.errors.append(f"github link not at a 40-character SHA: {_masked_url(url)}")
        problem = _credential_problem(url)
        if problem:
            result.errors.append(f"{problem}: {_masked_url(url)}")

    if sections:
        result.errors.extend(_section_errors(parsed.sections))

    for match in GUID.finditer(parsed.text):
        result.flags.append(f"GUID-shaped string: {match.group(0)[:8]}{MASK}")
    for match in LONG_TOKEN.finditer(parsed.text):
        value = match.group(0)
        if SHA40.match(value) or GUID.fullmatch(value):
            continue
        result.flags.append(f"token-shaped string: {_masked_token(value)} ({len(value)} characters)")
    for match in SECRET_ASSIGNMENT.finditer(parsed.text):
        result.flags.append(f"secret-shaped assignment: {match.group(1)}={MASK}")
    return result


def cmd_lint(args) -> int:
    result = lint(pathlib.Path(args.file).read_text(encoding="utf-8"), sections=not args.comment)
    for error in result.errors:
        print(f"ERROR: {error}")
    for flag in result.flags:
        print(f"FLAG: {flag}")
    if not result.errors and not result.flags:
        print("OK")
    return 1 if result.errors else 0


API_VERSIONS = {"workitems": "7.1", "wiql": "7.1", "states": "7.1", "iterations": "7.1",
                "comments": "7.1-preview.4"}
ADO_HOST = "https://dev.azure.com"
BATCH_LIMIT = 200
COMMENT_PAGE_SIZE = 200
EXCERPT_CHARS = 300
LIST_LIMIT = 25
STATUS_LINE_CHARS = 120
CLOSED_WINDOW_DAYS = 180
REQUEST_TIMEOUT_SECONDS = 60
CLOSED_CATEGORIES = ("Completed", "Removed")
AUTH_FAILED = "ADO auth failed (HTTP {status}); check AZURE_DEVOPS_EXT_PAT"
_OPENER = None


class CliExit(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class AdoError(Exception):
    def __init__(self, status: int, message: str, *, unopened: bool = False):
        super().__init__(message)
        self.status = status
        self.unopened = unopened

    @property
    def definitely_rejected(self) -> bool:
        """True when the request provably changed nothing on the server."""
        if self.status == 0:
            return self.unopened
        return self.status == 203 or 300 <= self.status < 400 or (
            400 <= self.status < 500 and self.status not in (408, 429))


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _default_open():
    return urllib.request.build_opener(_RefuseRedirects()).open


class AdoClient:
    def __init__(self, org: str, project: str, pat: str, opener=None):
        self.org = org
        self.project = project
        self.base_host = ADO_HOST
        self._auth = "Basic " + base64.b64encode(f":{pat}".encode()).decode()
        self._open = opener or _default_open()

    def url(self, path: str, *, api_version: str, project_scoped: bool = True,
            team: str | None = None, params: dict | None = None) -> str:
        segments = [self.org] + ([self.project] if project_scoped else []) + ([team] if team else [])
        base = "/".join([self.base_host] + [quote(s, safe="") for s in segments])
        query = urlencode({**(params or {}), "api-version": api_version}, safe="$,", quote_via=quote)
        return f"{base}/_apis/{quote(path, safe='/$')}?{query}"

    def request(self, method: str, path: str, *, api_version: str, body=None,
                content_type: str = "application/json", project_scoped: bool = True,
                team: str | None = None, params: dict | None = None) -> dict:
        url = self.url(path, api_version=api_version, project_scoped=project_scoped, team=team, params=params)
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": self._auth, "Accept": "application/json", "X-TFS-FedAuthRedirect": "Suppress"}
        if data is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            response = self._open(req, timeout=REQUEST_TIMEOUT_SECONDS)
            raw = response.read()
        except urllib.error.HTTPError as e:
            raise AdoError(e.code, _http_error_message(e, method, path)) from None
        except urllib.error.URLError as e:
            raise AdoError(0, f"ADO unreachable on {method} {path}: {e.reason}", unopened=True) from None
        except (OSError, http.client.HTTPException) as e:
            raise AdoError(0, f"ADO connection lost on {method} {path}: {type(e).__name__}") from None
        if "json" not in (response.headers.get("Content-Type") or ""):
            raise AdoError(response.status, AUTH_FAILED.format(status=response.status))
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            raise AdoError(response.status or 0, f"ADO returned an unreadable body on {method} {path}") from None


def _is_signin(location: str | None) -> bool:
    parsed = urlsplit(location or "")
    return "login." in (parsed.hostname or "") or "/_signin" in parsed.path


def _http_error_message(e: urllib.error.HTTPError, method: str, path: str) -> str:
    if 300 <= e.code < 400:
        if _is_signin((e.headers or {}).get("Location")):
            return AUTH_FAILED.format(status=e.code)
        return f"unexpected redirect from ADO (HTTP {e.code}) on {method} {path}"
    if e.code in (401, 203):
        return AUTH_FAILED.format(status=e.code)
    try:
        detail = json.loads(e.read()).get("message", "")
    except (ValueError, AttributeError, OSError, http.client.HTTPException):
        detail = ""
    return f"ADO HTTP {e.code} on {method} {path}: {detail}".rstrip(": ")


def pat_from_env() -> str:
    pat = os.environ.get("AZURE_DEVOPS_EXT_PAT", "").strip()
    if not pat:
        raise CliExit(2, "AZURE_DEVOPS_EXT_PAT is not set")
    return pat


def make_client(org: str, project: str, pat: str | None = None) -> AdoClient:
    return AdoClient(org, project, pat or pat_from_env(), opener=_OPENER)


def bug_filer_home() -> pathlib.Path:
    home = pathlib.Path(os.environ.get("BUG_FILER_HOME") or pathlib.Path.home() / ".claude" / "bug-filer")
    home.mkdir(parents=True, exist_ok=True)
    return home


LEDGER_COLUMNS = ("org", "project", "id", "kind", "area", "pbi", "filed", "state", "comments", "assigned",
                  "checked", "note")
LEDGER_FILE = "filed.md"
CELL_SPLIT = re.compile(r"(?<!\\)\|")


LOCK_WAIT_MARGIN = 5
REPLACE_ATTEMPTS = 5


def _break_stale_lock(lock: pathlib.Path, stale_after: float) -> bool:
    """True when the lock is gone or was removed, so the caller should retry at once."""
    try:
        if time.time() - os.stat(lock).st_mtime <= stale_after:
            return False
    except FileNotFoundError:
        return True
    except OSError:
        return False
    aside = lock.with_name(f"{lock.name}.{os.getpid()}.{time.monotonic_ns()}.stale")
    try:
        os.replace(lock, aside)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        caught_fresh = time.time() - os.stat(aside).st_mtime <= stale_after
    except OSError:
        caught_fresh = False
    if caught_fresh:
        with contextlib.suppress(OSError):
            os.link(aside, lock)
    with contextlib.suppress(OSError):
        os.remove(aside)
    return not caught_fresh


def _release_lock(lock: pathlib.Path, token: str) -> None:
    try:
        if lock.read_text(encoding="utf-8") == token:
            os.remove(lock)
    except OSError:
        pass


@contextlib.contextmanager
def ledger_lock(home: pathlib.Path, timeout: float | None = None, stale_after: float = 120):
    lock = home / (LEDGER_FILE + ".lock")
    token = f"{os.getpid()}.{time.monotonic_ns()}"
    deadline = time.monotonic() + (stale_after + LOCK_WAIT_MARGIN if timeout is None else timeout)
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except (FileExistsError, PermissionError) as e:
            if time.monotonic() > deadline:
                raise TimeoutError(f"ledger lock held: {lock}") from None
            if _break_stale_lock(lock, stale_after) and isinstance(e, FileExistsError):
                continue
            time.sleep(0.05)
    try:
        os.write(fd, token.encode())
    finally:
        os.close(fd)
    try:
        yield
    finally:
        _release_lock(lock, token)


def _cell(value) -> str:
    return " ".join(str(value if value is not None else "").split()).replace("|", "\\|")


def _is_header_row(cells: list[str]) -> bool:
    if all(re.fullmatch(r":?-+:?", c) for c in cells):
        return True
    return bool(cells) and cells[0].lower() == "org"


def read_ledger(home: pathlib.Path) -> list[dict]:
    path = home / LEDGER_FILE
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip().replace("\\|", "|") for c in CELL_SPLIT.split(line.strip())[1:-1]]
        if _is_header_row(cells):
            continue
        entries.append(dict(zip(LEDGER_COLUMNS, cells + [""] * (len(LEDGER_COLUMNS) - len(cells)))))
    return entries


def write_ledger(home: pathlib.Path, entries: list[dict]) -> None:
    lines = ["# bug-filer ledger", "", "| " + " | ".join(LEDGER_COLUMNS) + " |",
             "|" + "---|" * len(LEDGER_COLUMNS)]
    lines += ["| " + " | ".join(_cell(e.get(c)) for c in LEDGER_COLUMNS) + " |" for e in entries]
    _atomic_write(home / LEDGER_FILE, "\n".join(lines) + "\n")


def _atomic_write(path: pathlib.Path, text: str) -> None:
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    for attempt in range(REPLACE_ATTEMPTS):
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            if attempt == REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(0.1)


def _ledger_key(entry: dict) -> tuple[str, str, str]:
    return (str(entry["org"]).lower(), str(entry["project"]).lower(), str(entry["id"]))


def upsert_entry(home: pathlib.Path, entry: dict, *, only_if_absent: bool = False,
                 timeout: float | None = None, stale_after: float = 120) -> None:
    with ledger_lock(home, timeout=timeout, stale_after=stale_after):
        entries = read_ledger(home)
        key = _ledger_key(entry)
        for index, existing in enumerate(entries):
            if _ledger_key(existing) == key:
                if not only_if_absent:
                    entries[index] = {**existing, **entry}
                    write_ledger(home, entries)
                return
        entries.append(entry)
        write_ledger(home, entries)


def load_config(home: pathlib.Path) -> dict:
    path = home / "config.json"
    if not path.exists():
        raise CliExit(3, f"config.json missing at {path}; ask the user for integration accounts "
                         "and customer-case tags and write it")
    config = json.loads(path.read_text(encoding="utf-8"))
    return {"exclude_creators": config.get("exclude_creators", []),
            "exclude_tags": config.get("exclude_tags", [])}


def wiql_literal(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def run_wiql(client: AdoClient, query: str) -> list[int]:
    result = client.request("POST", "wit/wiql", api_version=API_VERSIONS["wiql"], body={"query": query})
    return [w["id"] for w in result.get("workItems", [])]


def get_items(client: AdoClient, ids: list[int]) -> list[dict]:
    items = []
    omitted = 0
    for start in range(0, len(ids), BATCH_LIMIT):
        chunk = ids[start:start + BATCH_LIMIT]
        result = client.request("GET", "wit/workitems", api_version=API_VERSIONS["workitems"],
                                params={"ids": ",".join(map(str, chunk)), "$expand": "relations",
                                        "errorPolicy": "omit"})
        found = [i for i in result.get("value", []) if i]
        omitted += len(chunk) - len(found)
        items.extend(found)
    if omitted:
        print(f"{omitted} work items could not be read and were left out", file=sys.stderr)
    return items


def _tags(fields: dict) -> list[str]:
    return [t.strip() for t in (fields.get("System.Tags") or "").split(";") if t.strip()]


def _relation_id(relation: dict) -> int | None:
    tail = relation.get("url", "").rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else None


def is_excluded(item: dict, config: dict) -> bool:
    fields = item.get("fields", {})
    creator = fields.get("System.CreatedBy") or {}
    names = {str(creator.get(k, "")).lower() for k in ("displayName", "uniqueName")} - {""}
    if names & {c.lower() for c in config["exclude_creators"]}:
        return True
    return bool({t.lower() for t in _tags(fields)} & {t.lower() for t in config["exclude_tags"]})


def summarize(item: dict) -> dict:
    fields = item.get("fields", {})
    relations = item.get("relations") or []
    parent = next((_relation_id(r) for r in relations if r.get("rel") == PARENT), None)
    return {
        "id": item["id"],
        "title": fields.get("System.Title"),
        "state": fields.get("System.State"),
        "created": fields.get("System.CreatedDate"),
        "created_by": (fields.get("System.CreatedBy") or {}).get("displayName"),
        "area": fields.get("System.AreaPath"),
        "iteration": fields.get("System.IterationPath"),
        "severity": fields.get("Microsoft.VSTS.Common.Severity"),
        "priority": fields.get("Microsoft.VSTS.Common.Priority"),
        "tags": _tags(fields),
        "parent": parent,
        "related": [_relation_id(r) for r in relations if r.get("rel") == RELATED],
        "repro_excerpt": parse_html(fields.get("Microsoft.VSTS.TCM.ReproSteps") or "").text[:EXCERPT_CHARS],
    }


def state_categories(client: AdoClient) -> dict[str, str]:
    result = client.request("GET", "wit/workitemtypes/Bug/states", api_version=API_VERSIONS["states"])
    states = {s["name"]: s["category"] for s in result.get("value", [])}
    if not states:
        raise AdoError(0, "ADO returned no Bug states; cannot tell open bugs from closed ones")
    return states


def _date(value: str | None) -> datetime.date | None:
    return datetime.date.fromisoformat(value[:10]) if value else None


def state_category(state: str | None, categories: dict[str, str]) -> str:
    # State names the Bug type no longer lists count as Removed; casing is ignored.
    lowered = {name.lower(): category for name, category in categories.items()}
    return lowered.get((state or "").lower(), "Removed")


def split_dupes(items: list[dict], categories: dict, today: datetime.date,
                closed_window_days: int = CLOSED_WINDOW_DAYS) -> dict:
    result = {"open": [], "closed": []}
    for item in items:
        fields = item.get("fields", {})
        if state_category(fields.get("System.State"), categories) not in CLOSED_CATEGORIES:
            result["open"].append(item)
            continue
        closed = _date(fields.get("Microsoft.VSTS.Common.ClosedDate") or fields.get("System.ChangedDate"))
        if closed and (today - closed).days <= closed_window_days:
            result["closed"].append(item)
    return result


def _under(area: str | None, candidate: str | None) -> bool:
    if not area or not candidate:
        return False
    a, c = area.lower().rstrip("\\"), candidate.lower()
    return c == a or c.startswith(a + "\\")


FIELDS = {"title": "System.Title", "area": "System.AreaPath", "iteration": "System.IterationPath",
          "severity": "Microsoft.VSTS.Common.Severity", "priority": "Microsoft.VSTS.Common.Priority",
          "tags": "System.Tags", "repro_steps_html": "Microsoft.VSTS.TCM.ReproSteps"}
REQUIRED_DRAFT_KEYS = ("org", "project", "title", "area", "iteration", "severity", "tags", "repro_steps_html")
TEXT_DRAFT_KEYS = ("org", "project", "title", "area", "iteration", "repro_steps_html")
SEVERITIES = ("2 - High", "3 - Medium", "4 - Low")
RELATED = "System.LinkTypes.Related"
PARENT = "System.LinkTypes.Hierarchy-Reverse"


def _is_id(value) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)) or (
        isinstance(value, str) and value.isascii() and value.isdigit())


def _draft_type_errors(draft: dict) -> list[str]:
    errors = [f"{key} must be text" for key in TEXT_DRAFT_KEYS
              if draft.get(key) is not None and not isinstance(draft[key], str)]
    tags = draft.get("tags")
    if tags and not (isinstance(tags, list) and all(isinstance(t, str) and t.strip() for t in tags)):
        errors.append("tags must be a list of non-empty strings")
    related = draft.get("related")
    if related is not None and not (isinstance(related, list) and all(_is_id(i) for i in related)):
        errors.append("related must be a list of work item ids")
    for key in ("parent", "pbi"):
        if draft.get(key) is not None and not _is_id(draft[key]):
            errors.append(f"{key} must be a work item id or null")
    return errors


def validate_draft(draft: dict) -> list[str]:
    errors = [f"draft is missing {key}" for key in REQUIRED_DRAFT_KEYS if not draft.get(key)]
    if draft.get("severity") and draft["severity"] not in SEVERITIES:
        errors.append(f"severity must be one of {', '.join(SEVERITIES)}, not {draft['severity']}")
    errors.extend(_draft_type_errors(draft))
    if isinstance(draft.get("title"), str) and DASH.search(draft["title"]):
        errors.append("title has an em or en dash")
    if draft.get("repro_steps_html") and isinstance(draft["repro_steps_html"], str):
        errors.extend(lint(draft["repro_steps_html"]).errors)
    return errors


def _field_value(draft: dict, key: str):
    return "; ".join(draft[key]) if key == "tags" else draft[key]


def _relation_op(org: str, rel: str, target: int) -> dict:
    return {"op": "add", "path": "/relations/-",
            "value": {"rel": rel, "url": f"{ADO_HOST}/{org}/_apis/wit/workItems/{target}"}}


def _wanted_relations(draft: dict) -> list[tuple[str, int]]:
    wanted = [(RELATED, int(i)) for i in draft.get("related") or []]
    if draft.get("parent"):
        wanted.append((PARENT, int(draft["parent"])))
    return wanted


def _field_ops(draft: dict, op: str) -> list[dict]:
    return [{"op": op, "path": f"/fields/{ref}", "value": _field_value(draft, key)}
            for key, ref in FIELDS.items() if draft.get(key) is not None]


def build_create_patch(draft: dict) -> list[dict]:
    return _field_ops(draft, "add") + [_relation_op(draft["org"], rel, i) for rel, i in _wanted_relations(draft)]


def _current_relations(item: dict) -> set[tuple[str, int | None]]:
    return {(r.get("rel"), _relation_id(r)) for r in item.get("relations") or []}


def _stale_parent_removals(draft: dict, item: dict) -> list[dict]:
    if "parent" not in draft:
        return []
    wanted = int(draft["parent"]) if draft["parent"] else None
    stale = [index for index, r in enumerate(item.get("relations") or [])
             if r.get("rel") == PARENT and _relation_id(r) != wanted]
    return [{"op": "remove", "path": f"/relations/{index}"} for index in sorted(stale, reverse=True)]


def build_update_patch(draft: dict, item: dict) -> list[dict]:
    have = _current_relations(item)
    removals = _stale_parent_removals(draft, item)
    guard = [{"op": "test", "path": "/rev", "value": item["rev"]}] if removals and "rev" in item else []
    return (guard + _field_ops(draft, "replace") + removals
            + [_relation_op(draft["org"], rel, i) for rel, i in _wanted_relations(draft) if (rel, i) not in have])


def _missing_in_order(wanted: list[str], have: list[str]) -> list[str]:
    missing, position = [], 0
    for value in wanted:
        try:
            position = have.index(value, position) + 1
        except ValueError:
            missing.append(value)
    return missing


def _missing_markup(wanted_html: str, stored_html: str) -> list[str]:
    wanted, stored = parse_html(wanted_html), parse_html(stored_html)
    headings = _missing_in_order([h for h, _ in wanted.sections], [h for h, _ in stored.sections])
    return [f"heading {h}" for h in headings] + [f"link {u}" for u in _missing_in_order(wanted.links, stored.links)]


def diff_readback(draft: dict, item: dict) -> list[str]:
    fields = item.get("fields", {})
    diffs = []
    for key in ("title", "severity"):
        if fields.get(FIELDS[key]) != draft.get(key):
            diffs.append(f"{key}: expected {draft.get(key)!r}, got {fields.get(FIELDS[key])!r}")
    for key in ("area", "iteration"):
        if str(fields.get(FIELDS[key]) or "").lower() != str(draft.get(key) or "").lower():
            diffs.append(f"{key}: expected {draft.get(key)!r}, got {fields.get(FIELDS[key])!r}")
    if {t.lower() for t in _tags(fields)} != {t.lower() for t in draft.get("tags") or []}:
        diffs.append(f"tags: expected {sorted(draft.get('tags') or [])}, got {sorted(_tags(fields))}")
    missing_relations = set(_wanted_relations(draft)) - _current_relations(item)
    if missing_relations:
        diffs.append(f"relations missing: {sorted(missing_relations)}")
    if "parent" in draft:
        wanted_parent = int(draft["parent"]) if draft["parent"] else None
        stray = sorted(i for rel, i in _current_relations(item) if rel == PARENT and i != wanted_parent)
        if stray:
            diffs.append(f"unexpected parent: {stray}")
    missing = _missing_markup(draft["repro_steps_html"], fields.get(FIELDS["repro_steps_html"]) or "")
    if missing:
        diffs.append("ReproSteps missing " + ", ".join(missing))
    return diffs


def _print_json(value) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False))


def _print_compact(value) -> None:
    print(json.dumps(value, separators=(",", ":"), ensure_ascii=False))


def _newest_first(summaries: list[dict]) -> list[dict]:
    return sorted(summaries, key=lambda s: s["created"] or "", reverse=True)


def _in_area_first(summaries: list[dict]) -> list[dict]:
    return sorted(_newest_first(summaries), key=lambda s: not s["in_area"])


def cmd_get(args) -> int:
    client = make_client(args.org, args.project)
    items = get_items(client, [args.id])
    if not items:
        raise CliExit(1, f"work item {args.id} not found")
    _print_json(summarize(items[0]) | {"fields": items[0].get("fields", {})})
    return 0


def cmd_recent(args) -> int:
    config = load_config(bug_filer_home())
    client = make_client(args.org, args.project)
    query = ("SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
             "AND [System.WorkItemType] = 'Bug' "
             f"AND [System.AreaPath] UNDER {wiql_literal(args.area)} "
             f"AND [System.CreatedDate] >= @today-{int(args.days)} "
             "ORDER BY [System.CreatedDate] DESC")
    items = get_items(client, run_wiql(client, query))
    bugs = _newest_first([summarize(i) for i in items if not is_excluded(i, config)])
    _print_compact({"bugs": bugs[:args.limit], "left_out": max(len(bugs) - args.limit, 0)})
    return 0


def cmd_dupes(args) -> int:
    if not args.term and not args.tag:
        raise CliExit(2, "dupes needs at least one --term or --tag")
    config = load_config(bug_filer_home())
    client = make_client(args.org, args.project)
    clauses = []
    for term in args.term:
        clauses.append(f"[System.Title] CONTAINS {wiql_literal(term)}")
        clauses.append(f"[Microsoft.VSTS.TCM.ReproSteps] CONTAINS WORDS {wiql_literal(term)}")
    for tag in args.tag:
        clauses.append(f"[System.Tags] CONTAINS {wiql_literal(tag)}")
    query = ("SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
             "AND [System.WorkItemType] = 'Bug' AND (" + " OR ".join(clauses) + ")")
    items = get_items(client, run_wiql(client, query))
    split = split_dupes(items, state_categories(client), datetime.date.today())
    ordered = {kind: _in_area_first([summarize(i) | {"in_area": _under(args.area, i["fields"].get("System.AreaPath")),
                                                     "customer_reported": is_excluded(i, config)}
                                     for i in found]) for kind, found in split.items()}
    _print_compact({kind: ordered[kind][:args.limit] for kind in ordered}
                   | {"left_out": {kind: max(len(ordered[kind]) - args.limit, 0) for kind in ordered}})
    return 0


def cmd_iteration(args) -> int:
    client = make_client(args.org, args.project)
    missing = CliExit(1, f"no current iteration for team {args.team}; ask the user for the iteration")
    try:
        result = client.request("GET", "work/teamsettings/iterations", api_version=API_VERSIONS["iterations"],
                                team=args.team, params={"$timeframe": "current"})
    except AdoError as e:
        if e.status == 404:
            raise missing from None
        raise
    if not result.get("value"):
        raise missing
    current = result["value"][0]
    attributes = current.get("attributes") or {}
    _print_json({"path": current.get("path"), "start": attributes.get("startDate"),
                 "finish": attributes.get("finishDate")})
    return 0


def _today() -> str:
    return datetime.date.today().isoformat()


def _edit_url(org: str, project: str, id: int) -> str:
    return f"{ADO_HOST}/{quote(org, safe='')}/{quote(project, safe='')}/_workitems/edit/{id}"


def _read_draft(path: pathlib.Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_draft(path: pathlib.Path, draft: dict) -> None:
    _atomic_write(path, json.dumps(draft, indent=2, ensure_ascii=False))


def _readback(client: AdoClient, id: int) -> dict:
    items = get_items(client, [id])
    if not items:
        raise AdoError(404, f"work item {id} not found on read-back")
    return items[0]


def _patch(client: AdoClient, id: int, ops: list[dict]) -> None:
    client.request("PATCH", f"wit/workitems/{id}", api_version=API_VERSIONS["workitems"], body=ops,
                   content_type="application/json-patch+json")


def _entry(args, id: int, **values) -> dict:
    return {"org": args.org, "project": args.project, "id": id, "checked": _today(), **values}


def _new_entry(args, id: int, **values) -> dict:
    return _entry(args, id, **{"filed": _today(), "comments": 0, "assigned": "no", "note": "", **values})


def _has_entry(args, id: int) -> bool:
    key = (args.org.lower(), args.project.lower(), str(id))
    return any(_ledger_key(e) == key for e in read_ledger(bug_filer_home()))


def _verified(diffs: list[str]) -> dict:
    return {"kind": "verify-mismatch" if diffs else "filed", "note": "; ".join(diffs)}


def _announce(args, id: int) -> None:
    print(f"{id} {_edit_url(args.org, args.project, id)}", flush=True)


def _reason(e: Exception) -> str:
    return str(e) if isinstance(e, AdoError) else type(e).__name__


def _later(failures: list[str], what: str, step):
    try:
        return step()
    except Exception as e:  # noqa: BLE001
        failures.append(f"{what} failed: {_reason(e)}")
        return None


def _conclude(done: str, diffs: list[str], failures: list[str]) -> int:
    for diff in diffs:
        print(f"MISMATCH: {diff}", file=sys.stderr)
    for failure in failures:
        print(f"{done}; {failure}", file=sys.stderr)
    return 4 if diffs or failures else 0


def _comment_total(client: AdoClient, id: int) -> int:
    found = client.request("GET", f"wit/workItems/{id}/comments", api_version=API_VERSIONS["comments"],
                           params={"$top": 1})
    return found.get("totalCount", len(found.get("comments", [])))


def _seen_columns(client: AdoClient, item: dict) -> dict:
    fields = item.get("fields", {})
    count = fields.get("System.CommentCount")
    return {"state": fields.get("System.State", ""),
            "comments": count if count is not None else _comment_total(client, item["id"]),
            "assigned": "yes" if fields.get("System.AssignedTo") else "no"}


def _record(args, id: int, draft: dict, diffs: list[str], state: str = "") -> None:
    upsert_entry(bug_filer_home(), _new_entry(args, id, area=draft["area"], pbi=draft.get("pbi"), state=state,
                                              **_verified(diffs)))


def _refuse_on_errors(refused: str, errors: list[str]) -> None:
    if errors:
        raise CliExit(1, f"{refused}:\n" + "\n".join(f"ERROR: {e}" for e in errors))


def _check_draft(args, draft: dict, refused: str) -> None:
    if not all(isinstance(draft.get(key), str) for key in ("org", "project")):
        _refuse_on_errors(refused, validate_draft(draft))
    if (draft.get("org", "").lower(), draft.get("project", "").lower()) != (args.org.lower(), args.project.lower()):
        raise CliExit(1, f"draft targets {draft.get('org')}/{draft.get('project')}, "
                         f"not {args.org}/{args.project}")
    _refuse_on_errors(refused, validate_draft(draft))


def _created_id(draft: dict) -> int | None:
    value = draft.get("created_id")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return int(value) if isinstance(value, str) and value.isdigit() else None


CREATE_CLOCK_SKEW = datetime.timedelta(minutes=5)


def _searched_id_problem(draft: dict, item: dict) -> str | None:
    # A draft with both markers got its created_id by hand after an exit-6 search.
    fields = item.get("fields", {})
    id = item.get("id")
    if (fields.get("System.Title") or "").strip() != draft["title"].strip():
        return f"bug {id} is titled {fields.get('System.Title')!r}, not the draft's title"
    try:
        attempted = datetime.datetime.fromisoformat(str(draft["create_attempted"])).astimezone(datetime.timezone.utc)
        created = datetime.datetime.fromisoformat(fields["System.CreatedDate"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, ValueError):
        return f"cannot compare bug {id}'s creation time with create_attempted {draft['create_attempted']!r}"
    if created < attempted - CREATE_CLOCK_SKEW:
        return f"bug {id} was created at {created:%Y-%m-%d %H:%M} UTC, before this draft's create ran"
    return None


def cmd_create(args) -> int:
    path = pathlib.Path(args.draft)
    draft = _read_draft(path)
    _check_draft(args, draft, "draft not filed")
    if draft.get("created_id"):
        raise CliExit(1, f"draft was already filed as {draft['created_id']}; fix it with update, never create again")
    if draft.get("create_attempted"):
        raise CliExit(1, f"an earlier create of this draft ({draft['create_attempted']}) may have filed it; "
                         "search for the title, then remove create_attempted from the draft to retry")
    client = make_client(args.org, args.project)
    try:
        patch = build_create_patch(draft)
    except ValueError:
        raise CliExit(1, "draft not filed: related and parent must be work item ids") from None
    _write_draft(path, {**draft, "create_attempted": datetime.datetime.now().isoformat(timespec="seconds")})
    try:
        created = client.request("POST", "wit/workitems/$Bug", api_version=API_VERSIONS["workitems"],
                                 body=patch, content_type="application/json-patch+json")
    except AdoError as e:
        if e.definitely_rejected:
            _write_draft(path, draft)
            raise
        raise CliExit(6, f"create outcome unknown: {e}; search for the title before any retry") from None
    id = created["id"]
    _announce(args, id)
    failures: list[str] = []
    _later(failures, "draft update with created_id", lambda: _write_draft(path, {**draft, "created_id": id}))
    state = ""
    try:
        item = _readback(client, id)
        diffs = diff_readback(draft, item)
        state = item["fields"].get("System.State", "")
    except Exception as e:  # noqa: BLE001
        diffs = [f"read-back did not complete: {_reason(e)}"]
    _later(failures, "ledger write", lambda: _record(args, id, draft, diffs, state))
    return _conclude(f"bug {id} IS filed", diffs, failures)


def cmd_update(args) -> int:
    draft = _read_draft(pathlib.Path(args.draft))
    _check_draft(args, draft, "bug not updated")
    created_id = _created_id(draft)
    if created_id is None:
        raise CliExit(1, f"draft has no usable created_id ({draft.get('created_id')!r}); update only the bug "
                         "this draft created")
    if created_id != args.id:
        raise CliExit(1, f"draft was filed as {created_id}, not {args.id}; update only the bug this draft created")
    client = make_client(args.org, args.project)
    current = _readback(client, args.id)
    if draft.get("create_attempted"):
        problem = _searched_id_problem(draft, current)
        if problem:
            raise CliExit(1, f"bug not updated: {problem}; check the id dupes found before writing it as created_id")
        draft = {key: value for key, value in draft.items() if key != "create_attempted"}
        _write_draft(pathlib.Path(args.draft), draft)
    _patch(client, args.id, build_update_patch(draft, current))
    _announce(args, args.id)
    failures: list[str] = []
    item = None
    try:
        item = _readback(client, args.id)
        diffs = diff_readback(draft, item)
    except Exception as e:  # noqa: BLE001
        diffs = [f"read-back did not complete: {_reason(e)}"]

    def write_row() -> None:
        if _has_entry(args, args.id):
            state = {"state": item["fields"].get("System.State", "")} if item else {}
            entry = _entry(args, args.id, **state, **_verified(diffs))
        else:
            columns = _seen_columns(client, item) if item else {}
            entry = _new_entry(args, args.id, area=draft["area"], pbi=draft.get("pbi"), **columns,
                               **_verified(diffs))
        upsert_entry(bug_filer_home(), entry)

    _later(failures, "ledger write", write_row)
    return _conclude(f"bug {args.id} IS updated", diffs, failures)


def cmd_comment(args) -> int:
    text = pathlib.Path(args.file).read_text(encoding="utf-8")
    _refuse_on_errors("comment not posted", lint(text, sections=False).errors)
    client = make_client(args.org, args.project)
    target = _readback(client, args.id)
    posted = client.request("POST", f"wit/workItems/{args.id}/comments", api_version=API_VERSIONS["comments"],
                            params={"format": "html"}, body={"text": text})
    print(f"comment {posted['id']} on {_edit_url(args.org, args.project, args.id)}", flush=True)
    fields = target.get("fields", {})
    failures: list[str] = []
    diffs: list[str] = []

    def write_row() -> None:
        columns = {"comments": _comment_total(client, args.id),
                   "assigned": "yes" if fields.get("System.AssignedTo") else "no"}
        if _has_entry(args, args.id):
            entry = {"org": args.org, "project": args.project, "id": args.id, **columns}
        else:
            entry = _new_entry(args, args.id, kind="commented", area=fields.get("System.AreaPath"),
                               pbi=args.related, state=fields.get("System.State"), **columns)
        upsert_entry(bug_filer_home(), entry)

    def check_stored() -> None:
        stored = client.request("GET", f"wit/workItems/{args.id}/comments/{posted['id']}",
                                api_version=API_VERSIONS["comments"])
        missing = _missing_markup(text, stored.get("text") or "")
        if missing:
            diffs.append("comment missing " + ", ".join(missing))

    _later(failures, "ledger write", write_row)
    _later(failures, "comment read-back", check_stored)
    if args.related and (RELATED, args.related) not in _current_relations(target):
        _later(failures, "Related link", lambda: _patch(client, args.id,
                                                       [_relation_op(args.org, RELATED, args.related)]))
    return _conclude(f"comment {posted['id']} IS posted", diffs, failures)


BLOCK_BREAK = re.compile(r"<(?:/?p|/?div|br|/?li)[^>]*>|\n", re.I)


def _first_line(html: str) -> str:
    for piece in BLOCK_BREAK.split(html):
        text = parse_html(piece).text.strip()
        if text:
            return text[:STATUS_LINE_CHARS]
    return ""


def _comment_thread(client: AdoClient, id: int) -> tuple[list[dict], int]:
    thread = []
    params = {"$top": COMMENT_PAGE_SIZE, "order": "asc"}
    while True:
        found = client.request("GET", f"wit/workItems/{id}/comments", api_version=API_VERSIONS["comments"],
                               params=params)
        thread.extend(found.get("comments", []))
        token = found.get("continuationToken")
        if not token:
            return thread, found.get("totalCount", len(thread))
        params = {**params, "continuationToken": token}


def _status_entry(home: pathlib.Path, client: AdoClient, entry: dict, item: dict) -> list[str]:
    fields = item.get("fields", {})
    id = entry["id"]
    state = fields.get("System.State", "")
    assignee = (fields.get("System.AssignedTo") or {}).get("displayName")
    thread, total = _comment_thread(client, id)
    seen = int(entry.get("comments") or 0)
    state_change = f"state {entry['state']} -> {state}" if entry.get("state") and state != entry["state"] else ""
    lines = []
    if assignee and entry.get("assigned") != "yes":
        lines.append(f"  assigned to {assignee}")
    for comment in thread[seen:]:
        author = (comment.get("createdBy") or {}).get("displayName", "someone")
        lines.append(f"  {author}: {_first_line(comment.get('text') or '')}")
    upsert_entry(home, {**{k: entry[k] for k in ("org", "project", "id")}, "state": state, "comments": total,
                        "assigned": "yes" if assignee else "no", "checked": _today()})
    if not state_change and not lines:
        return [f"#{id} no change"]
    title = f"#{id} {fields.get('System.Title', '')}"
    return [f"{title}: {state_change}" if state_change else title] + lines


def _status_group(home: pathlib.Path, org: str, project: str, group: list[dict], pat: str) -> bool:
    bad = [e for e in group if not str(e["id"]).isdigit()]
    for e in bad:
        print(f"#{e['id']} in {org}/{project}: ledger id is not a number", file=sys.stderr)
    group = [e for e in group if e not in bad]
    ok = not bad
    try:
        client = make_client(org, project, pat)
        categories = state_categories(client)
        tracked = [e for e in group
                   if not e.get("state") or state_category(e["state"], categories) not in CLOSED_CATEGORIES]
        items = {str(i["id"]): i for i in get_items(client, [int(e["id"]) for e in tracked])}
    except AdoError as e:
        print(f"{org}/{project}: {e}", file=sys.stderr)
        return False
    for e in tracked:
        if e["id"] not in items:
            print(f"#{e['id']} not found in {org}/{project}", file=sys.stderr)
            ok = False
            continue
        try:
            print("\n".join(_status_entry(home, client, e, items[e["id"]])))
        except (AdoError, OSError, ValueError) as err:
            print(f"#{e['id']} in {org}/{project}: {err}", file=sys.stderr)
            ok = False
    return ok


def cmd_status(args) -> int:
    home = bug_filer_home()
    entries = read_ledger(home)
    if not entries:
        print("ledger is empty")
        return 0
    groups: dict[tuple[str, str], list[dict]] = {}
    for e in entries:
        groups.setdefault((e["org"], e["project"]), []).append(e)
    pat = pat_from_env()
    results = [_status_group(home, org, project, group, pat) for (org, project), group in groups.items()]
    return 0 if all(results) else 5


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def _add_target(p: argparse.ArgumentParser) -> None:
    p.add_argument("--org", required=True)
    p.add_argument("--project", required=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ado_bug.py")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("lint", help="check a ReproSteps HTML file")
    p.add_argument("--file", required=True)
    p.add_argument("--comment", action="store_true", help="a comment body: skip the section checks")
    p.set_defaults(func=cmd_lint)

    p = sub.add_parser("get", help="one work item as JSON")
    _add_target(p)
    p.add_argument("--id", type=int, required=True)
    p.set_defaults(func=cmd_get)

    p = sub.add_parser("recent", help="engineer-filed bugs created in an area recently")
    _add_target(p)
    p.add_argument("--area", required=True)
    p.add_argument("--days", type=int, default=90)
    p.add_argument("--limit", type=_positive_int, default=LIST_LIMIT)
    p.set_defaults(func=cmd_recent)

    p = sub.add_parser("dupes", help="open and recently closed bugs matching symbols or a tag")
    _add_target(p)
    p.add_argument("--term", action="append", default=[])
    p.add_argument("--tag", action="append", default=[])
    p.add_argument("--area")
    p.add_argument("--limit", type=_positive_int, default=LIST_LIMIT)
    p.set_defaults(func=cmd_dupes)

    p = sub.add_parser("iteration", help="a team's current iteration")
    _add_target(p)
    p.add_argument("--team", required=True)
    p.set_defaults(func=cmd_iteration)

    p = sub.add_parser("create", help="file a Bug from a draft JSON, read it back, ledger it")
    _add_target(p)
    p.add_argument("--draft", required=True)
    p.set_defaults(func=cmd_create)

    p = sub.add_parser("update", help="correct a filed Bug to match its draft")
    _add_target(p)
    p.add_argument("--id", type=int, required=True)
    p.add_argument("--draft", required=True)
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("comment", help="add an HTML comment to a Bug, optionally a Related link")
    _add_target(p)
    p.add_argument("--id", type=int, required=True)
    p.add_argument("--file", required=True)
    p.add_argument("--related", type=int)
    p.set_defaults(func=cmd_comment)

    p = sub.add_parser("status", help="movement on every tracked bug in the ledger")
    p.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except CliExit as e:
        print(str(e), file=sys.stderr)
        return e.code
    except AdoError as e:
        print(str(e), file=sys.stderr)
        return 5


if __name__ == "__main__":
    sys.exit(main())
