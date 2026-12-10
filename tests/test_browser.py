"""One browser smoke test of the management page (run with ``pytest -m browser``).

Needs Playwright and a browser: ``uv run playwright install chromium``. A locally
installed Chrome or Edge is used if Playwright's own Chromium is missing. Skipped
when no browser can be started.
"""

from __future__ import annotations

import time
from dataclasses import replace

import pytest
from conftest import run_server

from theater import manage, sources
from theater.player import Player
from theater.sources import MediaInfo
from theater.web import create_app

sync_api = pytest.importorskip("playwright.sync_api")
pytestmark = pytest.mark.browser


@pytest.fixture
def server(settings, monkeypatch):
    monkeypatch.setattr(sources, "probe_media", lambda s, p: MediaInfo(True, True))
    monkeypatch.setattr(manage, "LOGIN_DELAY", 0)
    settings = replace(settings, admin_password="pw")
    (settings.content_dir / "shows").mkdir()
    (settings.content_dir / "shows" / "clip.mp4").write_bytes(b"x")
    player = Player(settings)  # not started: items stay queued
    with run_server(create_app(player, settings)) as url:
        yield url


@pytest.fixture
def browser():
    with sync_api.sync_playwright() as p:
        browser = None
        for options in ({}, {"channel": "chrome"}, {"channel": "msedge"}):
            try:
                browser = p.chromium.launch(**options)
                break
            except sync_api.Error:
                continue
        if browser is None:
            pytest.skip("no browser available (uv run playwright install chromium)")
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    # A phone-sized screen.
    context = browser.new_context(viewport={"width": 390, "height": 800})
    yield context.new_page()


@pytest.fixture
def phone(browser):
    """Open a page like a phone: touch, mobile emulation, the given size."""

    def make(width=390, height=844):
        context = browser.new_context(
            viewport={"width": width, "height": height},
            has_touch=True,
            is_mobile=True,
            device_scale_factor=2,
        )
        return context.new_page()

    return make


def test_manage_page_end_to_end(server, page):
    page.goto(server + "/manage")
    page.fill("#password", "wrong")
    page.click("button[type=submit]")
    page.wait_for_selector("#error:not(:empty)")

    page.fill("#password", "pw")
    page.click("button[type=submit]")
    page.wait_for_selector("#queue")
    assert "The queue is empty" in page.inner_text("#queue")

    page.click("[data-tab=files]")
    page.click("text=shows >> .. >> text=Open")
    page.click("#files li:has-text('clip.mp4') button")
    page.fill("#start", "0:30")
    page.click("#add-go")
    page.wait_for_selector("#queue li:has-text('clip')")
    assert "skip ahead" in page.inner_text("#queue")

    page.click("#queue li:has-text('clip') button")
    page.wait_for_selector("#history li:has-text('clip')")
    assert "skipped" in page.inner_text("#history")

    # The public viewer needs no password and exposes no management links.
    page.goto(server + "/")
    assert page.locator("video").count() == 1
    page.goto(server + "/manage")
    page.click("#logout")
    page.wait_for_selector("#password")


def login(page, server, tab="settings"):
    page.goto(server + "/manage")
    page.fill("#password", "pw")
    page.click("button[type=submit]")
    if tab == "queue":
        page.wait_for_selector("#queue")
        return
    page.click("[data-page=settings]")
    page.wait_for_selector("#settings-form")
    page.wait_for_function("document.getElementById('s-width').value !== ''")


def test_video_settings_form(server, page):
    login(page, server)
    save = page.locator("#settings-save")
    assert save.is_disabled()  # nothing is dirty

    # a quick setup on a default install saves all seven overrides
    page.click("[data-quick=low]")
    assert save.is_enabled()
    save.click()
    page.wait_for_selector("#m-width:has-text('overridden')")
    assert page.input_value("#s-width") == "854" and page.input_value("#s-preset") == "ultrafast"
    page.reload()
    page.wait_for_function("document.getElementById('s-width').value === '854'")
    assert (
        page.input_value("#s-crf") == "26" and page.input_value("#s-max_download_height") == "480"
    )
    assert save.is_disabled()

    # an invalid number blocks Save with an inline message
    page.fill("#s-width", "854.5")
    assert save.is_disabled() and "whole number" in page.inner_text("#settings-note")
    page.fill("#s-width", "1280")
    assert save.is_enabled()

    # a 400 keeps every edit and shows the error
    page.fill("#s-maxrate", "9000k")
    save.click()
    page.wait_for_selector("#settings-note:has-text('Buffer Size')")
    assert page.input_value("#s-width") == "1280" and page.input_value("#s-maxrate") == "9000k"

    # Use Default on one of the bitrate pair stages both; typing in either unstages both
    page.click("[data-default=maxrate]")
    assert "will use default" in page.inner_text("#m-maxrate")
    assert "will use default" in page.inner_text("#m-bufsize")
    page.fill("#s-bufsize", "9000k")
    assert "will use default" not in page.inner_text("#m-maxrate")
    assert "will use default" not in page.inner_text("#m-bufsize")

    # Reset To Defaults returns the form to the defaults
    page.click("#settings-reset")
    page.wait_for_function("document.getElementById('s-preset').value === 'veryfast'")
    assert page.input_value("#s-preset") == "veryfast" and page.input_value("#s-maxrate") == "3500k"
    assert "overridden" not in page.inner_text("#m-width")


def test_history_shows_what_an_item_was_encoded_with(server, page):
    item = {
        "qid": 7, "type": "file", "name": "movie", "filters": [], "state": "done", "error": None,
        "queued": 0, "started": 1, "download_height": None,
        "encoded_with": {"box": "1280x720", "preset": "veryfast", "crf": 21,
                         "maxrate": "3500k", "bufsize": "7000k"},
    }  # fmt: skip
    page.route(
        "**/manage/api/queue",
        lambda route: route.fulfill(
            json={"queue": [], "current": None, "history": [item]},
        ),
    )
    login(page, server, tab="queue")
    page.wait_for_selector("#history li:has-text('fits 1280x720')")
    assert "3500k / 7000k" in page.inner_text("#history")


def test_signed_out_keeps_edits_and_stops_polling(server, page):
    login(page, server)
    page.fill("#s-width", "854")
    queue_calls = []
    page.on(
        "request", lambda r: queue_calls.append(r.url) if r.url.endswith("/api/queue") else None
    )
    other = page.context.browser.new_context()
    second = other.new_page()
    login(second, server)
    second.click("#logout")  # rotates the key: this page's cookie is now dead
    page.wait_for_selector("#settings-note:has-text('Signed out')")
    assert page.input_value("#s-width") == "854"  # no reload, edit kept
    seen = len(queue_calls)
    time.sleep(4)  # longer than one 3 s poll
    assert len(queue_calls) == seen
    other.close()


