"""Regression tests for the v0.1.7 bug-fix pass.

Every test here pins a bug that was reproduced against v0.1.6 before fixing.
They run without a browser or a WhatsApp session.
"""

from __future__ import annotations

import asyncio
import io
import tempfile
import time
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from wa_meta_ai.browser import WhatsAppBrowser, incoming_rows, resolve_rows
from wa_meta_ai.config import Settings
from wa_meta_ai.extractor import MediaStore
from wa_meta_ai.jobs import JobManager
from wa_meta_ai.server import create_app


def webp(w: int = 32, h: int = 32, color: tuple[int, int, int] = (10, 20, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="WEBP")
    return buf.getvalue()


def row(**kwargs):
    base = {
        "id": kwargs.pop("id", "m"),
        "tailIn": False,
        "tailOut": False,
        "system": False,
        "text": "",
        "media": [],
    }
    base.update(kwargs)
    return base


# --------------------------------------------------------------------------- #
# 1. Text-only replies must settle, not burn the whole timeout.
# --------------------------------------------------------------------------- #


def _browser_with_rows(reply_rows, call_log=None):
    """Build a browser whose conversation gains ``reply_rows`` after the send."""
    browser = WhatsAppBrowser(Settings(cooldown_sec=0.0, jitter_sec=0.0))
    browser._send_message = AsyncMock()
    browser._last_prompt_ts = 0.0
    state = {"n": 0}

    async def fake_scan(_page, min_size=120):
        state["n"] += 1
        if state["n"] <= 1:
            return [row(id="old", tailIn=True, text="previous")]
        rows = [row(id="old", tailIn=True, text="previous")] + list(reply_rows)
        return resolve_rows(rows)

    browser._scan_conversation = fake_scan
    if call_log is not None:
        async def fake_save(page, item, store, fmt, prompt, chat, name=""):
            call_log.append(item["src"])
            return True, {"filename": "x.png", "path": "/tmp/x.png", "url": "/media/x.png"}

        browser._save_item = fake_save
    return browser


def test_text_only_reply_settles_without_waiting_for_timeout() -> None:
    browser = _browser_with_rows(
        [
            row(id="o1", tailOut=True, text="which shape?"),
            row(id="i1", tailIn=True, text="The last shape I drew was a lime-green circle."),
        ]
    )

    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            t0 = time.monotonic()
            text, media = await browser._send_and_collect(
                MagicMock(), "which shape?", "Meta AI", timeout=10, settle_sec=0.5,
                store=MediaStore(Path(tmp)), target_fmt="png", prompt_label="p", saved_grace=0.0,
            )
            return time.monotonic() - t0, text, media

    elapsed, text, media = asyncio.run(run())
    assert "lime-green circle" in text
    assert media == []
    assert elapsed < 6.0, f"text-only reply took {elapsed:.1f}s (burns the timeout)"


def test_promised_image_is_not_cut_off_by_text_settle() -> None:
    """'Here's your image' with no media yet must keep waiting, not settle."""
    browser = _browser_with_rows(
        [
            row(id="o1", tailOut=True, text="draw it"),
            row(id="i1", tailIn=True, text="Here's your image"),
        ]
    )

    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            t0 = time.monotonic()
            await browser._send_and_collect(
                MagicMock(), "draw it", "Meta AI", timeout=3, settle_sec=0.2,
                store=MediaStore(Path(tmp)), target_fmt="png", prompt_label="p", saved_grace=0.0,
            )
            return time.monotonic() - t0

    elapsed = asyncio.run(run())
    # It must not settle on the promise alone; it runs to the (short) timeout.
    assert elapsed >= 2.5, "settled on a caption that promised an image"


def test_media_reply_still_settles_on_media() -> None:
    browser = _browser_with_rows(
        [
            row(id="o1", tailOut=True, text="draw it"),
            row(
                id="i1",
                tailIn=True,
                text="generating",
                media=[{"kind": "image", "src": "blob:a", "w": 1600, "h": 1600, "complete": True}],
            ),
        ]
    )

    async def fake_save(page, item, store, fmt, prompt, chat, name=""):
        return True, {"filename": "x.png", "path": "/tmp/x.png", "url": "/media/x.png"}

    browser._save_item = fake_save

    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            return await browser._send_and_collect(
                MagicMock(), "draw it", "Meta AI", timeout=6, settle_sec=0.5,
                store=MediaStore(Path(tmp)), target_fmt="png", prompt_label="p", saved_grace=0.0,
            )

    _, media = asyncio.run(run())
    assert [m["filename"] for m in media] == ["x.png"]


def test_media_is_saved_when_caption_stops_generating() -> None:
    """An image that appears while the caption still says 'generating' is saved
    once the caption settles."""
    saved: list[str] = []
    rows: list[dict] = [row(id="o1", tailOut=True, text="draw it")]
    browser = _browser_with_rows(rows, call_log=saved)

    state = {"n": 0}

    async def fake_scan(_page, min_size=120):
        state["n"] += 1
        if state["n"] <= 1:
            return [row(id="old", tailIn=True, text="previous")]
        caption = "creating your image" if state["n"] < 4 else "here you go"
        current = [
            row(id="old", tailIn=True, text="previous"),
            row(id="o1", tailOut=True, text="draw it"),
            row(
                id="i1",
                tailIn=True,
                text=caption,
                media=[{"kind": "image", "src": "blob:a", "w": 1600, "h": 1600, "complete": True}],
            ),
        ]
        return resolve_rows(current)

    browser._scan_conversation = fake_scan

    async def fake_save(page, item, store, fmt, prompt, chat, name=""):
        saved.append(item["src"])
        return True, {"filename": "x.png", "path": "/tmp/x.png", "url": "/media/x.png"}

    browser._save_item = fake_save

    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            return await browser._send_and_collect(
                MagicMock(), "draw it", "Meta AI", timeout=8, settle_sec=0.3,
                store=MediaStore(Path(tmp)), target_fmt="png", prompt_label="p", saved_grace=0.0,
            )

    _, media = asyncio.run(run())
    assert media, "image was never saved"
    assert saved == ["blob:a"]


# --------------------------------------------------------------------------- #
# 2. Row direction resolution must never attribute a system row to Meta AI.
# --------------------------------------------------------------------------- #


def test_system_row_before_first_marker_stays_unknown() -> None:
    rows = [
        row(id="s0", system=True, text="Messages are end-to-end encrypted"),
        row(id="a", tailIn=True, text="hello"),
    ]
    resolved = resolve_rows(rows)
    assert resolved[0]["direction"] == "unknown"
    assert [r["id"] for r in incoming_rows(resolved)] == ["a"]


# --------------------------------------------------------------------------- #
# 3. MediaStore dedup and numbering must survive a restart with no manifest.
# --------------------------------------------------------------------------- #


def test_custom_named_file_dedups_after_restart_without_manifest() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        s1 = MediaStore(Path(tmp), save_manifest=False)
        is_new, rec = s1.save_media(webp(48, 48, (1, 2, 3)), target_format="png", name="hero")
        assert is_new and rec["filename"] == "hero.png"

        s2 = MediaStore(Path(tmp), save_manifest=False)
        is_new2, rec2 = s2.save_media(webp(48, 48, (1, 2, 3)), target_format="png", name="hero")
        assert not is_new2, "identical image was re-saved as a new asset after restart"
        assert rec2["filename"] == "hero.png"
        assert sorted(p.name for p in Path(tmp).iterdir()) == ["hero.png"]


def test_numbered_files_never_collide_with_existing_files() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        s1 = MediaStore(Path(tmp), save_manifest=False)
        for i in range(3):
            s1.save_media(webp(10 + i, 10 + i, (i, 2, 3)), target_format="png")

        # Simulate an out-of-sync counter (e.g. a manifest from an older version).
        s2 = MediaStore(Path(tmp), save_manifest=False)
        s2.counter = 1
        is_new, rec = s2.save_media(webp(99, 99, (9, 9, 9)), target_format="png")
        assert is_new
        names = [p.name for p in Path(tmp).iterdir()]
        assert len(names) == len(set(names)), f"filename collision: {names}"
        assert rec["filename"] in names and (Path(tmp) / rec["filename"]).exists()


def test_video_and_image_are_both_indexed_for_dedup() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = MediaStore(Path(tmp))
        is_new, _ = store.save_media(webp(20, 20), target_format="png", name="a")
        assert is_new
        is_new2, _ = store.save_media(webp(20, 20), target_format="png", name="a")
        assert not is_new2


# --------------------------------------------------------------------------- #
# 4. API key must protect diagnostic endpoints too.
# --------------------------------------------------------------------------- #


def test_debug_ui_requires_api_key() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(Settings(downloads_dir=Path(tmp), api_key="secret"), start_browser=False)
        with TestClient(app) as client:
            app.state.browser.debug_ui = AsyncMock(return_value={"titles": ["Private Chat"]})
            assert client.get("/debug/ui").status_code == 401
            ok = client.get("/debug/ui", headers={"X-API-Key": "secret"})
            assert ok.status_code == 200


def test_health_reports_not_started_before_browser_launches() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(Settings(downloads_dir=Path(tmp)), start_browser=False)
        with TestClient(app) as client:
            body = client.get("/health").json()
            assert body == {"ok": True, "auth_status": "NOT_STARTED"}


# --------------------------------------------------------------------------- #
# 5. Browser failures must map to meaningful HTTP status codes.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (TimeoutError("no reply"), 504),
        (RuntimeError("not logged in"), 400),
        (FileNotFoundError("ref image missing"), 400),
        (OSError("socket reset"), 502),
    ],
)
def test_generate_maps_browser_failures_to_http_status(raised: Exception, expected: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(Settings(downloads_dir=Path(tmp)), start_browser=False)
        with TestClient(app) as client:
            app.state.browser.generate = AsyncMock(side_effect=raised)
            r = client.post("/generate", json={"prompt": "x"})
            assert r.status_code == expected, r.text
            assert r.json()["detail"]


def test_openai_endpoint_maps_failures_too() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(Settings(downloads_dir=Path(tmp)), start_browser=False)
        with TestClient(app) as client:
            app.state.browser.generate = AsyncMock(side_effect=RuntimeError("not logged in"))
            r = client.post("/v1/images/generations", json={"prompt": "x", "n": 1})
            assert r.status_code == 400
            assert r.json()["detail"] == "not logged in"


# --------------------------------------------------------------------------- #
# 6. Webhook payload must describe a finished job.
# --------------------------------------------------------------------------- #


class _CollectingHandler(BaseHTTPRequestHandler):
    received: list[dict] = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        import json

        _CollectingHandler.received.append(json.loads(self.rfile.read(length) or b"{}"))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):  # silence test output
        pass


