from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from application.phone_binding import (
    PhoneBindEntry,
    PhoneBindingService,
    SmsApiPhoneCallback,
    _fetch_phone_sms_code,
    _platform_account_from_record,
    default_phone_binder,
    parse_phone_bind_lines,
)
from domain.accounts import AccountCreateCommand, AccountRecord
from infrastructure.accounts_repository import AccountsRepository


RELAY_URL = "https://relay.example.invalid/openai/messages?token=relay-secret"


def _create_account(repository: AccountsRepository, email: str, *, password: str = "TestPass123!"):
    return repository.create(
        AccountCreateCommand(
            platform="chatgpt",
            email=email,
            password=password,
            overview={"plan": "free"},
        )
    )


def test_phone_line_parser_reports_only_the_line_number():
    with pytest.raises(ValueError) as exc_info:
        parse_phone_bind_lines(f"# imported relay\nnot-a-phone----{RELAY_URL}")

    assert str(exc_info.value) == "invalid phone line at line 2"
    assert RELAY_URL not in str(exc_info.value)
    assert "relay-secret" not in str(exc_info.value)


def test_relay_fetch_receives_wait_cancel_and_resend_state(monkeypatch):
    captured = {}
    cancel_check = lambda: False

    def fake_fetch(**kwargs):
        captured.update(kwargs)
        return "654321"

    monkeypatch.setattr("platforms.chatgpt.payment._fetch_ctf_relay_code", fake_fetch)

    result = _fetch_phone_sms_code(
        PhoneBindEntry("+12025550101", RELAY_URL),
        excluded_pins={"123456"},
        cancel_check=cancel_check,
        wait_seconds=900,
    )

    assert result == "654321"
    assert captured["timeout_seconds"] == 900
    assert captured["cancel_check"] is cancel_check
    assert captured["excluded_pins"] == {"123456"}
    assert parse_qs(urlsplit(captured["url"]).query) == {
        "token": ["relay-secret"],
        "resend": ["1"],
    }


def test_sms_callback_forwards_wait_cancel_and_old_codes(monkeypatch):
    calls = []
    cancel_check = lambda: False

    def fake_fetch(entry, **kwargs):
        calls.append((entry, {**kwargs, "excluded_pins": set(kwargs["excluded_pins"])}))
        return "123456" if len(calls) == 1 else "654321"

    monkeypatch.setattr("application.phone_binding._fetch_phone_sms_code", fake_fetch)
    entry = PhoneBindEntry("+12025550101", RELAY_URL)
    callback = SmsApiPhoneCallback(entry, cancel_check=cancel_check, wait_seconds=777)

    assert callback() == "+12025550101"
    assert callback() == "123456"
    assert callback() == "654321"
    assert calls[0] == (
        entry,
        {"excluded_pins": set(), "cancel_check": cancel_check, "wait_seconds": 777},
    )
    assert calls[1] == (
        entry,
        {"excluded_pins": {"123456"}, "cancel_check": cancel_check, "wait_seconds": 777},
    )


def test_platform_account_adapter_preserves_the_mailbox_graph():
    record = AccountRecord(
        id=7,
        platform="chatgpt",
        email="passwordless@test.com",
        password="",
        primary_token="primary-token",
        overview={"plan": "free"},
        credentials=[{"scope": "platform", "key": "refresh_token", "value": "rt-test"}],
        provider_accounts=[{"provider_name": "dispose_inbox_link", "id": "mail-account"}],
        provider_resources=[{"provider_name": "dispose_inbox_link", "resource_type": "mailbox"}],
    )

    adapted = _platform_account_from_record(record)

    assert adapted.password == ""
    assert adapted.token == "primary-token"
    assert adapted.extra["overview"] == {"plan": "free"}
    assert adapted.extra["account_overview"] == {"plan": "free"}
    assert adapted.extra["credentials"] == record.credentials
    assert adapted.extra["refresh_token"] == "rt-test"
    assert adapted.extra["provider_accounts"] == record.provider_accounts
    assert adapted.extra["provider_resources"] == record.provider_resources