def test_settings_tab_is_hidden_on_the_queue_page_on_wide_screens(server, page):
    page.set_viewport_size({"width": 1200, "height": 900})
    login(page, server, tab="queue")
    assert page.locator("#video").is_hidden()
    page.click("[data-page=settings]")
    assert page.locator("#video").is_visible() and page.locator("#playing").is_hidden()


def test_viewer_has_no_seek_bar(server, page):
    page.goto(server + "/")
    assert page.locator("video[controls]").count() == 0
    assert page.locator("#mute").count() == 1 and page.locator("#fullscreen").count() == 1
    page.evaluate("document.getElementById('video').dispatchEvent(new Event('pause'))")  # no crash


def box(page, selector):
    return page.locator(selector).bounding_box()


def panel_height_css(page):
    return page.evaluate(
        "(() => { const d = document.createElement('div');"
        "d.style.height = 'max(33svh, 200px)'; document.body.append(d);"
        "const h = d.getBoundingClientRect().height; d.remove(); return h; })()"
    )


def add_next_titles(page, count=30):
    page.evaluate(
        "n => document.getElementById('next').append(...Array.from({length: n}, () => "
        "Object.assign(document.createElement('li'), {textContent: 'a long upcoming title'})))",
        count,
    )
    page.evaluate("document.getElementById('next').hidden = false")


def test_desktop_panel_is_a_column_and_the_video_never_resizes(server, browser):
    page = browser.new_page(viewport={"width": 1200, "height": 800})
    page.goto(server + "/")
    page.wait_for_selector("#panel")
    video = box(page, "video")
    assert video["height"] == 800 and video["width"] == 1200 - 320
    assert box(page, "#panel")["width"] == 320 and box(page, "#panel")["height"] == 800
    add_next_titles(page)
    assert box(page, "video") == video
    assert box(page, "#panel")["height"] == 800
    assert page.locator("#tabs .tab:visible").count() == 2 and page.locator("#caption").is_hidden()
    page.evaluate("document.getElementById('now').textContent = 'Now Playing: ' + 'x'.repeat(500)")
    assert box(page, "video") == video and box(page, "#now")["height"] <= 32


def test_desktop_collapse_widens_the_video_and_survives_reload(server, browser):
    page = browser.new_page(viewport={"width": 1200, "height": 800})
    page.goto(server + "/")
    page.click("#panel-hide")
    assert page.locator("#panel").is_hidden()
    assert box(page, "video")["width"] == 1200
    assert page.locator("#caption").is_visible()
    page.reload()
    assert box(page, "video")["width"] == 1200
    page.hover(".stage")
    page.click("#panel-open")
    assert box(page, "video")["width"] == 1200 - 320
    page.reload()
    assert box(page, "video")["width"] == 1200 - 320


@pytest.mark.parametrize("size", [(390, 844), (360, 740), (800, 600)])
def test_phone_panel_has_a_fixed_height(server, phone, size):
    page = phone(*size)
    page.goto(server + "/")
    page.wait_for_selector("#panel")
    height = panel_height_css(page)
    assert abs(box(page, "#panel")["height"] - height) < 1
    video = box(page, "video")
    assert abs(video["height"] - (size[1] - height)) < 1 and video["width"] == size[0]
    add_next_titles(page)
    assert box(page, "video") == video
    assert abs(box(page, "#panel")["height"] - height) < 1
    assert box(page, "#now")["height"] == 24 and box(page, "#tabs")["height"] == 44
    assert page.evaluate("document.documentElement.scrollWidth") <= size[0]
    assert page.evaluate("document.documentElement.scrollHeight") <= size[1]


def test_phone_collapse_grows_the_video_by_a_fixed_amount(server, phone):
    page = phone(390, 844)
    page.goto(server + "/")
    open_video = box(page, "video")["height"]
    height = panel_height_css(page)
    page.tap("#panel-hide")
    assert abs(box(page, "#panel")["height"] - 68) < 1
    assert abs(box(page, "video")["height"] - (open_video + height - 68)) < 1
    assert page.locator("#caption").is_hidden() and page.locator("#panel-open").is_hidden()
    page.reload()
    assert abs(box(page, "#panel")["height"] - 68) < 1
    page.tap("#panel-hide")
    assert abs(box(page, "video")["height"] - open_video) < 1


@pytest.mark.parametrize("size", [(844, 390), (932, 430)])
def test_landscape_phone_uses_a_narrow_column(server, phone, size):
    page = phone(*size)
    page.goto(server + "/")
    page.wait_for_selector("#panel")
    assert box(page, "#panel")["width"] == 260 and box(page, "#panel")["height"] == size[1]
    video = box(page, "video")
    assert video["height"] == size[1] and video["width"] == size[0] - 260
    add_next_titles(page)
    assert box(page, "video") == video
    assert page.evaluate("document.documentElement.scrollWidth") <= size[0]
    page.tap("#panel-hide")
    assert box(page, "video")["width"] == size[0]


def test_touch_targets_and_tap_reveals_the_controls(server, phone):
    page = phone(844, 390)
    page.goto(server + "/")
    page.tap("#panel-hide")  # collapsed: the Panel button exists but is hidden until a tap
    assert page.evaluate("getComputedStyle(document.getElementById('bar')).opacity") == "0"
    page.tap(".stage", position={"x": 300, "y": 200})
    page.wait_for_function("getComputedStyle(document.getElementById('bar')).opacity === '1'")
    for selector in ("#mute", "#fullscreen", "#panel-open"):
        target = box(page, selector)
        assert target["width"] >= 44 and target["height"] >= 44, selector
    page.tap("#panel-open")
    assert page.locator("#panel").is_visible()


def test_no_horizontal_scroll_at_360(server, phone):
    page = phone(360, 740)
    page.goto(server + "/")
    add_next_titles(page, 5)
    page.evaluate("document.getElementById('next').firstChild.textContent = 'W'.repeat(400)")
    assert page.evaluate("document.documentElement.scrollWidth") <= 360
    assert page.evaluate("document.getElementById('panes').scrollWidth") <= 360


