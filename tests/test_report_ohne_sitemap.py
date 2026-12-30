"""Laedt die Sitemap nicht, zeigt ``--output-json`` den Fehler statt abzustuerzen."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from helpers import LocalServer, make_app, settle

from visual_regression_scanner.app import _SitemapErrorScreen


def test_failed_sitemap_does_not_start_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = LocalServer()
    report = tmp_path / "report.json"
    app = make_app(
        monkeypatch,
        sitemap_url=f"{server.url}/fehlt.xml",
        output_json=str(report),
        screenshots_dir=str(tmp_path / "shots"),
    )

    async def drive() -> bool:
        async with app.run_test(size=(200, 45)) as pilot:
            await settle(app, pilot)
            return isinstance(app.screen, _SitemapErrorScreen)

    try:
        shown = asyncio.run(drive())
    finally:
        server.close()
    assert shown
    assert not report.exists()