def test_passwordless_binder_passes_both_callbacks_and_cleans_them(monkeypatch):
    state = {"phone_cleaned": 0, "otp_cancelled": 0}
    seen = {}
    cancel_check = lambda: False

    def otp_callback():
        return "123456"

    def cancel_otp_wait():
        state["otp_cancelled"] += 1

    otp_callback.cancel_wait = cancel_otp_wait

    class TrackingPhoneCallback:
        def __init__(self, entry, **kwargs):
            self.completed = False
            seen["phone_entry"] = entry
            seen["phone_kwargs"] = kwargs

        def report_success(self):
            self.completed = True

        def cleanup(self):
            state["phone_cleaned"] += 1

    class FakeBrowserRegister:
        def __init__(self, **kwargs):
            seen["browser_kwargs"] = kwargs

        def _retry_oauth_fresh_browser(self, email, password):
            seen["oauth_args"] = (email, password)
            seen["browser_kwargs"]["phone_callback"].report_success()
            return {"access_token": "at-test", "account_id": "acct-test"}

    monkeypatch.setattr(
        "application.phone_binding._build_mailbox_otp_callback",
        lambda account, **kwargs: (otp_callback, ""),
    )
    monkeypatch.setattr("application.phone_binding.SmsApiPhoneCallback", TrackingPhoneCallback)
    monkeypatch.setattr("platforms.chatgpt.browser_register.ChatGPTBrowserRegister", FakeBrowserRegister)
    monkeypatch.setattr(
        "platforms._browser_backend.parse_checkout_mode",
        lambda *args, **kwargs: SimpleNamespace(is_headless=False),
    )
    account = AccountRecord(
        id=9,
        platform="chatgpt",
        email="passwordless@test.com",
        password="",
        provider_resources=[{"provider_name": "dispose_inbox_link", "resource_type": "mailbox"}],
    )

    result = default_phone_binder(
        account,
        PhoneBindEntry("+12025550101", RELAY_URL),
        cancel_check=cancel_check,
        sms_wait_seconds=801,
    )

    assert result["ok"] is True
    assert seen["browser_kwargs"]["otp_callback"] is otp_callback
    assert seen["browser_kwargs"]["cancel_check"] is cancel_check
    assert seen["phone_kwargs"] == {"cancel_check": cancel_check, "wait_seconds": 801}
    assert seen["oauth_args"] == ("passwordless@test.com", "")
    assert state == {"phone_cleaned": 1, "otp_cancelled": 1}


def test_passwordless_binder_reuses_stored_session_cookie_before_email_otp(monkeypatch):
    seen = {}

    class FakeBrowserRegister:
        def __init__(self, **kwargs):
            seen["browser_kwargs"] = kwargs

        def _retry_oauth_fresh_browser(self, email, password, **kwargs):
            seen["oauth_args"] = (email, password)
            seen["cookies"] = kwargs.get("cookies")
            seen["browser_kwargs"]["phone_callback"].report_success()
            return {"access_token": "at-session", "account_id": "acct-session"}

    monkeypatch.setattr(
        "platforms.chatgpt.browser_register.ChatGPTBrowserRegister",
        FakeBrowserRegister,
    )
    monkeypatch.setattr(
        "platforms._browser_backend.parse_checkout_mode",
        lambda *args, **kwargs: SimpleNamespace(is_headless=False),
    )
    account = AccountRecord(
        id=12,
        platform="chatgpt",
        email="session@test.com",
        password="",
        credentials=[
            {
                "key": "cookies",
                "value": "__Secure-next-auth.session-token=session-secret",
            }
        ],
    )

    result = default_phone_binder(
        account,
        PhoneBindEntry("+12025550101", RELAY_URL),
    )

    assert result["ok"] is True
    assert seen["oauth_args"] == ("session@test.com", "")
    assert seen["cookies"] == "__Secure-next-auth.session-token=session-secret"


def test_passwordless_binder_without_mailbox_returns_a_fixed_public_error(monkeypatch):
    monkeypatch.setattr(
        "platforms._browser_backend.parse_checkout_mode",
        lambda *args, **kwargs: SimpleNamespace(is_headless=False),
    )
    account = AccountRecord(
        id=10,
        platform="chatgpt",
        email="missing-mailbox@test.com",
        password="",
    )

    result = default_phone_binder(account, PhoneBindEntry("+12025550101", RELAY_URL))

    assert result["ok"] is False
    assert result["error"] == "账号缺少密码且无法读取原邮箱 OTP"
    assert RELAY_URL not in str(result)
    assert "relay-secret" not in str(result)


def test_phone_binder_preserves_specific_oauth_phone_failure(monkeypatch):
    class TrackingPhoneCallback:
        def __init__(self, entry, **kwargs):
            self.completed = False

        def cleanup(self):
            pass

    class FakeBrowserRegister:
        def __init__(self, **kwargs):
            pass

        def _retry_oauth_fresh_browser(self, email, password):
            return {
                "error": "OpenAI 手机号验证失败: 手机号国家选择失败: Liberia (+231)",
                "phone_verification_failed": True,
            }

    monkeypatch.setattr("application.phone_binding.SmsApiPhoneCallback", TrackingPhoneCallback)
    monkeypatch.setattr("platforms.chatgpt.browser_register.ChatGPTBrowserRegister", FakeBrowserRegister)
    monkeypatch.setattr(
        "platforms._browser_backend.parse_checkout_mode",
        lambda *args, **kwargs: SimpleNamespace(is_headless=False),
    )

    result = default_phone_binder(
        AccountRecord(
            id=11,
            platform="chatgpt",
            email="phone-failure@test.com",
            password="TestPass123!",
        ),
        PhoneBindEntry("+231770001686", RELAY_URL),
    )

    assert result["ok"] is False
    assert result["error"] == (
        "OpenAI 手机号验证失败: "
        "手机号国家选择失败: Liberia (+231)"
    )


