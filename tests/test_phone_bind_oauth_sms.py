from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.base_sms import SmsActivation, create_phone_callbacks
from platforms.chatgpt import browser_register as browser_register_module


@pytest.mark.parametrize(
    ("phone_number", "expected"),
    [
        ("+231770001686", ("231", "770001686", "Liberia")),
        ("+244923001234", ("244", "923001234", "Angola")),
    ],
)
def test_add_phone_parser_supports_herosms_realtime_countries(phone_number, expected):
    assert browser_register_module._parse_phone_country_and_local(phone_number) == expected


def test_add_phone_dom_submit_does_not_reference_removed_select_variable():
    captured = {}

    class FakePage:
        url = "https://auth.openai.com/add-phone"

        def evaluate(self, script, payload):
            captured["script"] = script
            captured["payload"] = payload
            return {
                "ok": True,
                "url": self.url,
                "selectedCountry": payload["isoCode"],
                "channel": "sms",
                "visibleValue": payload["nationalPhoneNumber"],
                "hiddenValue": payload["phoneNumber"],
            }

    result = browser_register_module._submit_add_phone_dom(
        FakePage(),
        phone_number="+231770001686",
        dial_code="231",
        local_number="770001686",
        country_name="Liberia",
        log=lambda _message: None,
    )

    assert result["ok"] is True
    assert captured["payload"] == {
        "phoneNumber": "+231770001686",
        "nationalPhoneNumber": "770001686",
        "dialCode": "231",
        "countryLabel": "Liberia",
        "isoCode": "LR",
    }
    assert "selectedCountry: select ?" not in captured["script"]


def test_phone_otp_dom_wins_over_stale_email_verification_url():
    class FakePage:
        url = "https://auth.openai.com/email-verification"

        def evaluate(self, _script):
            return {
                "url": self.url,
                "addPhoneReady": False,
                "phoneVerificationReady": True,
                "addPhoneError": "",
                "verifyError": "",
                "text": "输入我们刚刚向 +52 55 3196 6476 发送的验证码",
            }

    state = browser_register_module._derive_oauth_state_from_page(FakePage())

    assert state["page_type"] == "add_phone"
    assert state["current_url"] == "https://auth.openai.com/email-verification"


def test_existing_phone_otp_page_starts_sms_polling_without_resubmitting(monkeypatch):
    events = []

    class FakePage:
        url = "https://auth.openai.com/email-verification"

    class FixedPhoneCallback:
        def __init__(self):
            self.calls = 0
            self.completed = False

        def __call__(self):
            self.calls += 1
            if self.calls == 1:
                events.append(("number", "+525531966476"))
                return "+525531966476"
            if self.calls == 2:
                events.append(("sms_code", "received"))
                return "654321"
            raise AssertionError("unexpected phone callback call")

        def set_resend_callback(self, callback):
            self.resend_callback = callback

        def mark_send_succeeded(self):
            events.append("send_succeeded")

        def report_success(self):
            self.completed = True

    ready = {
        "phoneVerificationReady": True,
        "addPhoneError": "",
        "url": "https://auth.openai.com/email-verification",
        "text": "sent a code to +52 55 3196 6476",
    }
    monkeypatch.setattr(browser_register_module, "_phone_page_status", lambda page: dict(ready))
    monkeypatch.setattr(
        browser_register_module,
        "_wait_for_phone_verification_ready",
        lambda page, timeout: dict(ready),
    )
    monkeypatch.setattr(browser_register_module, "_extract_auth_error_text", lambda page: "")
    monkeypatch.setattr(
        browser_register_module,
        "_goto_with_retry",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not navigate back to add-phone")),
    )
    monkeypatch.setattr(
        browser_register_module,
        "_submit_phone_number_with_ui_retry",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not resubmit the phone number")),
    )
    monkeypatch.setattr(
        browser_register_module,
        "_submit_phone_otp_dom",
        lambda page, code, log: {
            "ok": True,
            "status": 200,
            "url": "https://auth.openai.com/sign-in-with-chatgpt/codex/consent",
            "data": None,
        },
    )
    monkeypatch.setattr(
        browser_register_module,
        "_extract_flow_state",
        lambda data, url: {"page_type": "consent", "current_url": url},
    )
    monkeypatch.setattr(browser_register_module.time, "sleep", lambda _seconds: None)

    callback = FixedPhoneCallback()
    result = browser_register_module._do_add_phone_attempt(
        FakePage(),
        callback,
        device_id="device-test",
        user_agent="Mozilla/5.0 Test",
        log=lambda message: events.append(message),
    )

    assert callback.calls == 2
    assert callback.completed is True
    assert ("sms_code", "received") in events
    assert "send_succeeded" in events
    assert any("直接开始接码" in str(event) for event in events)
    assert result["page_type"] == "consent"


