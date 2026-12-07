from __future__ import annotations

import argparse
import pathlib
import re
import sys
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlsplit

REQUIRED_SECTIONS = ("Summary", "Steps to reproduce", "Actual", "Expected", "Impact")
OPTIONAL_SECTIONS = ("Related",)

DASH = re.compile("[–—]")
GITHUB_REF = re.compile(r"https://github\.com/[^/]+/[^/]+/(?:blob|tree)/([^/?#\"'\s]+)")
SHA40 = re.compile(r"^[0-9a-f]{40}$")
CREDENTIAL_NAME = re.compile(
    r"(?i)(token|secret|password|passwd|bearer|signature|^sig$|(^|[_-])(api|access|subscription)?[_-]?key$)")
CREDENTIAL_VALUE = re.compile(r"^[A-Za-z0-9+/_=-]{40,}$")
GUID = re.compile(r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b")
LONG_TOKEN = re.compile(r"\b(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{32,}\b")
SECRET_ASSIGNMENT = re.compile(r"(?i)\b(password|passwd|pwd|secret|authorization|bearer)\s*[:=]\s*\S+")
TEXT_URL = re.compile(r"https?://[^\s\"'<>]+")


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
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.parsed.links.append(href)
        if tag == "h3":
            self._close_section()
            self._heading = []
        elif tag in ("p", "li", "br", "div", "tr"):
            self._emit(" ")

    def handle_endtag(self, tag):
        if tag == "h3" and self._heading is not None:
            name = " ".join("".join(self._heading).split())
            self.parsed.sections.append((name, ""))
            self._heading = None
            self._section_body = []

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
    collector.feed(html)
    collector.close()
    return collector.parsed


def _urls(html: str, parsed: Parsed) -> list[str]:
    seen: list[str] = []
    for url in parsed.links + TEXT_URL.findall(parsed.text):
        if url not in seen:
            seen.append(url)
    return seen


def _is_sha_permalink(url: str) -> bool:
    match = GITHUB_REF.match(url)
    return bool(match and SHA40.match(match.group(1)))


def _credential_problem(url: str) -> str | None:
    parts = urlsplit(url)
    if "@" in parts.netloc:
        return "user info in URL"
    for name, value in parse_qsl(parts.query, keep_blank_values=True):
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


def lint(html: str) -> LintResult:
    parsed = parse_html(html)
    result = LintResult()

    dash = DASH.search(parsed.text) or DASH.search(html)
    if dash:
        source = parsed.text if DASH.search(parsed.text) else html
        result.errors.append(f'em or en dash: "{_snippet(source, dash.start(), dash.end())}"')

    for url in _urls(html, parsed):
        ref = GITHUB_REF.match(url)
        if ref and not SHA40.match(ref.group(1)):
            result.errors.append(f"github link not at a 40-character SHA: {url}")
        if not _is_sha_permalink(url):
            problem = _credential_problem(url)
            if problem:
                result.errors.append(f"{problem}: {url}")

    result.errors.extend(_section_errors(parsed.sections))

    for match in GUID.finditer(parsed.text):
        result.flags.append(f"GUID-shaped string: {match.group(0)}")
    for match in LONG_TOKEN.finditer(parsed.text):
        value = match.group(0)
        if SHA40.match(value) or GUID.fullmatch(value):
            continue
        result.flags.append(f"token-shaped string: {value}")
    for match in SECRET_ASSIGNMENT.finditer(parsed.text):
        result.flags.append(f"secret-shaped assignment: {match.group(0)}")
    return result


def cmd_lint(args) -> int:
    result = lint(pathlib.Path(args.file).read_text(encoding="utf-8"))
    for error in result.errors:
        print(f"ERROR: {error}")
    for flag in result.flags:
        print(f"FLAG: {flag}")
    if not result.errors and not result.flags:
        print("OK")
    return 1 if result.errors else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ado_bug.py")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("lint", help="check a ReproSteps HTML file")
    p.add_argument("--file", required=True)
    p.set_defaults(func=cmd_lint)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
