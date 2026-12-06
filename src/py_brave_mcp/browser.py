"""Browser layer: a dedicated Brave browser driven over Playwright.

Ports the ``Brave`` class of brave-mcp/src/browser.mjs. Unlike the Node server
(which attaches to the user's running Brave), this server owns a dedicated Brave
launched lazily on the first call that needs it. There is no gate, no agent mode,
no profile scope and no control page; the debugging port is always ``None``.
"""

import asyncio
import base64
import contextlib
import json
import math
import os
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast
from urllib.parse import urlsplit
from uuid import uuid4
from weakref import WeakKeyDictionary

from playwright._impl.errors import TargetClosedError
from playwright.async_api import (
    BrowserContext,
    CDPSession,
    ConsoleMessage,
    ElementHandle,
    Error,
    Frame,
    Page,
    Playwright,
    Request,
    Response,
    async_playwright,
)

from py_brave_mcp.display import VirtualDisplay
from py_brave_mcp.helpers import (
    embeds_forbidden,
    frame_visible,
    page_controls,
    redact_url,
    strip_icons,
    upload_paths,
    valid_key,
)
from py_brave_mcp.page_scripts import COLLECT, DESCRIBE
from py_brave_mcp.settings import Settings, agent_visible, load_settings

API_VERSION = 1

HIDDEN = "This page is not available to agents (blocked by the user or not an http(s) page)."
CHANGED = "The page changed while it was being read; call brave_tabs and brave_read again."
DEBUG_OFF = "Debug tools are switched off. Only the user can switch them on: py-brave-mcp debug on"

_RING = 300
_REF_TTL_MS = 600000
_REF_CAP = 2000


class BrowserError(Exception):
    """User-facing error raised for every rejected browser operation."""


class _SettlablePage(Protocol):
    """Structural match for the wait methods settle() uses (a real Page or a test fake)."""

    async def wait_for_load_state(self, state: Any, *, timeout: Any = None) -> None: ...  # noqa: ASYNC109
    async def wait_for_timeout(self, timeout: Any) -> None: ...  # noqa: ASYNC109


def profile_directory(headless: bool) -> Path:
    """Directory holding the dedicated Brave profile for the given mode."""
    data_dir = os.environ.get("BRAVE_MCP_DATA_DIR") or str(Path.home() / ".local" / "share" / "py-brave-mcp")
    return Path(data_dir) / ("headless" if headless else "visible") / "profile"