def test_add_phone_ui_retries_same_number_without_recalling_number_callback(monkeypatch):
    events = []
    selections = iter([False, False, True])

    class FakePage:
        url = "https://auth.openai.com/add-phone"

    class FixedPhoneCallback:
        def __init__(self):
            self.calls = 0
            self.completed = False

        def __call__(self):
            self.calls += 1
            if self.calls == 1:
                events.append(("number", "+231770001686"))
                return "+231770001686"
            if self.calls == 2:
                events.append(("code", "received"))
                return "123456"
            raise AssertionError("UI retry must not request the phone callback again")

        def set_resend_callback(self, callback):
            self.resend_callback = callback

        def mark_send_succeeded(self):
            events.append("send_succeeded")

        def report_success(self):
            self.completed = True

    def select_country(page, dial_code, country_name, log):
        selected = next(selections)
        events.append(("select", dial_code, country_name, selected))
        return selected

    def goto(page, url, **kwargs):
        events.append(("goto", url))
        page.url = url

    def submit_phone(page, **kwargs):
        events.append(("submit", kwargs["phone_number"], kwargs["local_number"]))
        return {"ok": True, "selectedCountry": "LR", "channel": "sms"}

    monkeypatch.setattr(browser_register_module, "_select_phone_country_ui", select_country)
    monkeypatch.setattr(browser_register_module, "_goto_with_retry", goto)
    monkeypatch.setattr(browser_register_module, "_submit_add_phone_dom", submit_phone)
    monkeypatch.setattr(browser_register_module, "_browser_pause", lambda *args, **kwargs: None)
    monkeypatch.setattr(browser_register_module.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        browser_register_module,
        "_wait_for_phone_verification_ready",
        lambda page, timeout: {
            "phoneVerificationReady": True,
            "url": "https://auth.openai.com/phone-verification",
        },
    )
    monkeypatch.setattr(browser_register_module, "_extract_auth_error_text", lambda page: "")
    monkeypatch.setattr(
        browser_register_module,
        "_submit_phone_otp_dom",
        lambda page, code, log: {
            "ok": True,
            "status": 200,
            "url": "https://auth.openai.com/sign-in-with-chatgpt/codex/consent",
            "data": None,
        },
    )
    monkeypatch.setattr(
        browser_register_module,
        "_extract_flow_state",
        lambda data, url: {"page_type": "consent", "current_url": url},
    )

    callback = FixedPhoneCallback()
    result = browser_register_module._do_add_phone_attempt(
        FakePage(),
        callback,
        device_id="device-test",
        user_agent="Mozilla/5.0 Test",
        log=lambda _message: None,
    )

    assert callback.calls == 2
    assert callback.completed is True
    assert [event for event in events if event[0] == "goto"] == [
        ("goto", "https://auth.openai.com/add-phone"),
        ("goto", "https://auth.openai.com/add-phone"),
    ]
    assert [event for event in events if event[0] == "submit"] == [
        ("submit", "+231770001686", "770001686")
    ]
    assert result["page_type"] == "consent"