def test_admin_chat_tab_lists_mutes_and_clears(chat_server, browser):
    url, app, room = chat_server
    page = browser.new_context(viewport={"width": 390, "height": 800}).new_page()
    room.post_threadsafe("Ann", "<img src=x onerror=alert(1)>", cid="client-0001", addr="1.2.3.4")
    room.post_threadsafe("Bob", "second", cid="client-0002", addr="1.2.3.4")
    page.goto(url + "/manage")
    page.fill("#password", "pw")
    page.click("button[type=submit]")
    page.click("[data-page=chat]")
    page.wait_for_selector("#chat-log li:has-text('second')")
    text = page.inner_text("#chat-log")
    assert "<img src=x onerror=alert(1)>" in text and "1.2.3.4" in text
    assert page.locator("#chat-log img").count() == 0
    assert "2 people share this address" in page.inner_text("#chat-log li:first-child button")
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    for button in page.locator("#chat-log button, #chat-clear").all():
        box_ = button.bounding_box()
        assert box_["width"] >= 44 and box_["height"] >= 44
    page.click("#chat-log li:first-child button")
    page.wait_for_selector("#chat-log:has-text('muted for')")
    assert room.muted_for("1.2.3.4") > 0
    page.click("#chat-clear")
    page.wait_for_selector("#chat-log .empty")
    assert room.recent() == []


# ------------------------------------------------------------------------- chat UI


def viewer(browser, url, width=1200, height=800, *, mobile=False, name=None, init=None):
    """A fresh browser context (own client id) on the viewer page; joins with ``name``."""
    context = browser.new_context(
        viewport={"width": width, "height": height},
        has_touch=mobile,
        is_mobile=mobile,
        device_scale_factor=2 if mobile else 1,
    )
    if init:
        context.add_init_script(init)
    page = context.new_page()
    page.goto(url + "/")
    if name:
        join(page, name)
    return page


def join(page, name):
    page.wait_for_selector("#name-form:not([hidden])")
    page.fill("#name-input", name)
    page.click("#name-form button")
    page.wait_for_selector("#chat-form:not([hidden])")


def say_in(page, text):
    page.fill("#chat-text", text)
    page.click("#chat-send")
    page.wait_for_function("document.getElementById('chat-text').value === ''")


def lines(page):
    return page.locator("#log .line").all_inner_texts()


def cid_of(page):
    return page.evaluate("localStorage.getItem('theater.cid')")


def on_loop(app_room, fn):
    app_room.loop.call_soon_threadsafe(fn)


def test_two_viewers_chat_in_order_and_reload_restores_history(chat_server, browser):
    url, app, room = chat_server
    a = viewer(browser, url, name="Ann")
    b = viewer(browser, url, name="Bob")
    say_in(a, "<img src=x onerror=alert(1)>")
    b.wait_for_selector("#log .line")
    say_in(b, "second")
    a.wait_for_function("document.querySelectorAll('#log .line').length === 2")
    assert lines(a) == ["Ann <img src=x onerror=alert(1)>", "Bob second"]
    assert lines(b) == lines(a)
    assert a.locator("#log img").count() == 0
    assert a.locator("#log .line.mine").count() == 1 and b.locator("#log .line.mine").count() == 1
    assert "mine" in a.locator("#log .line").first.get_attribute("class")
    a.reload()
    a.wait_for_function("document.querySelectorAll('#log .line').length === 2")
    assert lines(a) == lines(b)
    assert a.locator("#log .line.mine").count() == 1  # own message recognised after a reload
    assert a.locator("#chat-form").is_visible()  # the name was remembered


def test_name_form_is_prefilled_and_can_be_changed(chat_server, browser):
    url, app, room = chat_server
    page = viewer(browser, url)
    page.wait_for_selector("#name-form:not([hidden])")
    assert page.input_value("#name-input").startswith("Guest ")
    page.click("#name-form button")  # accept the default with one click
    page.wait_for_selector("#chat-form:not([hidden])")
    page.click("#change-name")
    page.fill("#name-input", "Zed")
    page.press("#name-input", "Enter")
    say_in(page, "hi")
    page.wait_for_selector("#log .line")
    assert lines(page) == ["Zed hi"]


def test_send_is_blocked_while_empty_and_errors_show(chat_server, browser):
    url, app, room = chat_server
    page = viewer(browser, url, name="Ann")
    assert page.locator("#chat-send").is_disabled()
    page.fill("#chat-text", "   ")
    assert page.locator("#chat-send").is_disabled()
    page.route(
        "**/api/chat", lambda r: r.fulfill(status=429, json={"error": "You are sending too fast"})
    )
    page.fill("#chat-text", "x")
    page.click("#chat-send")
    page.wait_for_selector("#chat-error:has-text('too fast')")
    assert page.input_value("#chat-text") == "x"  # the text is kept


def test_video_height_never_changes_with_messages_desktop(chat_server, browser):
    url, app, room = chat_server
    page = viewer(browser, url, name="Ann")
    video = box(page, "video")
    panel = box(page, "#panel")
    page.evaluate("window.__n = 0")
    room.post_threadsafe("Bob", "one")
    page.wait_for_selector("#log .line")
    assert box(page, "video") == video
    for i in range(50):
        room.post_threadsafe("Bob", f"message {i} " + "W" * 280 if i == 49 else f"message {i}")
    page.wait_for_function("document.getElementById('log').lastChild.textContent.includes('49')")
    add_next_titles(page)
    assert box(page, "video") == video and box(page, "#panel") == panel
    assert page.evaluate("document.documentElement.scrollWidth") <= 1200


@pytest.mark.parametrize("size", [(390, 844), (844, 390), (932, 430), (800, 600), (360, 740)])
def test_phone_chat_fits_and_keyboard_does_not_move_the_video(chat_server, browser, size):
    url, app, room = chat_server
    page = viewer(browser, url, *size, mobile=True, name="Ann")
    video = box(page, "video")
    room.post_threadsafe("Bob", "x" * 300)  # no spaces: must wrap inside the column
    for i in range(30):
        room.post_threadsafe("Bob", f"hello {i}")
    page.wait_for_function("document.querySelectorAll('#log .line').length === 31")
    assert box(page, "video") == video
    assert page.evaluate("document.documentElement.scrollWidth") <= size[0]
    assert page.evaluate(
        "document.getElementById('log').scrollWidth <= document.getElementById('log').clientWidth"
    )
    page.tap("#chat-text")  # focusing the input must not move or resize the video
    page.wait_for_function("document.activeElement.id === 'chat-text'")
    assert box(page, "video") == video
    assert (
        page.evaluate("parseFloat(getComputedStyle(document.getElementById('chat-text')).fontSize)")
        >= 16
    )
    for selector in ("#chat-text", "#chat-send", "#change-name", "#panel-hide"):
        target = box(page, selector)
        assert target["width"] >= 44 and target["height"] >= 44, selector
    for tab in page.locator("#tabs .tab:visible").all():
        target = tab.bounding_box()
        assert target["width"] >= 44 and target["height"] >= 44
    # the log is at the bottom and sticks there
    assert page.evaluate(
        "(() => { const l = document.getElementById('log'); "
        "return l.scrollHeight - l.scrollTop - l.clientHeight < 12; })()"
    )


