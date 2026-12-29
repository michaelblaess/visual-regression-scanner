"""Fremde Sitemaps und Seiten duerfen nichts ausloesen, was der Anwender nicht will."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from helpers import LocalServer, https_server, make_app, screen_state, settle, skip_without_browser, two_servers
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright
from textual.widgets import Checkbox

from visual_regression_scanner.app import VisualRegressionScannerApp, _extract_hostname, _SitemapErrorScreen
from visual_regression_scanner.models import settings as settings_module
from visual_regression_scanner.models.fetch import FetchLimitError, fetch_limited
from visual_regression_scanner.models.robots import RobotsChecker
from visual_regression_scanner.models.scan_result import ComparisonStatus, ScreenshotResult
from visual_regression_scanner.models.settings import Settings, write_private_text
from visual_regression_scanner.screens.diff_detail import DiffDetailScreen
from visual_regression_scanner.screens.reset_confirm import ResetConfirmScreen
from visual_regression_scanner.services.chromium import SandboxBlockedError, launch_browser
from visual_regression_scanner.services.screenshotter import Screenshotter
from visual_regression_scanner.text_safety import clean_text, is_web_url, markup_t

_COOKIES = [{"name": "auth", "value": "geheim"}]
_CLICK = "[@click=app.quit]KLICK[/]"


def _open(app: VisualRegressionScannerApp, scan: bool = False) -> tuple[str, list[str]]:
    """Laedt die Sitemap (und scannt): Text des Fehlerdialogs und Log."""

    async def drive() -> tuple[str, list[str]]:
        async with app.run_test(size=(200, 45)) as pilot:
            await settle(app, pilot)
            if scan:
                app.action_start_scan()
                await settle(app, pilot)
            dialog = app.screen._message if isinstance(app.screen, _SitemapErrorScreen) else ""
            return dialog, list(app._log_lines)

    return asyncio.run(drive())


@pytest.fixture
def _browser() -> None:
    """Ueberspringt, wenn der echte Browser hier nicht starten kann."""

    async def start() -> None:
        async with async_playwright() as playwright:
            await (await launch_browser(playwright)).close()

    try:
        asyncio.run(start())
    except SandboxBlockedError:
        assert sys.platform == "linux"
        pytest.skip("Sandbox gesperrt")
    except PlaywrightError as e:
        skip_without_browser(e)


# --- Ziele aus der Sitemap ---------------------------------------------------


def test_sitemap_keeps_only_web_entries(monkeypatch: Any, tmp_path: Path) -> None:
    server = LocalServer()
    try:
        server.add_sitemap("/sitemap.xml", f"{server.url}/a", "file:///C:/Windows/win.ini", "javascript:alert(1)")
        app = make_app(monkeypatch, sitemap_url=f"{server.url}/sitemap.xml", screenshots_dir=str(tmp_path))
        _, log = _open(app)
    finally:
        server.close()
    assert app._urls == [f"{server.url}/a"]
    assert any("2 Einträge verworfen" in line for line in log)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.example.com/a", "www.example.com"),
        ("https://m\u00fcller.de/", "m\u00fcller.de"),
        ("http://[::1]:8080/", "__1"),
        ("http://../x", "unknown"),
        ("http://./x", "unknown"),
        ("http://a\\..\\..\\b/x", "a_.._.._b"),
    ],
)
def test_site_directory_stays_inside(url: str, expected: str) -> None:
    name = _extract_hostname(url)
    assert name == expected
    root = Path.cwd().resolve()
    assert (root / name).resolve().parent == root


# --- Cookies -----------------------------------------------------------------


@pytest.mark.usefixtures("_browser")
def test_cookies_only_reach_the_entered_host(monkeypatch: Any, tmp_path: Path) -> None:
    html = {"Content_Type": "text/html"}
    with two_servers() as (target, foreign, target_url, foreign_url):
        target.add("/sitemap.xml", status=302, Location=f"{foreign_url}/s.xml")
        foreign.add_sitemap("/s.xml", f"{foreign_url}/b", f"{target_url}/a")
        target.add("/a", "<title>a</title>", **html)
        foreign.add("/b", "<title>b</title>", **html)
        app = make_app(
            monkeypatch, sitemap_url=f"{target_url}/sitemap.xml", cookies=_COOKIES, screenshots_dir=str(tmp_path)
        )
        _, log = _open(app, scan=True)

        assert ("/sitemap.xml", "auth=geheim") in target.requests
        assert ("/a", "auth=geheim") in target.requests
        assert {"/s.xml", "/robots.txt", "/b"} <= {path for path, _ in foreign.requests}
        assert foreign.cookies() == {""}
    assert [r.status for r in app._results] == [ComparisonStatus.NEW_BASELINE] * 2
    assert not any("geheim" in line for line in log)


# --- Zertifikate und Sandbox -------------------------------------------------


def test_app_verifies_certificates_unless_switched_off(monkeypatch: Any, tmp_path: Path) -> None:
    with https_server() as server:
        server.add("/robots.txt", "")
        server.add_sitemap("/sitemap.xml", f"{server.url}/a")
        options = {"sitemap_url": f"{server.url}/sitemap.xml", "screenshots_dir": str(tmp_path)}

        app = make_app(monkeypatch, **options)
        dialog, _ = _open(app)
        assert "Zertifikat von localhost abgelehnt" in dialog
        assert "--insecure" in dialog
        assert app._urls == []
        assert server.requests == []

        app = make_app(monkeypatch, insecure=True, **options)
        dialog, log = _open(app)
        assert (app._urls, dialog) == ([f"{server.url}/a"], "")
        assert any("Zertifikatsprüfung ist ausgeschaltet" in line for line in log)

        Settings(verify_tls=False).save()
        app = make_app(monkeypatch, **options)
        assert _open(app)[0] == ""
        assert app._urls == [f"{server.url}/a"]


@pytest.mark.usefixtures("_browser")
def test_browser_needs_a_valid_certificate(tmp_path: Path) -> None:
    with https_server() as server:
        server.add("/a", "<title>x</title>", Content_Type="text/html")

        def capture(**options: Any) -> ScreenshotResult:
            result = ScreenshotResult(url=f"{server.url}/a")
            shooter = Screenshotter(timeout=10, rate_per_minute=0, **options)
            asyncio.run(shooter.capture_urls([result], str(tmp_path)))
            return result

        strict = capture()
        assert strict.status is ComparisonStatus.ERROR
        assert "ERR_CERT" in strict.error_message
        assert strict.retry_count == 1
        assert server.requests == []
        assert Path(capture(verify_tls=False).screenshot_path).is_file()


@pytest.mark.parametrize(
    ("stored", "expected"), [({}, True), ({"verify_tls": None}, True), ({"verify_tls": False}, False)]
)
def test_settings_file_defaults_to_verification(stored: dict[str, Any], expected: bool) -> None:
    settings_module.SETTINGS_FILE.write_text(json.dumps(stored), encoding="utf-8")
    assert Settings.load().verify_tls is expected


def test_insecure_is_never_saved_but_the_checkbox_is(monkeypatch: Any) -> None:
    app = make_app(monkeypatch, insecure=True)

    async def drive() -> None:
        async with app.run_test() as pilot:
            for checked in (True, False):
                app.action_show_settings()
                await pilot.pause()
                box = app.screen.query_one("#set-verify-tls", Checkbox)
                assert box.value is True
                box.value = checked
                await pilot.press("ctrl+s")
                await pilot.pause()
                assert Settings.load().verify_tls is checked
                assert app.verify_tls is False

    asyncio.run(drive())


def _fake_playwright(calls: list[dict[str, Any]], *errors: str) -> Any:
    pending = list(errors)

    async def launch(**kwargs: Any) -> object:
        calls.append(kwargs)
        if pending:
            raise PlaywrightError(pending.pop(0))
        return object()

    return SimpleNamespace(chromium=SimpleNamespace(launch=launch))


def test_browser_starts_with_sandbox_and_proxy() -> None:
    calls: list[dict[str, Any]] = []
    shooter = Screenshotter(proxy="http://proxy.example.com:8080")
    shooter._playwright = _fake_playwright(calls)
    asyncio.run(shooter._launch_browser())
    assert len(calls) == 1
    assert calls[0]["channel"] is None, "Chrome zeichnet anders, die Referenzen wuerden abweichen"
    assert "--no-sandbox" not in calls[0]["args"]
    assert calls[0]["proxy"] == {"server": "http://proxy.example.com:8080"}


def test_blocked_sandbox_is_explained_without_fallback(monkeypatch: Any) -> None:
    from visual_regression_scanner.services import chromium

    monkeypatch.setattr(chromium, "sandbox_enabled", lambda: True)
    calls: list[dict[str, Any]] = []
    with pytest.raises(SandboxBlockedError, match="Google Chrome installieren"):
        asyncio.run(launch_browser(_fake_playwright(calls, "No usable sandbox!", "chrome is not found")))
    assert [call["channel"] for call in calls] == [None, "chrome"]
    assert all(call["chromium_sandbox"] is True for call in calls)


# --- Fremdtext in der Oberflaeche --------------------------------------------


@pytest.mark.parametrize("text", [_CLICK, "[/[x]", "a\x1b]52;c;QUJD\x1b\\b\x9b2J"])
@pytest.mark.parametrize("dialog", ["", "error", "detail", "reset"])
def test_foreign_text_triggers_nothing(monkeypatch: Any, text: str, dialog: str) -> None:
    app = make_app(monkeypatch)
    url = f"https://example.com/{text}"
    # Steuerzeichen kommen nur in Fehlertexten bis hierher, die Sitemap verwirft solche Adressen
    page = ScreenshotResult(
        url=url if is_web_url(url) else "https://example.com/",
        status=ComparisonStatus.ERROR,
        error_message=clean_text(text),
    )
    screens = {
        "error": lambda: _SitemapErrorScreen(text),
        "detail": lambda: DiffDetailScreen(page),
        "reset": lambda: ResetConfirmScreen(clean_text(text), 1),
    }

    async def drive() -> None:
        async with app.run_test(size=(200, 60)) as pilot:
            app._results = [page]
            app.query_one("#results-table").load_results([page])  # type: ignore[attr-defined]
            app._write_log(markup_t("log.compare_error", url=page.url, error=text))
            if dialog:
                app.push_screen(screens[dialog]())
            for _ in range(4):
                await pilot.pause()
            rendered, actions = screen_state(app)
            assert actions == set()
            assert "\x1b" not in rendered
            assert "\x9b" not in rendered

    asyncio.run(drive())


# --- Grenzen -----------------------------------------------------------------


def test_robots_pattern_with_many_stars_is_fast() -> None:
    checker = RobotsChecker()
    checker._parse(f"User-agent: *\nDisallow: /{'*a' * 5}*b\n")
    start = time.monotonic()
    assert checker.is_allowed(f"https://example.com/{'a' * 150}") is True
    assert time.monotonic() - start < 0.5


def test_large_answer_is_aborted() -> None:
    async def drive() -> None:
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b"x" * 10_000))
        async with httpx.AsyncClient(transport=transport) as client:
            await fetch_limited(client, "https://example.com/s.xml", 5000)

    with pytest.raises(FetchLimitError):
        asyncio.run(drive())


@pytest.mark.skipif(os.name != "posix", reason="Dateirechte gibt es so nur unter POSIX")
def test_private_file_mode(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("alt", encoding="utf-8")
    path.chmod(0o644)
    write_private_text(path, "neu")
    assert path.stat().st_mode & 0o777 == 0o600


def test_full_page_setting_applies_without_switch() -> None:
    from visual_regression_scanner.__main__ import _build_parser

    assert _build_parser().parse_args([]).full_page is False
