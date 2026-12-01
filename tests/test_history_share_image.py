# -*- coding: utf-8 -*-

from types import SimpleNamespace
import os
import shutil
import struct
from pathlib import Path

import pytest
from fastapi import HTTPException

from api.v1.endpoints import history as history_endpoint
from src.share_image import DEFAULT_XIAOHONGSHU_HANDLE, DEFAULT_XIAOHONGSHU_QR_PATH


class _FakeHistoryService:
    def __init__(self, result, markdown="# 中钨高新 000657 分析报告"):
        self.result = result
        self.markdown = markdown

    def resolve_and_get_detail(self, record_id):
        return self.result

    def get_markdown_report(self, record_id):
        return self.markdown


def _patch_service(monkeypatch, result, markdown="# 中钨高新 000657 分析报告"):
    service = _FakeHistoryService(result, markdown)
    monkeypatch.setattr(history_endpoint, "HistoryService", lambda _db: service)
    monkeypatch.setattr(
        history_endpoint,
        "get_config",
        lambda: SimpleNamespace(
            markdown_to_image_max_chars=15000,
            md2img_engine="markdown-to-file",
        ),
    )
    return service


def test_history_share_image_returns_png_with_stock_payload(monkeypatch):
    raw_result = {"code": "000657", "name": "中钨高新", "dashboard": {}}
    _patch_service(
        monkeypatch,
        {
            "id": 17,
            "report_type": "detailed",
            "raw_result": raw_result,
            "context_snapshot": {},
        },
    )
    calls = []

    def fake_markdown_to_image(markdown, **kwargs):
        calls.append((markdown, kwargs))
        return b"\x89PNG\r\n\x1a\nposter"

    monkeypatch.setattr(history_endpoint, "markdown_to_image", fake_markdown_to_image)

    response = history_endpoint.get_history_share_image("17", db_manager=object())

    assert response.status_code == 200
    assert response.media_type == "image/png"
    assert response.body.startswith(b"\x89PNG")
    assert response.headers["content-disposition"] == 'attachment; filename="dsa-report-17.png"'
    assert calls[0][1]["structured_payload"] is raw_result
    assert calls[0][1]["max_chars"] == 15000


def test_history_share_image_prefers_market_review_payload(monkeypatch):
    market_payload = {"kind": "market_review", "date": "2026-08-01"}
    _patch_service(
        monkeypatch,
        {
            "id": 18,
            "report_type": "market_review",
            "raw_result": {"raw_response": "market report"},
            "context_snapshot": {"market_review_payload": market_payload},
        },
        markdown="# A股市场复盘",
    )
    captured = {}

    def fake_markdown_to_image(markdown, **kwargs):
        captured.update(kwargs)
        return b"png"

    monkeypatch.setattr(history_endpoint, "markdown_to_image", fake_markdown_to_image)

    history_endpoint.get_history_share_image("18", db_manager=object())

    assert captured["structured_payload"] is market_payload


def test_history_share_image_html_returns_desktop_poster_with_restrictive_csp(monkeypatch):
    raw_result = {"code": "000657", "name": "中钨高新", "dashboard": {}}
    _patch_service(
        monkeypatch,
        {
            "id": 20,
            "report_type": "detailed",
            "raw_result": raw_result,
            "context_snapshot": {},
        },
    )
    captured = {}

    def fake_build_share_image_html(markdown, **kwargs):
        captured["markdown"] = markdown
        captured.update(kwargs)
        return "<!DOCTYPE html><html><body>poster</body></html>"

    monkeypatch.setattr(
        history_endpoint,
        "build_share_image_html",
        fake_build_share_image_html,
    )

    response = history_endpoint.get_history_share_image_html("20", db_manager=object())

    assert response.status_code == 200
    assert response.media_type == "text/html"
    assert b"poster" in response.body
    assert captured["structured_payload"] is raw_result
    assert captured["branding"].xiaohongshu_handle == DEFAULT_XIAOHONGSHU_HANDLE
    assert captured["branding"].xiaohongshu_id == ""
    assert captured["branding"].xiaohongshu_qr_path == DEFAULT_XIAOHONGSHU_QR_PATH
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-security-policy"] == (
        "default-src 'none'; img-src data:; style-src 'unsafe-inline'"
    )


def test_history_share_image_html_rejects_reports_over_configured_limit(monkeypatch):
    _patch_service(
        monkeypatch,
        {
            "id": 21,
            "report_type": "detailed",
            "raw_result": {"code": "000657"},
            "context_snapshot": {},
        },
        markdown="x" * 15001,
    )

    with pytest.raises(HTTPException) as exc_info:
        history_endpoint.get_history_share_image_html("21", db_manager=object())

    assert exc_info.value.status_code == 413
    assert exc_info.value.detail["error"] == "share_image_too_large"


def test_history_share_image_reports_renderer_unavailable(monkeypatch):
    _patch_service(
        monkeypatch,
        {
            "id": 19,
            "report_type": "detailed",
            "raw_result": {"code": "000657"},
            "context_snapshot": {},
        },
    )
    monkeypatch.setattr(history_endpoint, "markdown_to_image", lambda *_args, **_kwargs: None)

    with pytest.raises(HTTPException) as exc_info:
        history_endpoint.get_history_share_image("19", db_manager=object())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["error"] == "share_image_unavailable"