class Brave:
    def __init__(self, *, headless: bool) -> None:
        self.headless = headless
        self.playwright: Playwright | None = None
        self.context: BrowserContext | None = None
        self.display: VirtualDisplay | None = None
        self.launches = 0
        self._first_navigation = False
        self.pages: dict[str, Page] = {}
        self.frames: dict[str, Frame] = {}
        self.refs: dict[str, dict[str, Any]] = {}
        self.opened: set[Page] = set()
        self.logs: WeakKeyDictionary[Page, dict[str, list[dict[str, Any]]]] = WeakKeyDictionary()

    def _profile_directory(self) -> Path:
        return profile_directory(self.headless)

    async def _launch(self) -> BrowserContext:
        if self.context is not None:
            return self.context
        binary = os.environ.get("BRAVE_BIN") or shutil.which("brave-browser")
        if binary is None:
            raise BrowserError("brave-browser not found. Install Brave for Linux: https://brave.com/linux/")
        # A previous instance may have ended (the user closed the window); tear it down.
        playwright, self.playwright = self.playwright, None
        if playwright is not None:
            await playwright.stop()
        display, self.display = self.display, None
        if display is not None:
            await display.stop()
        profile = self._profile_directory()
        profile.mkdir(parents=True, mode=0o700, exist_ok=True)
        env = None
        args = ["--no-first-run", "--no-default-browser-check"]
        if self.headless:
            self.display = VirtualDisplay()
            display_name = await self.display.start()
            xauthority = cast(str, self.display.xauthority)
            env = cast(
                dict[str, str | float | bool],
                {**os.environ, "DISPLAY": display_name, "XAUTHORITY": xauthority},
            )
            args.append("--window-size=1920,1080")
        self.playwright = await async_playwright().start()
        context = await self.playwright.chromium.launch_persistent_context(
            profile,
            executable_path=binary,
            headless=False,
            ignore_default_args=["--enable-automation"],
            no_viewport=True,
            args=args,
            env=env,
        )
        self.context = context
        context.on("close", self._on_context_close)
        context.on("page", self._watch)
        for page in context.pages:
            self._watch(page)
        self.launches += 1
        self._first_navigation = True
        return context

    def _on_context_close(self, _context: BrowserContext) -> None:
        self.context = None

    def _watch(self, page: Page) -> None:
        if page in self.logs:
            return
        log: dict[str, list[dict[str, Any]]] = {"console": [], "network": []}
        self.logs[page] = log

        def push(list_: list[dict[str, Any]], entry: dict[str, Any]) -> None:
            list_.append({"at": datetime.now(UTC).isoformat(), **entry})
            if len(list_) > _RING:
                del list_[0]

        def on_console(message: ConsoleMessage) -> None:
            push(log["console"], {"type": message.type, "text": message.text[:2000]})

        def on_pageerror(error: Error) -> None:
            push(log["console"], {"type": "pageerror", "text": error.message[:2000]})

        def on_response(response: Response) -> None:
            request = response.request
            push(
                log["network"],
                {
                    "method": request.method,
                    "url": redact_url(request.url),
                    "status": response.status,
                    "type": request.resource_type,
                },
            )

        def on_requestfailed(request: Request) -> None:
            push(
                log["network"],
                {
                    "method": request.method,
                    "url": redact_url(request.url),
                    "failed": request.failure or "failed",
                    "type": request.resource_type,
                },
            )

        page.on("console", on_console)
        page.on("pageerror", on_pageerror)
        page.on("response", on_response)
        page.on("requestfailed", on_requestfailed)

    async def close(self) -> None:
        context, self.context = self.context, None
        if context is not None:
            with contextlib.suppress(Exception):
                await context.close()
        playwright, self.playwright = self.playwright, None
        if playwright is not None:
            await playwright.stop()
        display, self.display = self.display, None
        if display is not None:
            await display.stop()

    def _visible(self, url: str, settings: Settings) -> bool:
        return agent_visible(url, settings.blocked, None)

    @staticmethod
    def _now_ms() -> int:
        return time.time_ns() // 1_000_000

    def _id(self, mapping: dict[str, Any], obj: Any, prefix: str) -> str:
        for key, item in mapping.items():
            if item is obj:
                return key
        key = f"{prefix}-{uuid4().hex[:12]}"
        mapping[key] = obj
        return key

    async def tabs(self) -> list[dict[str, str]]:
        context = await self._launch()
        settings = load_settings()
        found = [page for page in context.pages if agent_visible(page.url, settings.blocked, None)]
        for tab_id, page in list(self.pages.items()):
            if page.is_closed():
                del self.pages[tab_id]
        result: list[dict[str, str]] = []
        for page in found:
            result.append(
                {
                    "tabId": self._id(self.pages, page, "tab"),
                    "title": await page.title(),
                    "url": page.url,
                }
            )
        return result

    async def page(self, tab_id: str) -> Page:
        await self.tabs()
        page = self.pages.get(tab_id)
        if page is None or page.is_closed():
            raise BrowserError("Tab no longer available; call brave_tabs again.")
        return page

    async def frame(self, tab_id: str, frame_id: str | None) -> tuple[Page, Frame, Settings]:
        page = await self.page(tab_id)
        settings = load_settings()
        frame = self.frames.get(frame_id) if frame_id else page.main_frame
        if frame is None or frame not in page.frames:
            raise BrowserError("Frame does not belong to this tab or was reloaded.")
        if not frame_visible(frame, settings.blocked, None):
            raise BrowserError(HIDDEN)
        return page, frame, settings

    def unchanged(self, page: Page, frame: Frame, settings: Settings) -> bool:
        return (
            not page.is_closed()
            and frame in page.frames
            and frame_visible(frame, settings.blocked, None)
            and self._visible(page.url, settings)
        )

    async def read(self, args: dict[str, Any]) -> dict[str, Any]:
        tab_id: str = args["tabId"]
        frame_id: str | None = args.get("frameId")
        max_chars: int = args.get("maxChars", 6000)
        char_offset: int = args.get("charOffset", 0)
        control_offset: int = args.get("controlOffset", 0)
        max_controls: int = args.get("maxControls", 200)
        control_filter: str | None = args.get("controlFilter")
        page, frame, settings = await self.frame(tab_id, frame_id)
        try:
            result = await frame.evaluate_handle(COLLECT)
        except Exception:
            raise BrowserError(CHANGED) from None
        controls: list[dict[str, Any]] = []
        try:
            try:
                extracted = await result.evaluate("r => ({href: r.href, text: r.text, items: r.items})")
            except Exception:
                raise BrowserError(CHANGED) from None
            href: str = extracted["href"]
            raw: str = extracted["text"]
            items: list[dict[str, Any]] = extracted["items"]
            if not self._visible(href, settings):
                raise BrowserError(CHANGED)
            full = strip_icons(raw)
            text = full[char_offset : char_offset + max_chars]
            next_char_offset = char_offset + len(text) if char_offset + len(text) < len(full) else None
            chosen, controls_total, next_control_offset = page_controls(
                [{"index": index, **item} for index, item in enumerate(items)],
                control_offset=control_offset,
                max_controls=max_controls,
                control_filter=control_filter,
            )
            elements_handle = await result.get_property("elements")
            handles = await elements_handle.get_properties()
            chosen_indices = {str(item["index"]) for item in chosen}
            for key, handle in handles.items():
                if key not in chosen_indices:
                    await handle.dispose()
            for chosen_item in chosen:
                element = handles[str(chosen_item["index"])].as_element()
                if element is None:
                    raise BrowserError(CHANGED)
                item = {key: value for key, value in chosen_item.items() if key != "index"}
                controls.append({"element": element, "item": item})
            if not self.unchanged(page, frame, settings):
                raise BrowserError(CHANGED)
            frames = [
                {
                    "frameId": self._id(self.frames, f, "frame"),
                    "url": f.url,
                    "main": f is page.main_frame,
                }
                for f in page.frames
                if frame_visible(f, settings.blocked, None)
            ]
            listed: list[dict[str, Any]] = []
            for control in controls:
                ref = f"ref-{uuid4()}"
                self.refs[ref] = {
                    "element": control["element"],
                    "tabId": tab_id,
                    "frame": frame,
                    "description": control["item"],
                    "created": self._now_ms(),
                }
                listed.append({"ref": ref, **control["item"]})
            controls.clear()
            now = self._now_ms()
            for ref, item in list(self.refs.items()):
                if now - item["created"] > _REF_TTL_MS or len(self.refs) > _REF_CAP:
                    del self.refs[ref]
                    with contextlib.suppress(Exception):
                        await item["element"].dispose()
            return {
                "tabId": tab_id,
                "frameId": self._id(self.frames, frame, "frame"),
                "url": href,
                "charOffset": char_offset,
                "charsTotal": len(full),
                "nextCharOffset": next_char_offset,
                "text": text,
                "controlOffset": control_offset,
                "controlsTotal": controls_total,
                "nextControlOffset": next_control_offset,
                "controls": listed,
                "frames": frames,
            }
        finally:
            for control in controls:
                with contextlib.suppress(Exception):
                    await control["element"].dispose()
            with contextlib.suppress(Exception):
                await result.dispose()

    async def settle(self, page: _SettlablePage, ms: int = 0) -> None:
        if not ms:
            return
        until = time.monotonic() * 1000 + ms
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("domcontentloaded", timeout=ms)
        left = until - time.monotonic() * 1000
        if left > 0:
            with contextlib.suppress(Exception):
                await page.wait_for_timeout(left)

    async def _capture(self, session: CDPSession, width: int | None) -> str:
        metrics = await session.send("Page.getLayoutMetrics")
        view = metrics["cssVisualViewport"]
        content_size = metrics["contentSize"]
        css_content_size = metrics["cssContentSize"]
        css_width = css_content_size.get("width") or 0
        device_scale = content_size["width"] / css_width if css_width else 1
        if not device_scale:
            device_scale = 1
        client_width = int(view["clientWidth"])
        client_height = int(view["clientHeight"])
        scale = (width / client_width if width else 1) / device_scale
        clip = {
            "x": view["pageX"],
            "y": view["pageY"],
            "width": client_width,
            "height": client_height,
            "scale": scale,
        }
        if width:
            result = await session.send("Page.captureScreenshot", {"format": "jpeg", "quality": 85, "clip": clip})
        else:
            result = await session.send("Page.captureScreenshot", {"format": "png", "clip": clip})
        return cast(str, result["data"])

    async def _capture_timed(self, session: CDPSession, width: int | None) -> str:
        try:
            return await asyncio.wait_for(self._capture(session, width), timeout=8)
        except TimeoutError:
            raise BrowserError("Screenshot timed out.") from None
        finally:
            with contextlib.suppress(Exception):
                await session.detach()

    async def shot(self, page: Page, width: int | None) -> dict[str, Any]:
        settings = load_settings()
        if embeds_forbidden(page, settings.blocked, None):
            raise BrowserError("This page embeds a site blocked for agents; screenshots are disabled on it.")
        session = await page.context.new_cdp_session(page)
        data = await self._capture_timed(session, width)
        if page.is_closed() or not self._visible(page.url, settings) or embeds_forbidden(page, settings.blocked, None):
            raise BrowserError(CHANGED)
        return {"buffer": base64.b64decode(data), "mimeType": "image/jpeg" if width else "image/png"}

    async def element(self, tab_id: str, ref: str, upload: bool = False) -> ElementHandle:
        await self.page(tab_id)
        item = self.refs.get(ref)
        if item is None or item["tabId"] != tab_id or self._now_ms() - item["created"] > _REF_TTL_MS:
            raise BrowserError("Stale reference or reference from another tab; call brave_read again.")
        frame = cast(Frame, item["frame"])
        element = cast(ElementHandle, item["element"])
        if frame not in frame.page.frames or (
            not await element.is_visible() and not (upload and item["description"].get("type") == "file")
        ):
            raise BrowserError("Element is no longer visible.")
        settings = load_settings()
        if not frame_visible(frame, settings.blocked, None):
            raise BrowserError(HIDDEN)
        current = await element.evaluate(DESCRIBE)
        if current["tag"] != item["description"]["tag"] or current["label"] != item["description"]["label"]:
            raise BrowserError("Element has changed; call brave_read again.")
        return element

    async def viewport(self, page: Page) -> dict[str, int]:
        session = await page.context.new_cdp_session(page)
        try:
            metrics = await session.send("Page.getLayoutMetrics")
            v = metrics["cssVisualViewport"]
            return {"width": int(v["clientWidth"]), "height": int(v["clientHeight"])}
        finally:
            with contextlib.suppress(Exception):
                await session.detach()

    async def point(self, tab_id: str, args: dict[str, Any]) -> dict[str, Any]:
        page = await self.page(tab_id)
        ref = args.get("ref")
        if ref:
            element = await self.element(tab_id, ref)
            with contextlib.suppress(Exception):
                await element.scroll_into_view_if_needed(timeout=5000)
            box = await element.bounding_box()
            if box is None:
                raise BrowserError("Element has no visible area.")
            return {
                "page": page,
                "element": element,
                "x": box["x"] + box["width"] / 2,
                "y": box["y"] + box["height"] / 2,
            }
        x = args.get("x")
        y = args.get("y")
        if not (isinstance(x, (int, float)) and isinstance(y, (int, float)) and math.isfinite(x) and math.isfinite(y)):
            raise BrowserError("Give either ref or both x and y.")
        settings = load_settings()
        if embeds_forbidden(page, settings.blocked, None):
            raise BrowserError(
                "This page embeds a site blocked for agents; use element references instead of coordinates."
            )
        view = await self.viewport(page)
        screenshot_width = args.get("screenshotWidth")
        factor = view["width"] / screenshot_width if screenshot_width else 1
        px = x * factor
        py = y * factor
        if px < 0 or py < 0 or px > view["width"] or py > view["height"]:
            raise BrowserError(
                f"Point outside the visible area ({view['width']}×{view['height']} CSS pixels)."  # noqa: RUF001
            )
        return {"page": page, "x": px, "y": py}

    async def debug_on(self) -> None:
        if not load_settings().debug:
            raise BrowserError(DEBUG_OFF)

    async def _describe(self, element: ElementHandle) -> dict[str, Any] | None:
        try:
            return cast(dict[str, Any], await element.evaluate(DESCRIBE))
        except Exception:
            return None

    @staticmethod
    def _http_url(url: str) -> str:
        try:
            parts = urlsplit(url)
        except ValueError:
            parts = None
        if parts is None or parts.scheme.lower() not in ("http", "https") or parts.username or parts.password:
            raise BrowserError("Only HTTP(S) URLs without embedded credentials.")
        return parts.geturl()

    async def call(self, method: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if method == "status":
            try:
                settings = load_settings()
                debug = settings.debug
            except Exception:
                debug = False
            return {
                "connected": self.context is not None,
                "launches": self.launches,
                "daemonPid": os.getpid(),
                "apiVersion": API_VERSION,
                "mode": "headless" if self.headless else "visible",
                "display": self.display.display if self.display is not None else None,
                "debugTools": debug,
            }
        if method == "tabs":
            return await self.tabs()
        if method == "read":
            return await self.read(args)
        if method == "click" and not args.get("ref"):
            tab_id = args["tabId"]
            target = await self.point(tab_id, args)
            await target["page"].mouse.click(
                target["x"],
                target["y"],
                button=args.get("button") or "left",
                click_count=args.get("clickCount") or 1,
            )
            await self.settle(target["page"], args.get("wait") or 0)
            return {"clicked": True, "x": math.floor(target["x"] + 0.5), "y": math.floor(target["y"] + 0.5)}
        if method == "click":
            tab_id = args["tabId"]
            element = await self.element(tab_id, args["ref"])
            page = await self.page(tab_id)
            before = await element.evaluate(DESCRIBE)
            if "checked" in before:
                settings = load_settings()
                force = not embeds_forbidden(page, settings.blocked, None)
                try:
                    await element.click(timeout=2000)
                except Exception:
                    await element.click(force=force, timeout=6000)
                await self.settle(page, args.get("wait") or 300)
                after = await self._describe(element)
                if after is not None and after.get("checked") == before.get("checked"):
                    holder = (
                        await element.evaluate_handle("e => e.labels?.[0] || e.closest('label') || e.parentElement")
                    ).as_element()
                    if holder is not None:
                        await holder.click(force=force, timeout=6000)
                        await self.settle(page, args.get("wait") or 300)
                    after = await self._describe(element)
                    if holder is not None:
                        with contextlib.suppress(Exception):
                            await holder.dispose()
                result: dict[str, Any] = {"clicked": True}
                if after is not None and "checked" in after:
                    result["checked"] = after["checked"]
                return result
            await element.click(
                timeout=8000,
                button=args.get("button") or "left",
                click_count=args.get("clickCount") or 1,
            )
            await self.settle(page, args.get("wait") or 0)
            return {"clicked": True}
        if method == "hover":
            tab_id = args["tabId"]
            target = await self.point(tab_id, args)
            if "element" in target:
                await target["element"].hover(timeout=8000)
            else:
                await target["page"].mouse.move(target["x"], target["y"])
            await self.settle(target["page"], args.get("wait") or 300)
            return {"hovered": True}
        if method == "drag":
            tab_id = args["tabId"]
            from_target = await self.point(
                tab_id,
                {
                    "ref": args.get("fromRef"),
                    "x": args.get("fromX"),
                    "y": args.get("fromY"),
                    "screenshotWidth": args.get("screenshotWidth"),
                },
            )
            to_target = await self.point(
                tab_id,
                {
                    "ref": args.get("toRef"),
                    "x": args.get("toX"),
                    "y": args.get("toY"),
                    "screenshotWidth": args.get("screenshotWidth"),
                },
            )
            mouse = from_target["page"].mouse
            await mouse.move(from_target["x"], from_target["y"])
            await mouse.down()
            await mouse.move(to_target["x"], to_target["y"], steps=15)
            await mouse.up()
            await self.settle(from_target["page"], args.get("wait") or 300)
            return {"dragged": True}
        if method == "key":
            keys = args.get("keys") or []
            text = args.get("text")
            if not keys and not text:
                raise BrowserError("Give keys or text.")
            for key in keys:
                if not valid_key(key):
                    raise BrowserError(
                        f'Unknown key "{str(key)[:40]}". Examples: Enter, Tab, ArrowDown, Control+a, Meta+k.'
                    )
            tab_id = args["tabId"]
            page = await self.page(tab_id)
            if args.get("ref"):
                await (await self.element(tab_id, args["ref"])).focus()
            if text:
                await page.keyboard.type(text)
            for key in keys:
                await page.keyboard.press(key)
            await self.settle(page, args.get("wait") or 0)
            return {"pressed": len(keys), "typed": len(text or "")}
        if method in ("console", "network"):
            await self.debug_on()
            tab_id = args["tabId"]
            page = await self.page(tab_id)
            log = self.logs.get(page)
            entries = log[method] if log else []
            filter_ = args.get("filter")
            needle = filter_.lower() if filter_ else None
            matching: list[dict[str, Any]] = []
            for entry in entries:
                if args.get("onlyErrors"):
                    if method == "console":
                        if entry.get("type") not in ("error", "pageerror"):
                            continue
                    elif not (entry.get("failed") or entry.get("status", 0) >= 400):
                        continue
                if needle is not None and needle not in json.dumps(entry).lower():
                    continue
                matching.append(entry)
            return {
                "tabId": tab_id,
                "total": len(matching),
                "entries": matching[-(args.get("limit") or 50) :],
                "note": "Recorded since the server attached to this tab; reload the page to capture its start.",
            }
        if method == "eval":
            await self.debug_on()
            tab_id = args["tabId"]
            page, frame, settings = await self.frame(tab_id, args.get("frameId"))
            try:
                value = await asyncio.wait_for(frame.evaluate(args["expression"]), timeout=10)
            except TimeoutError:
                raise BrowserError("Evaluation timed out after 10 seconds.") from None
            if not self.unchanged(page, frame, settings):
                raise BrowserError(CHANGED)
            try:
                text = json.dumps(value)
            except (TypeError, ValueError):
                text = str(value)
            return {
                "result": text[:12000] if len(text) > 12000 else text,
                "truncated": len(text) > 12000,
            }
        if method == "fill":
            await (await self.element(args["tabId"], args["ref"])).fill(args["text"], timeout=8000)
            return {"filled": True}
        if method == "upload":
            element = await self.element(args["tabId"], args["ref"], True)
            if not await element.evaluate("e => e.matches('input[type=file]')"):
                raise BrowserError("Reference is not a file upload field.")
            await element.set_input_files(upload_paths(args["files"]), timeout=10000)
            return {"uploaded": len(args["files"])}
        if method == "screenshot":
            page = await self.page(args["tabId"])
            shot = await self.shot(page, args.get("width"))
            try:
                view = await self.viewport(page)
            except Exception:
                view = None
            result = {
                "image": base64.b64encode(shot["buffer"]).decode("ascii"),
                "mimeType": shot["mimeType"],
            }
            if view is not None:
                result["viewport"] = view
                result["imageWidth"] = args.get("width") or view["width"]
            return result
        if method in ("navigate", "open"):
            href = self._http_url(args["url"])
            settings = load_settings()
            if not agent_visible(href, settings.blocked, None):
                raise BrowserError(HIDDEN)
            context = await self._launch()
            failed: BaseException | None = None
            if method == "open":
                page = await context.new_page()
                self.opened.add(page)
                first = self._first_navigation
                self._first_navigation = False
                try:
                    await page.goto(href, wait_until="domcontentloaded", timeout=15000)
                except TargetClosedError as error:
                    if first:
                        self.opened.discard(page)
                        page = await context.new_page()
                        self.opened.add(page)
                        try:
                            await page.goto(href, wait_until="domcontentloaded", timeout=15000)
                        except Exception as retry_error:
                            failed = retry_error
                    else:
                        failed = error
                except Exception as error:
                    failed = error
            else:
                page = await self.page(args["tabId"])
                try:
                    await page.goto(href, wait_until="domcontentloaded", timeout=15000)
                except Exception as error:
                    failed = error
            if failed is None:
                await self.settle(page, args.get("wait") or 0)
            if failed is not None or not self._visible(page.url, settings):
                if method == "open":
                    self.opened.discard(page)
                    with contextlib.suppress(Exception):
                        await page.close()
                if failed is not None:
                    raise failed
                raise BrowserError(HIDDEN)
            return {"tabId": self._id(self.pages, page, "tab"), "url": page.url}
        if method == "close":
            page = await self.page(args["tabId"])
            if page not in self.opened:
                raise BrowserError("Only tabs opened with brave_open can be closed.")
            await page.close()
            self.opened.discard(page)
            for tab_id, candidate in list(self.pages.items()):
                if candidate is page:
                    del self.pages[tab_id]
            return {"closed": True}
        raise BrowserError("Unknown browser function.")