def test_post_oauth_phone_probe_handles_challenge_in_authenticated_session(monkeypatch):
    events = []

    class FakePage:
        url = "http://localhost:1455/auth/callback?code=oauth"

        def evaluate(self, _script):
            return "Mozilla/5.0 Test"

        def wait_for_load_state(self, *_args, **_kwargs):
            return None

    class Callback:
        completed = False

    callback = Callback()

    def goto(page, url, **_kwargs):
        page.url = url

    def handle(page, phone_callback, **kwargs):
        events.append((page.url, kwargs["resume_url"]))
        phone_callback.completed = True
        return {"page_type": "chatgpt_home"}

    monkeypatch.setattr(browser_register_module, "_goto_with_retry", goto)
    monkeypatch.setattr(
        browser_register_module,
        "_phone_page_status",
        lambda _page: {"url": "https://auth.openai.com/add-phone", "addPhoneReady": True},
    )
    monkeypatch.setattr(
        browser_register_module,
        "_derive_oauth_state_from_page",
        lambda _page: {"page_type": "add_phone"},
    )
    monkeypatch.setattr(browser_register_module, "_get_cookies", lambda _page: {})
    monkeypatch.setattr(browser_register_module, "_handle_add_phone_challenge", handle)
    monkeypatch.setattr(browser_register_module.time, "sleep", lambda _seconds: None)

    result = browser_register_module._probe_phone_binding_after_oauth(
        FakePage(),
        {"access_token": "at_test"},
        callback,
        log=events.append,
    )

    assert result["access_token"] == "at_test"
    assert result["phone_binding_status"] == "bound"
    assert result["phone_challenge_present"] is True
    assert callback.completed is True
    assert ("https://auth.openai.com/add-phone", "") in events


def test_post_oauth_phone_probe_reports_missing_challenge_without_sms_callback(monkeypatch):
    class FakePage:
        url = "http://localhost:1455/auth/callback?code=oauth"

        def wait_for_load_state(self, *_args, **_kwargs):
            return None

    callback = SimpleNamespace(completed=False)
    monkeypatch.setattr(
        browser_register_module,
        "_goto_with_retry",
        lambda page, url, **_kwargs: setattr(page, "url", "https://auth.openai.com/account"),
    )
    monkeypatch.setattr(
        browser_register_module,
        "_phone_page_status",
        lambda page: {"url": page.url, "addPhoneReady": False, "phoneVerificationReady": False},
    )
    monkeypatch.setattr(
        browser_register_module,
        "_derive_oauth_state_from_page",
        lambda _page: {"page_type": "chatgpt_home"},
    )
    monkeypatch.setattr(browser_register_module.time, "sleep", lambda _seconds: None)

    result = browser_register_module._probe_phone_binding_after_oauth(
        FakePage(),
        {"access_token": "at_test"},
        callback,
        log=lambda _message: None,
    )

    assert result["phone_challenge_present"] is False
    assert result["phone_binding_status"] == "not_required_or_already_bound"
    assert callback.completed is False