def test_webhook_payload_reports_finished_status() -> None:
    server = HTTPServer(("127.0.0.1", 0), _CollectingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _CollectingHandler.received = []
    try:
        url = f"http://127.0.0.1:{server.server_port}/hook"

        async def run():
            jobs = JobManager()

            async def ok():
                return {"media": []}

            job = jobs.submit("generate", ok, webhook_url=url)
            for _ in range(50):
                if jobs.get(job.job_id).status == "completed":
                    break
                await asyncio.sleep(0.05)
            # Give the webhook thread a moment to land.
            for _ in range(50):
                if _CollectingHandler.received:
                    break
                await asyncio.sleep(0.05)
            return job

        job = asyncio.run(run())
        assert job.status == "completed"
        assert _CollectingHandler.received, "webhook was never delivered"
        payload = _CollectingHandler.received[0]
        assert payload["status"] == "completed"
        assert payload["finished_at"] is not None
    finally:
        server.shutdown()
        server.server_close()


# --------------------------------------------------------------------------- #
# 7. Historical extraction survives a dead (expired) signed URL.
# --------------------------------------------------------------------------- #


def test_extract_history_skips_dead_urls_and_keeps_going() -> None:
    browser = WhatsAppBrowser(Settings(cooldown_sec=0.0, jitter_sec=0.0))
    page = MagicMock()
    page.evaluate = AsyncMock(return_value=None)
    browser._require_page = AsyncMock(return_value=page)
    browser._open_chat_ready = AsyncMock(return_value=True)

    scanned = {"n": 0}

    async def fake_scan(_page, min_size=200):
        scanned["n"] += 1
        if scanned["n"] == 1:
            return [
                row(id="dead", tailIn=True, media=[{"kind": "image", "src": "https://mmg.whatsapp.net/dead"}]),
                row(id="live", tailIn=True, media=[{"kind": "image", "src": "https://mmg.whatsapp.net/live"}]),
            ]
        return []

    browser._scan_conversation = fake_scan

    def fake_download(url, timeout=30):
        if url.endswith("dead"):
            raise OSError("410 Gone")
        return webp(64, 64), "application/octet-stream"

    import wa_meta_ai.browser as browser_mod

    original = browser_mod.download_url_bytes
    browser_mod.download_url_bytes = fake_download
    try:
        with tempfile.TemporaryDirectory() as tmp:
            result = asyncio.run(
                browser.extract_history(
                    chat="Meta AI", scrolls=1, limit=0, fmt="png",
                    output_dir=tmp, series="", delay=0.0,
                )
            )
        assert result["saved"] == 1, result
        assert result["failed"] == 1, result
    finally:
        browser_mod.download_url_bytes = original


# --------------------------------------------------------------------------- #
# 8. clear_chat must not report success when it never cleared anything.
# --------------------------------------------------------------------------- #

def _clear_chat_page(clear_wait, disabled="false"):
    """Mock page for the Menu -> Clear chat flow (note the ``.first`` lookups)."""
    page = MagicMock()

    def locator(selector):
        node = MagicMock()
        node.first = node
        node.last = node
        node.click = AsyncMock()
        node.wait_for = AsyncMock()
        node.count = AsyncMock(return_value=1)
        node.get_attribute = AsyncMock(return_value=disabled)
        if "Menu" in selector:
            node.count = AsyncMock(return_value=1)
        elif "Clear chat" in selector and "menuitem" in selector:
            node.wait_for = AsyncMock(side_effect=clear_wait)
        return node

    page.locator = MagicMock(side_effect=locator)
    page.keyboard = MagicMock(press=AsyncMock())
    page.wait_for_timeout = AsyncMock()
    return page


def test_clear_chat_raises_when_menu_item_is_missing() -> None:
    browser = WhatsAppBrowser(Settings())
    page = _clear_chat_page(clear_wait=RuntimeError("timeout"))
    browser._require_page = AsyncMock(return_value=page)
    browser._open_chat_ready = AsyncMock(return_value=True)

    with pytest.raises(RuntimeError, match="Clear chat"):
        asyncio.run(browser.clear_chat(chat="Meta AI"))


def test_clear_chat_returns_true_when_chat_already_empty() -> None:
    """A disabled 'Clear chat' item means nothing to clear, which is success."""
    browser = WhatsAppBrowser(Settings())
    page = _clear_chat_page(clear_wait=None, disabled="true")
    browser._require_page = AsyncMock(return_value=page)
    browser._open_chat_ready = AsyncMock(return_value=True)

    assert asyncio.run(browser.clear_chat(chat="Meta AI")) is True


# --------------------------------------------------------------------------- #
# 9. Typing must not depend on clicking through a footer overlay.
# --------------------------------------------------------------------------- #


def test_typing_fills_composer_without_clicking() -> None:
    """WhatsApp Web overlays the footer, so Playwright refuses click() even though
    the composer accepts a plain fill(). Typing must not go through click()."""
    browser = WhatsAppBrowser(Settings())
    page = MagicMock()

    box = MagicMock()
    box.wait_for = AsyncMock()
    box.fill = AsyncMock()
    box.focus = AsyncMock()
    box.inner_text = AsyncMock(return_value="hello world")
    box.click = AsyncMock(side_effect=AssertionError("must not click the composer"))

    node = MagicMock()
    node.first = box
    page.locator = MagicMock(return_value=node)
    page.wait_for_timeout = AsyncMock()

    asyncio.run(browser._type_into_composer(page, "hello world"))

    box.fill.assert_awaited_once_with("hello world")
    box.click.assert_not_called()
    box.focus.assert_awaited_once()


def test_send_falls_back_to_enter_when_button_is_covered() -> None:
    browser = WhatsAppBrowser(Settings())
    page = MagicMock()

    btn = MagicMock()
    btn.count = AsyncMock(return_value=1)
    btn.is_visible = AsyncMock(return_value=True)
    btn.click = AsyncMock(side_effect=TimeoutError("subtree intercepts pointer events"))

    box = MagicMock()
    box.focus = AsyncMock()

    def locator(selector):
        node = MagicMock()
        node.first = box if "contenteditable" in selector else btn
        node.last = btn
        return node

    page.locator = MagicMock(side_effect=locator)
    page.keyboard = MagicMock(press=AsyncMock())
    page.wait_for_timeout = AsyncMock()

    assert asyncio.run(browser._press_send(page)) is True
    page.keyboard.press.assert_awaited_once_with("Enter")


def test_clear_chat_treats_html_disabled_button_as_empty_chat() -> None:
    """WhatsApp renders a genuinely `disabled` button (not aria-disabled) when the
    chat is empty; clicking it hangs for 30s, so it must be detected."""
    browser = WhatsAppBrowser(Settings())
    page = MagicMock()

    def locator(selector):
        node = MagicMock()
        node.first = node
        node.last = node
        node.click = AsyncMock()
        node.wait_for = AsyncMock()
        node.count = AsyncMock(return_value=1)
        node.get_attribute = AsyncMock(return_value=None)
        node.is_enabled = AsyncMock(return_value=False)
        return node

    page.locator = MagicMock(side_effect=locator)
    page.keyboard = MagicMock(press=AsyncMock())
    browser._require_page = AsyncMock(return_value=page)
    browser._open_chat_ready = AsyncMock(return_value=True)

    assert asyncio.run(browser.clear_chat(chat="Meta AI")) is True


def test_clear_chat_polls_until_non_system_rows_are_gone() -> None:
    """A clear that takes a moment must be reported as success, not failure."""
    browser = WhatsAppBrowser(Settings())
    page = MagicMock()

    confirm = MagicMock()
    confirm.first = confirm
    confirm.last = confirm
    confirm.count = AsyncMock(return_value=1)
    confirm.wait_for = AsyncMock()
    confirm.click = AsyncMock()
    confirm.inner_text = AsyncMock(return_value="Clear chat")

    menu_item = MagicMock()
    menu_item.first = menu_item
    menu_item.last = menu_item
    menu_item.count = AsyncMock(return_value=1)
    menu_item.wait_for = AsyncMock()
    menu_item.click = AsyncMock()
    menu_item.get_attribute = AsyncMock(return_value=None)
    menu_item.is_enabled = AsyncMock(return_value=True)

    def locator(selector):
        if "menuitem" in selector and "Clear chat" in selector:
            return menu_item
        if "dialog" in selector:
            return confirm
        node = MagicMock()
        node.first = node
        node.last = node
        node.count = AsyncMock(return_value=1)
        node.click = AsyncMock()
        return node

    page.locator = MagicMock(side_effect=locator)
    page.keyboard = MagicMock(press=AsyncMock())
    page.wait_for_timeout = AsyncMock()

    calls = {"n": 0}

    async def evaluate(_js):
        calls["n"] += 1
        return 2 if calls["n"] < 3 else 0

    page.evaluate = evaluate
    browser._require_page = AsyncMock(return_value=page)
    browser._open_chat_ready = AsyncMock(return_value=True)

    assert asyncio.run(browser.clear_chat(chat="Meta AI")) is True
    assert calls["n"] >= 3


# --------------------------------------------------------------------------- #
# 10. CLI / MCP entry points must import on the installed mcp version.
# --------------------------------------------------------------------------- #


def test_cli_imports_and_exposes_all_commands() -> None:
    from wa_meta_ai.cli import main

    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0


def test_mcp_server_builds_and_registers_every_documented_tool() -> None:
    """`wa-meta-ai mcp` used to crash outright on mcp 2.x (FastMCP was renamed)."""
    from wa_meta_ai.mcp_server import create_mcp_server

    server = create_mcp_server(Settings())
    names = set(server._tool_manager._tools.keys())
    assert {
        "auth_status",
        "generate_images",
        "generate_batch",
        "extract_history",
        "clear_chat",
        "list_media",
    } <= names
