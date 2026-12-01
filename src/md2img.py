# -*- coding: utf-8 -*-
"""
===================================
Markdown 转图片工具模块
===================================

将 Markdown 转为通知海报、历史分享海报或完整报告长图。历史图片导出支持系统无头 Chromium。
"""

import base64
import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Optional

from src.share_image import (
    ShareImageBranding,
    build_report_image_html,
    build_share_image_html,
    share_image_branding_from_config,
)

logger = logging.getLogger(__name__)

REPORT_IMAGE_MAX_CHARS = 100_000
_IMAGE_WIDTH = 1080
_IMAGE_MAX_HEIGHT = 20_000  # Same single-image limit as the desktop renderer.


class ShareImageTooLarge(ValueError):
    """The complete reading page exceeds the single-PNG pixel budget."""


def _installed_chromium() -> Optional[str]:
    for name in ("chromium", "chromium-browser", "google-chrome", "msedge"):
        if executable := shutil.which(name):
            return executable
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if root := os.getenv(variable):
            for relative in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
                if (exe := Path(root) / relative).is_file():
                    return str(exe)
    for app in ("Google Chrome", "Microsoft Edge", "Chromium"):
        exe = Path("/Applications") / f"{app}.app/Contents/MacOS/{app}"
        if exe.is_file():
            return str(exe)
    return None


def _capture_browser_page(connection, html_document: str) -> bytes:
    """Capture only a new blank target in our disposable local browser."""
    call_id = 0
    session_id = None

    def call(method, **params):
        nonlocal call_id
        call_id += 1
        message = {"id": call_id, "method": method, "params": params}
        if session_id:
            message["sessionId"] = session_id
        connection.send(json.dumps(message))
        while True:
            reply = json.loads(connection.recv())
            if reply.get("id") == call_id:
                if "error" in reply:
                    raise RuntimeError(f"Browser could not execute {method}")
                return reply["result"]

    target = call("Target.createTarget", url="about:blank")
    session_id = call("Target.attachToTarget", targetId=target["targetId"], flatten=True)["sessionId"]
    call("Emulation.setDeviceMetricsOverride", width=_IMAGE_WIDTH, height=720, deviceScaleFactor=1, mobile=False)
    frame = call("Page.getFrameTree")["frameTree"]["frame"]["id"]
    call("Page.setDocumentContent", frameId=frame, html=html_document)
    wait_for_assets = ("Promise.all([document.fonts.ready, "
                       "...Array.from(document.images, i => i.decode().catch(() => {}))]).then(() => true)")
    call("Runtime.evaluate", expression=wait_for_assets, awaitPromise=True)
    bounds = call("Page.getLayoutMetrics")["cssContentSize"]
    height = math.ceil(bounds["height"])
    if math.ceil(bounds["width"]) > _IMAGE_WIDTH or not 0 < height <= _IMAGE_MAX_HEIGHT:
        raise ShareImageTooLarge("Document exceeds single-image dimensions")
    clip = {"x": 0, "y": 0, "width": _IMAGE_WIDTH, "height": height, "scale": 1}
    return base64.b64decode(call("Page.captureScreenshot", format="png", clip=clip, captureBeyondViewport=True)["data"])


def _render_with_system_browser(html_document: str) -> Optional[bytes]:
    executable = _installed_chromium()
    if not executable:
        return None
    try:
        import websocket

        with tempfile.TemporaryDirectory(prefix="dsa-share-") as profile:
            command = [executable, "--headless", "--hide-scrollbars", "--disable-extensions",
                       "--disable-background-networking", "--disable-component-update", "--disable-sync",
                       "--no-first-run", "--no-default-browser-check", "--remote-debugging-port=0",
                       "--remote-debugging-address=127.0.0.1", "--host-resolver-rules=MAP * ~NOTFOUND",
                       f"--user-data-dir={profile}", "about:blank"]
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                marker = Path(profile) / "DevToolsActivePort"
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and process.poll() is None:
                    if marker.is_file() and len(lines := marker.read_text(encoding="utf-8").splitlines()) == 2:
                        break
                    time.sleep(.05)
                else:
                    raise TimeoutError("Headless browser did not start")
                connection = websocket.create_connection(f"ws://127.0.0.1:{int(lines[0])}{lines[1]}",
                                                         timeout=20, suppress_origin=True, http_no_proxy=["127.0.0.1"])
                try:
                    return _capture_browser_page(connection, html_document)
                finally:
                    try:
                        connection.send('{"id":0,"method":"Browser.close"}')
                    finally:
                        connection.close()
            finally:
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    except ShareImageTooLarge:
        raise
    except Exception as exc:
        logger.warning("System browser image conversion failed (%s)", type(exc).__name__)
        return None