def test_name_form_on_a_phone_has_a_large_font_and_targets(chat_server, browser):
    url, app, room = chat_server
    page = viewer(browser, url, 360, 740, mobile=True)
    page.wait_for_selector("#name-form:not([hidden])")
    size = page.evaluate(
        "parseFloat(getComputedStyle(document.getElementById('name-input')).fontSize)"
    )
    assert size >= 16
    for selector in ("#name-input", "#name-form button"):
        target = box(page, selector)
        assert target["width"] >= 44 and target["height"] >= 44
    assert page.evaluate("document.documentElement.scrollWidth") <= 360


def test_log_sticks_to_the_bottom_unless_the_user_scrolled_up(chat_server, browser):
    url, app, room = chat_server
    page = viewer(browser, url, name="Ann")
    for i in range(60):
        room.post_threadsafe("Bob", f"m{i}")
    page.wait_for_function("document.querySelectorAll('#log .line').length === 60")
    page.evaluate("document.getElementById('log').scrollTop = 0")
    room.post_threadsafe("Bob", "later")
    page.wait_for_function("document.querySelectorAll('#log .line').length === 61")
    assert page.evaluate("document.getElementById('log').scrollTop") == 0
    page.evaluate("document.getElementById('log').scrollTop = 1e6")
    room.post_threadsafe("Bob", "bottom")
    page.wait_for_function(
        "document.getElementById('log').lastChild.textContent.includes('bottom')"
    )
    assert page.evaluate(
        "(() => { const l = document.getElementById('log'); "
        "return l.scrollHeight - l.scrollTop - l.clientHeight < 12; })()"
    )


def test_collapsed_chat_shows_bubbles_and_counts_unread(chat_server, browser):
    url, app, room = chat_server
    room.post_threadsafe("Old", "history")
    page = viewer(browser, url, name="Ann")
    page.wait_for_selector("#log .line")
    room.post_threadsafe("Bob", "while open")  # open: no bubble, nothing unread
    page.wait_for_function("document.querySelectorAll('#log .line').length === 2")
    assert page.locator(".bubble").count() == 0
    page.click("#panel-hide")
    assert box(page, "video")["width"] == 1200
    room.post_threadsafe("Bob", "hello there")
    page.wait_for_selector(".bubble")
    assert "Bob" in page.inner_text(".bubble") and "hello there" in page.inner_text(".bubble")
    assert (
        page.evaluate("getComputedStyle(document.querySelector('.bubble')).pointerEvents") == "none"
    )
    room.post_threadsafe("Ann", "mine", cid=cid_of(page))  # own message: no bubble, no unread
    room.post_threadsafe("Bob", "two")
    room.post_threadsafe("Bob", "three")
    room.post_threadsafe("Bob", "four")
    page.wait_for_function("document.querySelectorAll('#log .line').length === 7")
    assert page.locator(".bubble").count() <= 3
    page.hover(".stage")
    assert page.inner_text("#panel-open") == "Chat4"  # four from others, none own
    page.wait_for_selector(".bubble", state="detached", timeout=15000)
    page.click("#panel-open")
    assert page.locator("#panel-open .badge").is_hidden()
    assert page.locator("#log .line.mine").count() == 1


def test_collapsed_page_with_history_has_no_bubbles_or_unread(chat_server, browser):
    url, app, room = chat_server
    for i in range(5):
        room.post_threadsafe("Bob", f"old {i}")
    page = viewer(
        browser,
        url,
        init="if (!localStorage.getItem('theater.panel')) "
        "localStorage.setItem('theater.panel', 'closed')",
    )
    page.wait_for_function("document.querySelectorAll('#log .line').length === 5")
    page.wait_for_timeout(300)
    assert page.locator(".bubble").count() == 0
    assert page.locator(".badge:visible").count() == 0
    assert page.locator("#panel").is_hidden()  # the collapsed choice survived


def test_phone_bubbles_and_unread_while_the_up_next_tab_is_showing(chat_server, browser):
    url, app, room = chat_server
    page = viewer(browser, url, 390, 844, mobile=True, name="Ann")
    page.tap("#tabs [data-pane=next]")
    assert page.locator("#pane-chat").is_hidden() and page.locator("#pane-next").is_visible()
    room.post_threadsafe("Bob", "psst")
    page.wait_for_selector(".bubble")
    assert page.inner_text("#tabs [data-pane=chat]") == "Chat1"
    page.tap("#tabs [data-pane=chat]")
    page.wait_for_selector("#tabs [data-pane=chat] .badge", state="hidden")
    room.post_threadsafe("Bob", "open now")
    page.wait_for_function("document.querySelectorAll('#log .line').length === 2")
    assert page.locator(".bubble").count() <= 1  # the old one only, none for the open chat
    assert page.locator(".bubble:has-text('open now')").count() == 0


def test_phone_collapsed_shows_unread_on_the_tab(chat_server, browser):
    url, app, room = chat_server
    page = viewer(browser, url, 844, 390, mobile=True, name="Ann")
    page.tap("#panel-hide")
    room.post_threadsafe("Bob", "hey")
    page.wait_for_selector(".bubble")
    page.tap(".stage", position={"x": 300, "y": 200})
    assert "1" in page.inner_text("#panel-open")


def test_bubbles_show_in_fullscreen(chat_server, browser):
    url, app, room = chat_server
    page = viewer(browser, url, name="Ann")
    page.evaluate(
        "Object.defineProperty(document, 'fullscreenElement', "
        "{get: () => document.querySelector('.stage'), configurable: true})"
    )
    room.post_threadsafe("Bob", "in fullscreen")
    page.wait_for_selector(".stage .bubble")  # the layer is inside the fullscreen element


