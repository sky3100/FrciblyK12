from platforms._browser_backend import BrowserBackendConfig
from platforms.chatgpt.browser_register import (
    ChatGPTBrowserRegister,
    _apply_camoufox_visible_window_limit,
)


def test_apply_camoufox_visible_window_limit_sets_1280_by_720_window_for_headed_camoufox():
    launch_opts = {"headless": False}

    _apply_camoufox_visible_window_limit(
        launch_opts,
        BrowserBackendConfig.camoufox(headless=False),
    )

    assert launch_opts["window"] == (1280, 720)


def test_apply_camoufox_visible_window_limit_skips_headless_camoufox():
    launch_opts = {"headless": True}

    _apply_camoufox_visible_window_limit(
        launch_opts,
        BrowserBackendConfig.camoufox(headless=True),
    )

    assert "window" not in launch_opts


def test_apply_camoufox_visible_window_limit_skips_bitbrowser():
    launch_opts = {"headless": False}

    _apply_camoufox_visible_window_limit(
        launch_opts,
        BrowserBackendConfig.bitbrowser(profile_id="profile-1"),
    )

    assert "window" not in launch_opts


def test_headed_camoufox_page_is_brought_to_front_with_starting_screen():
    events = []

    class Page:
        def bring_to_front(self):
            events.append("front")

        def set_content(self, content, **kwargs):
            events.append((content, kwargs))

    page = Page()

    class Context:
        def new_page(self):
            return page

    class Browser:
        def new_context(self, **kwargs):
            events.append(("context", kwargs))
            return Context()

    worker = ChatGPTBrowserRegister(
        headless=False,
        log_fn=lambda message: events.append(message),
    )

    assert worker._new_isolated_page(Browser()) is page
    assert ("context", {"no_viewport": True}) in events
    assert "front" in events
    assert any(isinstance(item, tuple) and "浏览器已启动" in item[0] for item in events)
    assert "浏览器窗口已就绪" in events