def test_history_share_image_returns_not_found(monkeypatch):
    _patch_service(monkeypatch, None)

    with pytest.raises(HTTPException) as exc_info:
        history_endpoint.get_history_share_image("missing", db_manager=object())

    assert exc_info.value.status_code == 404


def test_report_html_displays_the_complete_archive_without_active_or_external_content(monkeypatch):
    from bs4 import BeautifulSoup

    markdown = """# 归档数据

## 持仓快照

| 项目 | 值 |
|----|----|
| 交易日 | 11 月 27 日 |

## 持仓者作战计划

1. 保留第一项
2. 保留最后一项

[引用来源](https://example.invalid/reference) ![附图说明](https://example.invalid/image.png)

<script>unsafe()</script><iframe src="file:///private"></iframe><b onclick="unsafe()">原始标签正文</b>

[dsa-market]: # (hidden-data)
"""
    _patch_service(monkeypatch, {"id": 28, "raw_result": {"name": "其它标题"}}, markdown)
    response = history_endpoint.get_history_share_image_html("28", db_manager=object(), layout="report")
    doc = BeautifulSoup(response.body, "html.parser")
    assert response.headers["x-dsa-share-layout"] == "report"
    assert doc.html.get("data-share-layout") == "report"
    assert doc.h1.get_text(strip=True) == "归档数据"
    assert [node.get_text(strip=True) for node in doc.find_all("h2")] == ["持仓快照", "持仓者作战计划"]
    assert doc.td.get_text(strip=True) == "交易日" and doc.find_all("li")[-1].get_text(strip=True) == "保留最后一项"
    assert all(text in doc.body.get_text() for text in ("原始标签正文", "引用来源", "附图说明"))
    assert not doc.select("script,iframe,img,[src],[href],[onclick]")
    assert all(text not in doc.body.get_text() for text in ("其它标题", "hidden-data", "unsafe()", "file:///private"))
    assert "default-src 'none'" in response.headers["content-security-policy"]


def test_full_report_is_not_cut_off_by_the_compact_poster_limit(monkeypatch):
    markdown = "# 完整版\n\n" + "长文本。" * 3800 + "\n\n最终归档段落"
    _patch_service(monkeypatch, {"id": 29}, markdown)
    response = history_endpoint.get_history_share_image_html("29", db_manager=object(), layout="report")
    assert "最终归档段落" in response.body.decode()
    with pytest.raises(HTTPException) as too_large:
        history_endpoint.get_history_share_image("29", db_manager=object(), layout="poster")
    assert too_large.value.status_code == 413


def test_web_history_renders_poster_and_full_page_with_installed_browser_and_missing_wkhtml(monkeypatch):
    browser_paths = [Path(os.getenv("ProgramFiles(x86)", "/nonexistent")) / "Microsoft/Edge/Application/msedge.exe",
                     Path(os.getenv("LOCALAPPDATA", "/nonexistent")) / "Google/Chrome/Application/chrome.exe",
                     Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
    if not (any(p.is_file() for p in browser_paths) or any(shutil.which(n) for n in ("chromium", "google-chrome", "chrome"))):
        pytest.skip("System Chromium browser is unavailable")
    markdown = "# 市场复盘\n\n" + "\n\n".join(f"## 第 {i} 节\n\n保留此段结论" for i in range(35))
    _patch_service(monkeypatch, {"id": 30, "report_type": "market_review",
                                 "context_snapshot": {"market_review_payload": {"kind": "market_review"}}}, markdown)
    config = SimpleNamespace(markdown_to_image_max_chars=15000, md2img_engine="wkhtmltoimage")
    monkeypatch.setattr(history_endpoint, "get_config", lambda: config)
    monkeypatch.setattr("src.config.get_config", lambda: config)
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "wkhtmltoimage" else real_which(name))
    for layout in ("poster", "report"):
        response = history_endpoint.get_history_share_image("30", db_manager=object(), **({"layout": layout} if layout == "report" else {}))
        assert response.media_type == "image/png" and response.body.startswith(b"\x89PNG\r\n\x1a\n")
        assert response.headers["x-dsa-share-layout"] == layout
        width, height = struct.unpack(">II", response.body[16:24])
        assert width == 1080 and height > (2000 if layout == "report" else 700)


def test_parallel_exports_are_bounded_and_release_capacity_after_render_failure(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    _patch_service(monkeypatch, {"id": 31})
    occupied = Barrier(3)
    finish = Event()

    def occupied_render(*args, **kwargs):
        occupied.wait(timeout=6)
        finish.wait(timeout=6)
        return None

    monkeypatch.setattr(history_endpoint, "markdown_to_image", occupied_render)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(history_endpoint.get_history_share_image, "31", db_manager=object()) for _ in range(2)]
        try:
            occupied.wait(timeout=6)
            with pytest.raises(HTTPException) as busy:
                history_endpoint.get_history_share_image("31", db_manager=object())
            assert busy.value.status_code == 503 and busy.value.detail["error"] == "share_image_busy"
            assert busy.value.headers["Retry-After"]
        finally:
            finish.set()
        for future in futures:
            assert isinstance(future.exception(), HTTPException)
    monkeypatch.setattr(history_endpoint, "markdown_to_image", lambda *a, **kw: b"png")
    assert history_endpoint.get_history_share_image("31", db_manager=object()).status_code == 200