def test_closed_stream_is_reopened_with_last_and_a_reset_empties_the_log(chat_server, browser):
    url, app, room = chat_server
    page = viewer(browser, url, name="Ann")
    for text in ("a", "b", "c"):
        room.post_threadsafe("Bob", text)
    page.wait_for_function("document.querySelectorAll('#log .line').length === 3")
    seen = []
    state = {"fail": True}

    def stream(route):
        seen.append(route.request.url)
        if state["fail"]:
            state["fail"] = False
            route.fulfill(status=503, body="down")  # EventSource gives up for good
        else:
            route.continue_()

    page.route("**/api/chat/stream*", stream)

    def restart():
        room.epoch = "deadbeef"  # as if the server had restarted
        room.ring.popleft()
        for sub in list(room.subs):
            room._end(sub)

    on_loop(room, restart)
    page.wait_for_function("document.querySelectorAll('#log .line').length === 2", timeout=20000)
    assert lines(page) == ["Bob b", "Bob c"]  # a reset emptied the log, then the history came
    assert len(seen) >= 2 and "last=" in seen[-1]
    assert room.stream_count() == 1


def test_stream_is_closed_while_the_tab_is_hidden_and_reopened(chat_server, browser):
    url, app, room = chat_server
    page = viewer(browser, url, name="Ann", init="window.CHAT_HIDE_MS = 300")
    page.wait_for_function("document.querySelectorAll('#log .line').length === 0")
    deadline = time.time() + 5
    while room.stream_count() != 1 and time.time() < deadline:
        time.sleep(0.05)
    assert room.stream_count() == 1

    def fake(hidden):
        page.evaluate(
            "h => { Object.defineProperty(document, 'hidden', {get: () => h, configurable: true});"
            "Object.defineProperty(document, 'visibilityState', "
            "{get: () => h ? 'hidden' : 'visible', configurable: true});"
            "document.dispatchEvent(new Event('visibilitychange')); }",
            hidden,
        )

    fake(True)
    deadline = time.time() + 5
    while room.stream_count() != 0 and time.time() < deadline:
        time.sleep(0.05)
    assert room.stream_count() == 0
    room.post_threadsafe("Bob", "while hidden")
    fake(False)
    page.wait_for_selector("#log .line")  # reopened with ?last= and caught up
    assert room.stream_count() == 1


# ------------------------------------------------------------------- mobile polish pass

SMALL = """() => [...document.querySelectorAll(
  'button, input:not([type=checkbox]):not([type=radio]), select, summary, a[href]')]
  .filter(e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden'; })
  .map(e => { const r = e.getBoundingClientRect();
    return {id: e.id || e.textContent.trim().slice(0, 20) || e.tagName, w: r.width, h: r.height,
            font: parseFloat(getComputedStyle(e).fontSize), tag: e.tagName}; })
  .filter(x => x.w < 44 || x.h < 44 || (['INPUT', 'SELECT'].includes(x.tag) && x.font < 16))"""


def manage_login(page, server):
    page.goto(server + "/manage")
    page.fill("#password", "pw")
    page.click("button[type=submit]")
    page.wait_for_selector("#pages")


@pytest.mark.parametrize("size", [(390, 844), (844, 390), (360, 740)])
def test_manage_controls_are_touch_sized_on_every_page(chat_server, phone, size):
    url, app, room = chat_server
    room.post_threadsafe("Ann", "hello", cid="client-0001", addr="1.2.3.4")
    page = phone(*size)
    page.goto(url + "/manage")
    assert not [x for x in page.evaluate(SMALL) if x["h"] < 44 or x["w"] < 44 or x["font"] < 16]
    manage_login(page, url)
    problems = {}
    for name in ("queue", "settings", "chat"):
        page.click(f"[data-page={name}]")
        for tab in ("url", "search", "files") if name == "queue" else (None,):
            if tab:
                page.click(f"[data-tab={tab}]")
            page.wait_for_timeout(150)
            bad = page.evaluate(SMALL)
            if bad:
                problems[f"{name}/{tab}"] = bad
            assert page.evaluate("document.documentElement.scrollWidth") <= size[0]
    assert not problems, problems


def test_manage_queue_and_file_buttons_are_touch_sized(server, phone):
    page = phone(390, 844)
    manage_login(page, server)
    page.route("**/manage/api/enqueue", lambda route: route.fulfill(json={"name": "a"}))
    page.fill("#url", "https://example.com/a.mp4")
    page.click("#url-form button")
    page.click("#add-go")
    page.wait_for_selector("#add-dialog", state="hidden")
    page.click("[data-tab=files]")
    page.wait_for_selector("#files li button")
    assert page.evaluate(SMALL) == []


@pytest.mark.parametrize("size", [(390, 844), (844, 390), (360, 740)])
def test_add_dialog_fits_phones_and_add_stays_reachable(server, phone, size):
    page = phone(*size)
    manage_login(page, server)
    page.fill("#url", "https://example.com/" + "long" * 40 + ".mp4")
    page.click("#url-form button")
    page.wait_for_selector("#add-dialog[open]")
    assert page.evaluate("document.documentElement.scrollWidth") <= size[0]
    box = page.locator("#add-dialog").bounding_box()
    assert box["width"] <= min(0.92 * size[0], 480) + 1 and box["height"] <= size[1]
    bad = [
        x
        for x in page.evaluate(SMALL)
        if x["id"]
        in ("start", "text1", "text2", "gain", "volume", "add-go", "add-cancel", "add-reset")
    ]
    assert bad == [], bad
    what = page.locator("#add-what").evaluate("e => e.scrollWidth > e.clientWidth")
    assert what  # one line with an ellipsis, not wrapped
    page.locator("#add-go").scroll_into_view_if_needed()
    go = page.locator("#add-go").bounding_box()
    assert go["y"] >= 0 and go["y"] + go["height"] <= size[1]


