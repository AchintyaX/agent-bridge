"""Static checks on the web dashboard (bridge/web): no build step, no external resources, CSP-safe
markup, and no HTML-from-data sinks in the script. No browser needed."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from bridge.store import new_task_id

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "bridge" / "web"
FILES = ["index.html", "app.js", "style.css", "logo.svg"]
# The SVG namespace is an identifier, not a fetched resource.
ALLOWED_URLS = {"http://www.w3.org/2000/svg"}


def _read(name: str) -> str:
    return (WEB / name).read_text(encoding="utf-8")


class _Collector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.script_bodies: list[str] = []
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        if tag == "script":
            self._in_script = True
            self.script_bodies.append("")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self.script_bodies[-1] += data


@pytest.fixture(scope="module")
def page() -> _Collector:
    c = _Collector()
    c.feed(_read("index.html"))
    return c


@pytest.mark.parametrize("name", FILES)
def test_web_files_exist(name: str) -> None:
    f = WEB / name
    assert f.is_file() and f.stat().st_size > 0


def test_logo_is_the_docs_logo() -> None:
    assert (WEB / "logo.svg").read_bytes() == (ROOT / "docs" / "assets" / "logo.svg").read_bytes()


def test_index_has_no_inline_script(page: _Collector) -> None:
    scripts = [a for t, a in page.tags if t == "script"]
    assert scripts, "the page must load app.js"
    for attrs in scripts:
        assert attrs.get("src"), "every <script> must have a src (CSP: script-src 'self')"
    assert all(not body.strip() for body in page.script_bodies)


def test_index_has_no_inline_handlers_or_styles(page: _Collector) -> None:
    for tag, attrs in page.tags:
        assert tag != "style", "no <style> blocks (CSP: style-src 'self')"
        for name in attrs:
            assert not name.lower().startswith("on"), f"inline handler {name} on <{tag}>"
            assert name.lower() != "style", f"style attribute on <{tag}>"


def test_index_references_only_ui_static_assets(page: _Collector) -> None:
    refs = []
    for tag, attrs in page.tags:
        for name in ("src", "href"):
            value = attrs.get(name)
            if value is None:
                continue
            if tag == "a" and name == "href" and value.startswith("#"):
                continue  # in-page hash routes
            refs.append(value)
    assert refs
    for ref in refs:
        assert ref.startswith("/ui/static/"), ref
        assert (WEB / ref.removeprefix("/ui/static/")).is_file(), f"missing asset {ref}"


def test_index_credits_the_logo() -> None:
    footer = _read("index.html").split("<footer", 1)[1]
    assert "Twemoji" in footer and "CC-BY 4.0" in footer


@pytest.mark.parametrize(
    "sink",
    ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "srcdoc"],
)
def test_app_js_has_no_html_or_code_sinks(sink: str) -> None:
    assert sink not in _read("app.js")


def test_app_js_timers_take_functions_not_strings() -> None:
    assert not re.search(r"set(?:Timeout|Interval)\(\s*['\"`]", _read("app.js"))


def test_app_js_builds_links_only_from_validated_ids() -> None:
    js = _read("app.js")
    assignments = re.findall(r"\.href\s*=\s*([^;]+);", js)
    assert assignments
    assert set(assignments) <= {"taskHref(t.id)", '"#/"'}, assignments
    assert 'setAttribute("href"' not in js and "setAttribute('href'" not in js
    # taskHref and every API path go through the id check.
    assert re.search(r"function taskHref\(id\) \{\s*return isValidId\(id\)", js)
    for m in re.finditer(r'"/api/tasks/" \+ ([\w.]+)', js):
        assert m.group(1) == "v.id", m.group(0)
    assert "isValidId(v.id)" in js


def test_task_id_regex_matches_store_format() -> None:
    js = _read("app.js")
    m = re.search(r"const TASK_ID_RE = /(.+?)/;", js)
    assert m, "TASK_ID_RE missing from app.js"
    assert m.group(1) == "^t-[0-9a-f]{8}$"
    pattern = re.compile(m.group(1))
    for _ in range(50):
        assert pattern.match(new_task_id())
    for bad in ["t-1234567", "t-123456789", "t-ABCDEF12", "x-12345678", "t-1234567g", "../t-12345678"]:
        assert not pattern.match(bad)


@pytest.mark.parametrize("name", FILES)
def test_no_external_urls(name: str) -> None:
    text = _read(name)
    urls = set(re.findall(r"https?://[^\s\"'()<>]+", text))
    assert urls <= ALLOWED_URLS, urls - ALLOWED_URLS
    assert not re.search(r"[\"'(=]\s*//[\w.-]", text), "protocol-relative URL"


def test_css_loads_nothing() -> None:
    css = _read("style.css")
    assert "@import" not in css
    assert "url(" not in css
    assert "@font-face" not in css


def test_app_uses_contract_endpoints_and_csrf_header() -> None:
    js = _read("app.js")
    for path in ['"/api/events"', '"/api/tasks?scope=all"', '"/cancel"', '"/activity?limit=']:
        assert path in js, path
    assert '"X-Bridge-Csrf": "1"' in js
    assert 'credentials: "same-origin"' in js


def test_app_js_names_every_harness() -> None:
    """The dashboard shows readable names for every harness the task spec accepts."""
    from bridge.models import Harness

    js = _read("app.js")
    m = re.search(r"const HARNESS_LABELS = \{([^}]*)\}", js)
    assert m, "HARNESS_LABELS missing"
    keys = set(re.findall(r'"?([a-z-]+)"?\s*:', m.group(1)))
    assert keys == {h.value for h in Harness}
    assert "harnessLabel(t.harness)" in js and "harnessLabel(spec.harness)" in js