def _share_image_branding(config: object) -> ShareImageBranding:
    return share_image_branding_from_config(config)


def _resolve_playwright_command() -> Optional[str]:
    """Resolve a global or repository-local Playwright CLI executable."""
    command = shutil.which("playwright")
    if command:
        return command

    repository_root = Path(__file__).resolve().parent.parent
    executable_name = "playwright.cmd" if os.name == "nt" else "playwright"
    local_command = repository_root / "apps" / "dsa-web" / "node_modules" / ".bin" / executable_name
    if local_command.is_file():
        return str(local_command)
    return None


def _markdown_to_image_playwright(
    markdown_text: str,
    structured_payload: Optional[Mapping[str, Any]] = None,
    branding: Optional[ShareImageBranding] = None,
    *, html_document: Optional[str] = None,
) -> Optional[bytes]:
    """Convert a share-poster HTML document to PNG with Playwright Chromium."""
    playwright_command = _resolve_playwright_command()
    if playwright_command is None:
        logger.warning(
            "Playwright CLI not found. Install Web dependencies with: "
            "cd apps/dsa-web && npm ci. Fallback to text."
        )
        return None

    temp_dir = tempfile.mkdtemp()
    html_path = Path(temp_dir) / "report.html"
    png_path = Path(temp_dir) / "report.png"
    try:
        html_path.write_text(
            html_document or build_share_image_html(
                markdown_text,
                structured_payload=structured_payload,
                branding=branding,
            ),
            encoding="utf-8",
        )
        result = subprocess.run(
            [
                playwright_command,
                "screenshot",
                "--browser",
                "chromium",
                "--viewport-size",
                "1080,720",
                "--full-page",
                html_path.resolve().as_uri(),
                str(png_path),
            ],
            capture_output=True,
            timeout=60,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode == 0 and png_path.exists():
            return png_path.read_bytes()

        stderr = result.stderr.decode("utf-8", errors="replace")
        logger.error("Playwright image conversion failed: %s", stderr[:500])
        return None
    except Exception as exc:
        logger.error("Playwright image conversion error: %s", exc)
        return None
    finally:
        try:
            shutil.rmtree(temp_dir)
        except Exception as exc:
            logger.debug("Failed to remove temp dir %s: %s", temp_dir, exc)


def _markdown_to_image_m2f(
    markdown_text: str,
    structured_payload: Optional[Mapping[str, Any]] = None,
    branding: Optional[ShareImageBranding] = None,
    *, html_document: Optional[str] = None,
) -> Optional[bytes]:
    """Convert Markdown to PNG via markdown-to-file (m2f) CLI. Better emoji support (Issue #455)."""
    m2f_command = shutil.which("m2f")
    if m2f_command is None:
        logger.warning(
            "m2f (markdown-to-file) not found in PATH. "
            "Install with: npm i -g markdown-to-file. Fallback to text."
        )
        return None

    temp_dir = None
    try:
        temp_dir = tempfile.mkdtemp()
        md_path = os.path.join(temp_dir, "report.md")
        with open(md_path, "w", encoding="utf-8") as f:
            # m2f keeps raw HTML in Markdown input, allowing both engines to
            # share the same deterministic poster layout and embedded QR codes.
            f.write(
                html_document or build_share_image_html(
                    markdown_text,
                    structured_payload=structured_payload,
                    branding=branding,
                )
            )

        result = subprocess.run(
            [m2f_command, md_path, "png", f"outputDirectory={temp_dir}"],
            capture_output=True,
            timeout=60,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        png_path = os.path.join(temp_dir, "report.png")
        if result.returncode != 0 or not os.path.isfile(png_path):
            logger.warning(
                "m2f conversion failed: returncode=%s, stderr=%s",
                result.returncode,
                (result.stderr or b"").decode("utf-8", errors="replace")[:200],
            )
            return None

        with open(png_path, "rb") as f:
            return f.read()
    except subprocess.TimeoutExpired:
        logger.warning("m2f conversion timed out (60s)")
        return None
    except Exception as e:
        logger.warning("markdown_to_image (m2f) failed: %s", e)
        return None
    finally:
        if temp_dir and os.path.isdir(temp_dir):
            try:
                shutil.rmtree(temp_dir)
            except OSError as e:
                logger.debug("Failed to remove temp dir %s: %s", temp_dir, e)


def _markdown_to_image_wkhtml(
    markdown_text: str,
    structured_payload: Optional[Mapping[str, Any]] = None,
    branding: Optional[ShareImageBranding] = None,
    *, html_document: Optional[str] = None,
) -> Optional[bytes]:
    """Convert Markdown to PNG via imgkit/wkhtmltoimage."""
    try:
        import imgkit
    except ImportError:
        logger.debug("imgkit not installed, markdown_to_image unavailable")
        return None

    try:
        html = html_document or build_share_image_html(
            markdown_text,
            structured_payload=structured_payload,
            branding=branding,
        )
        options = {
            "format": "png",
            "encoding": "UTF-8",
            "width": 1080,
            "disable-smart-width": "",
            "quality": 95,
            "quiet": "",
        }
        if html_document is not None and os.name == "nt":
            # imgkit uses visible subprocesses for discovery and conversion on Windows.
            exe = shutil.which("wkhtmltoimage")
            if not exe:
                return None
            args = [exe, "--format", "png", "--encoding", "UTF-8", "--width", "1080", "--disable-smart-width",
                    "--quality", "95", "--quiet", "--disable-javascript", "--disable-local-file-access", "-", "-"]
            result = subprocess.run(args, input=html.encode("utf-8"), capture_output=True, timeout=60,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            out = result.stdout if result.returncode == 0 else None
        else:
            out = imgkit.from_string(html, False, options=options)
        if out and isinstance(out, bytes) and len(out) > 0:
            return out
        logger.warning("imgkit.from_string returned empty or invalid result")
        return None
    except OSError as e:
        if "wkhtmltoimage" in str(e).lower() or "wkhtmltopdf" in str(e).lower():
            logger.debug("wkhtmltopdf/wkhtmltoimage not found: %s", e)
        else:
            logger.warning("imgkit/wkhtmltoimage error: %s", e)
        return None
    except Exception as e:
        logger.warning("markdown_to_image conversion failed: %s", e)
        return None


def markdown_to_image(
    markdown_text: str,
    max_chars: int = 15000,
    structured_payload: Optional[Mapping[str, Any]] = None,
    *, layout: Optional[str] = None,
) -> Optional[bytes]:
    """
    Convert Markdown to PNG image bytes.

    Engine is read from config.md2img_engine: wkhtmltoimage (default),
    markdown-to-file, or playwright.

    When conversion fails or dependencies unavailable, returns None so caller
    can fall back to text sending.

    Args:
        markdown_text: Raw Markdown content.
        max_chars: Skip conversion and return None if content exceeds this length
            (avoids huge images). Default 15000.
        structured_payload: Optional stock-analysis or market-review JSON. Exact
            structured fields take precedence over Markdown extraction.
        layout: The history endpoint requests either its original poster or a
            full report. Notification callers omit this and use their configured engine.

    Returns:
        PNG bytes, or None if conversion fails or dependencies unavailable.
    """
    if len(markdown_text) > max_chars:
        logger.warning(
            "Markdown content (%d chars) exceeds max_chars (%d), skipping image conversion",
            len(markdown_text),
            max_chars,
        )
        return None

    try:
        from src.config import get_config

        config = get_config()
        engine = getattr(config, "md2img_engine", "wkhtmltoimage")
        branding = _share_image_branding(config)
    except Exception:
        engine = "wkhtmltoimage"
        branding = share_image_branding_from_config(object())

    if layout is not None:
        try:
            document = (build_report_image_html(markdown_text) if layout == "report" else
                        build_share_image_html(markdown_text, structured_payload=structured_payload, branding=branding))
        except Exception as exc:
            logger.warning("History image HTML generation failed (%s)", type(exc).__name__)
            return None
        renderer = {"markdown-to-file": _markdown_to_image_m2f, "playwright": _markdown_to_image_playwright,
                    "wkhtmltoimage": _markdown_to_image_wkhtml}.get(engine)
        # imgkit spawns `where` on Windows even when the executable is missing.
        if renderer and (engine != "wkhtmltoimage" or shutil.which("wkhtmltoimage")):
            rendered = renderer(markdown_text, structured_payload, branding, html_document=document)
            if rendered:
                if len(rendered) >= 24 and int.from_bytes(rendered[20:24], "big") > _IMAGE_MAX_HEIGHT:
                    raise ShareImageTooLarge("Document exceeds single-image dimensions")
                return rendered
        return _render_with_system_browser(document)
    if engine == "markdown-to-file":
        return _markdown_to_image_m2f(markdown_text, structured_payload, branding)
    if engine == "playwright":
        return _markdown_to_image_playwright(markdown_text, structured_payload, branding)
    return _markdown_to_image_wkhtml(markdown_text, structured_payload, branding)