@pytest.mark.parametrize("size", [(390, 844), (1280, 800)])
def test_add_dialog_sends_options_remembers_and_resets(server, phone, size):
    page = phone(*size)
    manage_login(page, server)
    page.click("[data-tab=search]")
    page.click("[data-tab=url]")
    bodies = []
    page.on(
        "request",
        lambda r: bodies.append(r.post_data_json) if r.url.endswith("/api/enqueue") else None,
    )
    page.route(
        "**/manage/api/enqueue", lambda route: route.fulfill(json={"name": "a.mp4"})
    )  # no real yt-dlp
    assert page.locator("#options").count() == 0
    page.fill("#url", "https://example.com/a.mp4")
    page.click("#url-form button")
    page.wait_for_selector("#add-dialog[open]")
    assert "a.mp4" in page.inner_text("#add-what")
    assert page.locator("#add-used").is_hidden()
    assert page.input_value("#volume") == "-10"
    page.fill("#start", "0:30")
    page.fill("#text1", "Hello")
    page.click("#add-go")
    page.wait_for_selector("#add-dialog", state="hidden")
    assert bodies[0]["options"] == {"start": "0:30", "overlay": {"text1": "Hello", "text2": ""}}
    assert page.input_value("#url") == ""
    page.wait_for_function("document.getElementById('message').textContent === 'Added: a.mp4'")

    page.fill("#url", "https://example.com/b.mp4")
    page.press("#url", "Enter")
    page.wait_for_selector("#add-dialog[open]")
    assert page.input_value("#start") == "0:30" and page.input_value("#text1") == "Hello"
    assert page.locator("#add-used").is_visible()

    page.keyboard.press("Escape")
    page.wait_for_selector("#add-dialog", state="hidden")
    assert len(bodies) == 1

    page.press("#url", "Enter")
    page.wait_for_selector("#add-dialog[open]")
    page.click("#add-reset")
    assert page.input_value("#start") == "" and page.input_value("#text1") == ""
    assert page.input_value("#volume") == "-10" and page.locator("#add-used").is_hidden()
    page.click("#add-cancel")
    page.wait_for_selector("#add-dialog", state="hidden")
    page.press("#url", "Enter")
    page.wait_for_selector("#add-dialog[open]")
    assert page.input_value("#start") == "" and page.locator("#add-used").is_hidden()
    assert len(bodies) == 1


def test_add_dialog_keeps_open_and_shows_the_error(server, phone):
    page = phone(390, 844)
    manage_login(page, server)
    page.route(
        "**/manage/api/enqueue",
        lambda route: route.fulfill(status=400, json={"error": "Bad start time"}),
    )
    page.fill("#url", "https://example.com/a.mp4")
    page.click("#url-form button")
    page.fill("#start", "xx")
    page.click("#add-go")
    page.wait_for_selector("#add-error:not([hidden])")
    assert "Bad start time" in page.inner_text("#add-error")
    assert page.locator("#add-dialog").evaluate("d => d.open")
    assert not page.locator("#add-go").is_disabled()
    assert page.input_value("#url") != ""


@pytest.mark.parametrize("size", [(390, 844), (844, 390)])
def test_viewer_phone_controls_slider_and_safe_area(server, phone, size):
    page = phone(*size)
    page.goto(server + "/")
    assert "viewport-fit=cover" in page.get_attribute("meta[name=viewport]", "content")
    assert "interactive-widget=resizes-visual" in page.get_attribute(
        "meta[name=viewport]", "content"
    )
    page.tap(".stage", position={"x": 100, "y": 100})
    page.wait_for_function("getComputedStyle(document.getElementById('bar')).opacity === '1'")
    # The slider is hidden on touch screens; Mute and Fullscreen stay and are big enough.
    assert page.evaluate("getComputedStyle(document.getElementById('volume')).display") == "none"
    for selector in ("#mute", "#fullscreen"):
        target = box(page, selector)
        assert target["width"] >= 44 and target["height"] >= 44, selector
    bad = page.evaluate(SMALL)
    assert bad == [], bad
    assert page.evaluate("document.documentElement.scrollWidth") <= size[0]


def test_viewer_fullscreen_falls_back_to_webkit_enter_fullscreen(server, phone):
    page = phone(390, 844)
    page.goto(server + "/")
    page.evaluate(
        "window.__calls = []; const v = document.getElementById('video');"
        "const stage = document.querySelector('.stage'); stage.requestFullscreen = undefined;"
        "stage.webkitRequestFullscreen = undefined;"
        "v.webkitEnterFullscreen = () => window.__calls.push('native');"
    )
    page.tap(".stage", position={"x": 100, "y": 100})
    page.tap("#fullscreen")
    calls = page.evaluate("window.__calls")
    assert calls and set(calls) == {"native"}
    # A refusing API does not throw out of the handler.
    page.evaluate(
        "void (document.querySelector('.stage').requestFullscreen = () => Promise.reject(1))"
    )
    page.tap("#fullscreen")