def test_incomplete_phone_challenge_is_not_persisted_and_all_resources_are_cleaned(monkeypatch):
    repository = AccountsRepository()
    account = _create_account(repository, "incomplete@test.com")
    state = {"phone_cleaned": 0, "profile_released": []}
    logs = []

    class TrackingPhoneCallback:
        def __init__(self, entry, **kwargs):
            self.completed = False

        def cleanup(self):
            state["phone_cleaned"] += 1

    class FakeBrowserRegister:
        def __init__(self, **kwargs):
            self.log = kwargs["log_fn"]

        def _retry_oauth_fresh_browser(self, email, password):
            self.log(f"relay={RELAY_URL} old_code=123456 token=secondary-secret")
            return {"access_token": "at-without-phone", "account_id": "acct-test"}

    monkeypatch.setattr("application.phone_binding.SmsApiPhoneCallback", TrackingPhoneCallback)
    monkeypatch.setattr("platforms.chatgpt.browser_register.ChatGPTBrowserRegister", FakeBrowserRegister)
    monkeypatch.setattr(
        "application.bitbrowser_profiles.acquire_profile_for_browser_mode",
        lambda *args, **kwargs: ("profile-test", "profile-test"),
    )
    monkeypatch.setattr(
        "application.bitbrowser_profiles.release_acquired_profile",
        lambda profile_id, **kwargs: state["profile_released"].append(profile_id),
    )
    monkeypatch.setattr(
        "platforms._browser_backend.parse_checkout_mode",
        lambda *args, **kwargs: SimpleNamespace(is_headless=False),
    )

    result = PhoneBindingService(repository=repository).bind(
        ids=[account.id],
        phone_lines=f"2025550101----{RELAY_URL}",
        browser_mode="bitbrowser_headed",
        log_fn=logs.append,
    )

    assert result["success_count"] == 0
    assert result["failure_count"] == 1
    assert "was not completed" in result["results"][0]["error"]
    assert "phone_binding" not in repository.get(account.id).overview
    assert state == {"phone_cleaned": 1, "profile_released": ["profile-test"]}
    public_text = f"{result}\n{logs}"
    assert RELAY_URL not in public_text
    assert "relay-secret" not in public_text
    assert "secondary-secret" not in public_text
    assert "123456" not in public_text


def test_service_sanitizes_errors_and_never_persists_the_relay_url():
    repository = AccountsRepository()
    failed = _create_account(repository, "failed@test.com")
    succeeded = _create_account(repository, "succeeded@test.com")
    logs = []

    def fake_binder(account, entry):
        if account.id == failed.id:
            return {
                "ok": False,
                "error": f"relay {entry.sms_api} token=secondary-secret old=123456 " + ("x" * 800),
            }
        return {"ok": True, "access_token": "at-new", "account_id": "acct-new"}

    result = PhoneBindingService(repository=repository, binder=fake_binder).bind(
        ids=[failed.id, succeeded.id],
        phone_lines=f"2025550101----{RELAY_URL}",
        log_fn=logs.append,
    )

    assert result["success_count"] == 1
    assert len(result["results"][0]["error"]) == 500
    binding = repository.get(succeeded.id).overview["phone_binding"]
    assert binding["sms_source"] == "relay"
    assert "sms_api" not in binding
    public_text = f"{result}\n{logs}\n{binding}"
    assert RELAY_URL not in public_text
    assert "relay-secret" not in public_text
    assert "secondary-secret" not in public_text
    assert "123456" not in public_text


def test_cancel_stops_later_accounts_before_their_binder_starts():
    repository = AccountsRepository()
    accounts = [_create_account(repository, f"cancel-{index}@test.com") for index in range(3)]
    state = {"cancelled": False}
    calls = []

    def fake_binder(account, entry, *, cancel_check=None, sms_wait_seconds=30):
        calls.append((account.id, cancel_check, sms_wait_seconds))
        state["cancelled"] = True
        return {"ok": True}

    cancel_check = lambda: state["cancelled"]
    result = PhoneBindingService(repository=repository, binder=fake_binder).bind(
        ids=[item.id for item in accounts],
        phone_lines=f"2025550101----{RELAY_URL}",
        concurrency=1,
        cancel_check=cancel_check,
        sms_wait_seconds=912,
    )

    assert calls == [(accounts[0].id, cancel_check, 912)]
    assert result["cancelled"] is True
    assert result["total"] == 1
    assert result["success_count"] == 1
    assert result["skipped_count"] == 2


def test_parallel_workers_serialize_accounts_that_share_one_phone():
    repository = AccountsRepository()
    accounts = [_create_account(repository, f"serial-{index}@test.com") for index in range(3)]
    state_lock = threading.Lock()
    state = {"active": 0, "max_active": 0}

    def fake_binder(account, entry):
        with state_lock:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        time.sleep(0.02)
        with state_lock:
            state["active"] -= 1
        return {"ok": True}

    result = PhoneBindingService(repository=repository, binder=fake_binder).bind(
        ids=[item.id for item in accounts],
        phone_lines=f"2025550101----{RELAY_URL}",
        concurrency=3,
    )

    assert result["success_count"] == 3
    assert state["max_active"] == 1