def test_codex_oauth_empty_password_uses_mailbox_otp_passwordless_login(monkeypatch):
    from platforms.chatgpt import oauth as oauth_module

    oauth_start = SimpleNamespace(
        auth_url="https://auth.openai.com/oauth/authorize?state=state_test",
        state="state_test",
    )
    page = SimpleNamespace(
        url=oauth_start.auth_url,
        evaluate=lambda script: "Mozilla/5.0 Test",
    )
    phase = {"value": "password"}
    events = []

    def otp_callback():
        events.append("otp")
        return "123456"

    otp_callback.refresh_baseline = lambda strict=False: events.append(("baseline", strict))

    monkeypatch.setattr(oauth_module, "generate_oauth_url", lambda **kwargs: oauth_start)
    monkeypatch.setattr(
        browser_register_module,
        "_goto_with_retry",
        lambda page, url, **kwargs: setattr(page, "url", url),
    )
    monkeypatch.setattr(browser_register_module, "_get_page_oauth_url", lambda page: "")

    def derive_state(page):
        if phase["value"] == "password":
            return {"page_type": "login_password", "continue_url": "", "current_url": page.url}
        return {"page_type": "email_otp_verification", "continue_url": "", "current_url": page.url}

    monkeypatch.setattr(browser_register_module, "_derive_oauth_state_from_page", derive_state)

    def click_passwordless(page, log, *, context):
        events.append(("passwordless", context))
        phase["value"] = "otp"
        page.url = "https://auth.openai.com/email-verification"
        return True

    monkeypatch.setattr(
        browser_register_module,
        "_click_passwordless_login_if_available",
        click_passwordless,
    )
    monkeypatch.setattr(
        browser_register_module,
        "_submit_oauth_password_direct",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("empty password was submitted")),
    )

    def submit_otp(page, code, log):
        events.append(("submit", code))
        page.url = "http://localhost:1455/auth/callback?code=code_test&state=state_test"
        return {"ok": True, "status": 200, "url": page.url, "data": None, "text": ""}

    monkeypatch.setattr(browser_register_module, "_submit_otp_via_page", submit_otp)
    monkeypatch.setattr(
        browser_register_module,
        "_submit_callback_result",
        lambda callback_url, oauth_start, proxy: {
            "access_token": "at_test",
            "account_id": "acct_test",
        },
    )

    result = browser_register_module._do_codex_oauth(
        page,
        {},
        "passwordless@test.com",
        "",
        otp_callback,
        None,
        None,
        lambda message: None,
    )

    assert result["access_token"] == "at_test"
    assert events == [
        ("baseline", True),
        ("passwordless", "OAuth 密码页"),
        "otp",
        ("submit", "123456"),
    ]


def test_codex_oauth_checks_cancellation_before_each_state_step(monkeypatch):
    from platforms.chatgpt import oauth as oauth_module

    oauth_start = SimpleNamespace(
        auth_url="https://auth.openai.com/oauth/authorize?state=state_test",
        state="state_test",
    )
    page = SimpleNamespace(url="about:blank", evaluate=lambda script: "Mozilla/5.0 Test")
    checks = []

    monkeypatch.setattr(oauth_module, "generate_oauth_url", lambda **kwargs: oauth_start)
    monkeypatch.setattr(
        browser_register_module,
        "_goto_with_retry",
        lambda page, url, **kwargs: setattr(page, "url", url),
    )

    def cancel_check():
        checks.append(True)
        return len(checks) >= 2

    result = browser_register_module._do_codex_oauth(
        page,
        {},
        "user@example.com",
        "password",
        None,
        None,
        None,
        lambda message: None,
        cancel_check=cancel_check,
    )

    assert result is None
    assert len(checks) == 2


@pytest.mark.parametrize("provider_key", ["herosms", "herosms_api"])
def test_herosms_alias_number_failure_releases_verify_lock(monkeypatch, provider_key):
    class FakeProvider:
        def get_number(self, *, service: str, country: str = ""):
            raise RuntimeError("temporary failure")

    monkeypatch.setattr("core.base_sms.create_sms_provider", lambda key, config: FakeProvider())
    callback, cleanup = create_phone_callbacks(
        provider_key,
        {"herosms_api_key": "test"},
        service="chatgpt",
    )

    with pytest.raises(RuntimeError, match="temporary failure"):
        callback()

    assert callback._verify_lock_acquired is False
    cleanup()


def test_sms_code_log_does_not_contain_the_otp(monkeypatch):
    class FakeProvider:
        def get_number(self, *, service: str, country: str = ""):
            return SmsActivation(activation_id="act_test", phone_number="+15557654321")

        def get_code(self, activation_id: str, *, timeout: int = 120) -> str:
            return "123456"

        def report_success(self, activation_id: str) -> bool:
            return True

    logs = []
    monkeypatch.setattr("core.base_sms.create_sms_provider", lambda key, config: FakeProvider())
    callback, cleanup = create_phone_callbacks(
        "sms_activate",
        {"sms_activate_api_key": "test"},
        service="chatgpt",
        log_fn=logs.append,
    )

    assert callback() == "+15557654321"
    assert callback() == "123456"
    cleanup()

    assert any("收到验证码，正在提交" in message for message in logs)
    assert "123456" not in "\n".join(logs)