def test_bubbles_do_not_animate_with_reduced_motion(server, browser):
    context = browser.new_context(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
    page = context.new_page()
    page.goto(server + "/")
    name = page.evaluate(
        "(() => { const b = document.createElement('div'); b.className = 'bubble';"
        "document.body.append(b); return getComputedStyle(b).animationName; })()"
    )
    assert name == "none"


@pytest.mark.parametrize("size", [(390, 844), (1280, 800)])
def test_status_message_is_visible_when_scrolled_down(server, phone, size):
    page = phone(*size)
    manage_login(page, server)
    page.click("[data-tab=files]")
    page.click("text=shows >> .. >> text=Open")
    page.wait_for_selector("#files li:has-text('clip.mp4') button")
    page.evaluate(
        "document.body.insertAdjacentHTML('beforeend', '<div style=\"height:3000px\"></div>')"
    )
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    assert page.evaluate("window.scrollY") > 500
    page.locator("#files li:has-text('clip.mp4') button").evaluate("b => b.click()")
    page.locator("#add-go").evaluate("b => b.click()")
    page.wait_for_function("document.getElementById('message').textContent.startsWith('Added')")
    box = page.locator("#message").bounding_box()
    assert box["x"] >= 0 and box["y"] >= 0
    assert box["x"] + box["width"] <= size[0] and box["y"] + box["height"] <= size[1]
    assert box["width"] <= 520
    assert "Added" in page.inner_text("#message")
    assert page.evaluate("document.documentElement.scrollWidth") <= size[0]


@pytest.mark.parametrize(
    "size,mobile", [((1280, 720), False), ((390, 844), True), ((844, 390), True)]
)
def test_tabs_show_one_pane_and_count_unread_on_the_chat_tab(chat_server, browser, size, mobile):
    url, app, room = chat_server
    page = viewer(browser, url, *size, mobile=mobile, name="Ann")
    tap = page.tap if mobile else page.click
    now = box(page, "#now")["height"]
    page.evaluate("document.getElementById('now').textContent = 'Now Playing: ' + 'x'.repeat(500)")
    assert box(page, "#now")["height"] == now and now <= 32
    assert page.evaluate("document.documentElement.scrollWidth") <= size[0]
    for tab in page.locator("#tabs .tab").all():
        assert tab.bounding_box()["height"] >= 44
    assert page.locator("#pane-chat").is_visible() and page.locator("#pane-next").is_hidden()
    tap("#tabs [data-pane=next]")
    assert page.locator("#pane-next").is_visible() and page.locator("#pane-chat").is_hidden()
    room.post_threadsafe("Bob", "psst")
    page.wait_for_function(
        "document.querySelector('#tabs [data-pane=chat] .badge').textContent === '1'"
    )
    assert page.locator("#tabs [data-pane=chat] .badge").is_visible()
    tap("#tabs [data-pane=chat]")
    page.wait_for_selector("#tabs [data-pane=chat] .badge", state="hidden")
    assert page.locator("#pane-chat").is_visible() and page.locator("#pane-next").is_hidden()
    assert page.evaluate("document.documentElement.scrollWidth") <= size[0]


@pytest.mark.parametrize("size", [(390, 844), (1280, 800)])
def test_manage_search_shows_progress_and_sends_one_request(server, phone, size):
    page = phone(*size)
    manage_login(page, server)
    page.click("[data-tab=search]")
    held = []
    page.route("**/manage/api/search*", lambda route: held.append(route))
    page.fill("#query", "cats")
    button = page.locator("#search-form button")
    width = button.bounding_box()["width"]
    for _ in range(3):
        button.dispatch_event("click")  # same tick: the in-flight flag, not `disabled`, guards
    for _ in range(4):
        page.press("#query", "Enter")
    page.evaluate("document.getElementById('search-form').requestSubmit()")
    page.wait_for_timeout(300)
    assert len(held) == 1
    assert "Searching..." in page.inner_text("#results")
    assert button.is_disabled()
    assert button.get_attribute("aria-busy") == "true"
    assert button.inner_text() == "Searching..."
    assert button.bounding_box()["width"] >= width - 1
    held[0].fulfill(
        json={"results": [{"title": "Cat", "url": "https://y.test/c", "channel": "C"}]},
    )
    page.wait_for_selector("#results li:has-text('Cat')")
    assert "Searching..." not in page.inner_text("#results")
    assert not button.is_disabled()
    assert button.get_attribute("aria-busy") is None
    assert button.inner_text() == "Search"
    assert len(held) == 1

    # A new search replaces the results at once; a failure is shown in the results area.
    page.click("#search-form button")
    page.wait_for_function("document.getElementById('results').innerText.includes('Searching...')")
    held[1].fulfill(
        status=429, json={"error": "A search is already running, try again in a moment"}
    )
    page.wait_for_selector("#results .error")
    assert "already running" in page.inner_text("#results")
    assert not button.is_disabled()
    held.clear()
    page.click("#search-form button")
    page.wait_for_timeout(300)
    assert len(held) == 1
    held[0].fulfill(json={"results": []})
    page.wait_for_selector("#results:has-text('No results')")


def test_manage_triple_click_on_skip_sends_one_request(server, phone):
    page = phone(390, 844)
    manage_login(page, server)
    page.click("[data-tab=files]")
    page.click("text=shows >> .. >> text=Open")
    for _ in range(2):
        page.click("#files li:has-text('clip.mp4') button")
        page.click("#add-go")
        page.wait_for_selector("#add-dialog", state="hidden")
    page.wait_for_selector("#queue li button")
    held = []
    page.route("**/manage/api/skip", lambda route: held.append(route))
    skip = page.locator("#queue li button").first
    for _ in range(3):
        skip.dispatch_event("click")
    page.wait_for_timeout(500)
    assert len(held) == 1
    assert skip.is_disabled()
    held[0].fulfill(json={"ok": True})
    page.wait_for_function("!document.querySelector('#queue [aria-busy]')")


# ---- theme: OLED black with colour accents (docs: the card "Retheme viewer and /manage")

COLORS = r"""(sel) => {
  const parse = (c) => c.match(/[\d.]+/g).map(Number);
  const el = document.querySelector(sel);
  const fg = parse(getComputedStyle(el).color);
  let bg = [0, 0, 0], node = el;
  for (; node; node = node.parentElement) {
    const c = parse(getComputedStyle(node).backgroundColor);
    if (c.length < 4 || c[3] > 0.99) { bg = c.slice(0, 3); break; }
  }
  return { fg: fg.slice(0, 3), bg };
}"""
THEME_SIZES = [(1280, 720, False), (390, 844, True), (844, 390, True)]


def luminance(rgb):
    def f(v):
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = (f(v) for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_of(page, selector):
    c = page.evaluate(COLORS, selector)
    a, b = sorted((luminance(c["fg"]), luminance(c["bg"])), reverse=True)
    return (a + 0.05) / (b + 0.05)


def name_color(page, selector):
    return page.evaluate("(s) => getComputedStyle(document.querySelector(s)).color", selector)


@pytest.mark.parametrize("width,height,mobile", THEME_SIZES)
def test_viewer_theme_is_black_with_readable_accents(chat_server, browser, width, height, mobile):
    url, app, room = chat_server
    page = viewer(browser, url, width, height, mobile=mobile, name="Zed")
    page.wait_for_selector("#chat-form:not([hidden])")
    names = ["Ann", "Bob", "Cy", "Dee", "Eve", "Flo", "Gus", "Hal", "Ivy", "Jo", "Kit", "Lee"]
    for n in names + ["Ann"]:
        room.post_threadsafe(n, "hi")
    say_in(page, "mine")
    page.wait_for_function(f"document.querySelectorAll('#log .line').length === {len(names) + 2}")
    assert page.evaluate("getComputedStyle(document.body).backgroundColor") == "rgb(0, 0, 0)"
    assert page.evaluate("document.documentElement.scrollWidth") <= width
    assert page.get_attribute("meta[name=theme-color]", "content") == "#000000"
    assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "dark"
    assert contrast_of(page, "#now") >= 4.5
    assert contrast_of(page, "#tabs .tab[aria-selected=false]") >= 4.5  # muted text
    assert contrast_of(page, "#chat-send") >= 4.5 or page.locator("#chat-send").is_disabled()
    assert contrast_of(page, "#chat-text") >= 4.5
    # name colours: deterministic per name, bright on the panel, own name is the primary colour
    seen = {}
    for i, line in enumerate(page.locator("#log .line").all()):
        who = line.locator(".name")
        text = who.inner_text()
        if text == "Zed":
            continue
        sel = f"#log .line:nth-child({i + 1}) .name"
        assert contrast_of(page, sel) >= 4.5
        seen.setdefault(text, set()).add(name_color(page, sel))
    assert all(len(v) == 1 for v in seen.values())  # same name, same colour (Ann twice)
    assert len({next(iter(v)) for v in seen.values()}) >= 4  # and the hues actually vary
    mine = name_color(page, "#log .line.mine .name")
    primary = page.evaluate(
        "(() => { const d = document.createElement('i'); d.style.color = 'var(--primary)';"
        " document.body.append(d); const c = getComputedStyle(d).color; d.remove(); return c; })()"
    )
    assert mine == primary == "rgb(124, 140, 255)"
    # primary button text, unread badge, error text
    page.fill("#chat-text", "x")
    assert contrast_of(page, "#chat-send") >= 4.5
    page.route("**/api/chat", lambda r: r.fulfill(status=429, json={"error": "Too fast"}))
    page.click("#chat-send")
    page.wait_for_selector("#chat-error:not([hidden])")
    assert contrast_of(page, "#chat-error") >= 4.5
    page.click("[data-pane=next]")
    room.post_threadsafe("Bob", "unread")
    page.wait_for_selector("#tabs .badge:not([hidden])")
    assert contrast_of(page, "#tabs .badge") >= 4.5


def test_bubbles_are_dark_pills_with_a_coloured_border(chat_server, browser):
    url, app, room = chat_server
    page = viewer(browser, url, 1280, 720, name="Ann")
    page.click("#panel-hide")
    room.post_threadsafe("Bob", "hello")
    page.wait_for_selector(".bubble")
    style = page.evaluate(
        "(() => { const s = getComputedStyle(document.querySelector('.bubble'));"
        " return [s.borderTopWidth, s.borderTopColor, s.backgroundColor]; })()"
    )
    assert style[0] == "1px" and style[1] == "rgb(124, 140, 255)"
    assert style[2] == "rgba(0, 0, 0, 0.72)"
    assert contrast_of(page, ".bubble b") >= 4.5


@pytest.mark.parametrize("width,height,mobile", THEME_SIZES)
def test_manage_theme_is_black_with_readable_accents(chat_server, browser, width, height, mobile):
    url, app, room = chat_server
    for n in ("Ann", "Bob", "Ann"):
        room.post_threadsafe(n, "hello", cid="client-0001", addr="1.2.3.4")
    context = browser.new_context(
        viewport={"width": width, "height": height}, has_touch=mobile, is_mobile=mobile
    )
    page = context.new_page()
    page.goto(url + "/manage")
    assert contrast_of(page, "#error") >= 4.5 or page.inner_text("#error") == ""
    assert contrast_of(page, "#form button") >= 4.5  # sign-in button
    manage_login(page, url)
    assert page.evaluate("getComputedStyle(document.body).backgroundColor") == "rgb(0, 0, 0)"
    assert page.get_attribute("meta[name=theme-color]", "content") == "#000000"
    assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "dark"
    page.evaluate(
        "document.getElementById('page-queue').insertAdjacentHTML('beforeend',"
        "'<p class=error id=probe-error>bad</p><p class=meta id=probe-meta>muted</p>')"
    )
    assert contrast_of(page, "body") >= 4.5
    assert contrast_of(page, "#probe-meta") >= 4.5
    assert contrast_of(page, "#probe-error") >= 4.5
    assert contrast_of(page, "#pages button.active") >= 4.5  # selected pill
    assert contrast_of(page, "#pages button:not(.active)") >= 4.5
    assert contrast_of(page, "#url-form button") >= 4.5  # primary button
    assert page.evaluate("document.documentElement.scrollWidth") <= width
    page.click("[data-page=settings]")
    assert contrast_of(page, "#s-width") >= 4.5
    assert page.evaluate("document.documentElement.scrollWidth") <= width
    page.click("[data-page=chat]")
    page.wait_for_selector("#chat-log .who")
    colors = {}
    for i, who in enumerate(page.locator("#chat-log .who").all()):
        sel = f"#chat-log li:nth-child({i + 1}) .who"
        assert contrast_of(page, sel) >= 4.5
        colors.setdefault(who.inner_text(), set()).add(name_color(page, sel))
    assert all(len(v) == 1 for v in colors.values()) and len(colors) == 2
    assert contrast_of(page, "#chat-clear") >= 4.5
    page.evaluate("document.getElementById('message').hidden = false")
    page.evaluate("document.getElementById('message').textContent = 'Saved'")
    assert contrast_of(page, "#message") >= 4.5
    assert page.evaluate("document.documentElement.scrollWidth") <= width


TABS_CHECK = """() => [...document.querySelectorAll('#tabs button')]
  .filter((b) => b.offsetParent !== null).map((b) => {
    const r = b.getBoundingClientRect();
    const range = document.createRange();
    const text = [...b.childNodes].find((n) => n.nodeType === 3 && n.textContent.trim());
    range.selectNodeContents(text);
    const lines = new Set([...range.getClientRects()].map((q) => Math.round(q.top))).size;
    return {id: b.id || b.dataset.pane, w: r.width, h: r.height, lines,
            wrapped: b.scrollHeight > b.clientHeight || b.scrollWidth > b.clientWidth};
  })"""


@pytest.mark.parametrize(
    "size,mobile",
    [((1280, 720), False), ((844, 390), True), ((390, 844), True), ((360, 740), True)],
)
def test_tab_row_never_wraps_or_clips(chat_server, browser, size, mobile):
    url, app, room = chat_server
    page = viewer(browser, url, *size, mobile=mobile, name="N" * 20)
    for badge in ("", "12", "99+"):
        if badge:
            page.evaluate(
                "(t) => { const b = document.querySelector('#tabs .badge');"
                " b.textContent = t; b.hidden = false; }",
                badge,
            )
        assert page.locator("#change-name").is_visible()
        for info in page.evaluate(TABS_CHECK):
            assert info["lines"] == 1 and not info["wrapped"], (size, badge, info)
            assert info["h"] >= 44 and info["w"] >= 44 and info["h"] <= 44, (size, badge, info)
        row = page.evaluate(
            "(() => { const t = document.getElementById('tabs');"
            " return [t.scrollWidth, t.clientWidth]; })()"
        )
        assert row[0] <= row[1], (size, badge, row)
    assert "N" * 20 in page.get_attribute("#change-name", "title")
