from concurrent.futures import ThreadPoolExecutor

import pytest
import requests

from core.inbox_link_mailbox import (
    DisposeInboxLinkMailboxPool,
    mask_inbox_link,
    parse_inbox_link_pool,
)


POOL_TEXT = """
fuchsia.show.4f@icloud.com https://dispose.lol/ib/rtuFbD4cPhNyWr0B
viols.kiln-8t@icloud.com https://dispose.lol/ib/CtZAKXOthrHrFxcp
"""


def test_parse_inbox_link_pool_accepts_crlf_and_deduplicates_exact_rows():
    text = (
        "fuchsia.show.4f@icloud.com https://dispose.lol/ib/rtuFbD4cPhNyWr0B\r\n"
        "\r\n"
        "fuchsia.show.4f@icloud.com   https://dispose.lol/ib/rtuFbD4cPhNyWr0B\r\n"
        "viols.kiln-8t@icloud.com https://dispose.lol/ib/CtZAKXOthrHrFxcp\r\n"
    )

    entries = parse_inbox_link_pool(text)

    assert [entry.email for entry in entries] == [
        "fuchsia.show.4f@icloud.com",
        "viols.kiln-8t@icloud.com",
    ]

    generic = parse_inbox_link_pool(
        "buyer@custom-domain.example https://pickup.example.net/p/signed-token?view=mail#latest"
    )[0]
    assert generic.inbox_link == "https://pickup.example.net/p/signed-token?view=mail#latest"
    assert "signed-token" not in generic.masked_link


@pytest.mark.parametrize(
    "text, expected",
    [
        ("not-an-email https://dispose.lol/ib/rtuFbD4cPhNyWr0B", "邮箱格式无效"),
        ("a@example.com http://dispose.lol/ib/rtuFbD4cPhNyWr0B", "必须使用"),
        ("a@example.com ftp://example.com/mailbox/rtuFbD4cPhNyWr0B", "必须使用"),
        ("a@example.com https://user:pass@example.com/mailbox/rtuFbD4cPhNyWr0B", "必须使用"),
        ("a@example.com", "格式错误"),
    ],
)
def test_parse_inbox_link_pool_rejects_invalid_rows_without_echoing_key(text, expected):
    with pytest.raises(ValueError) as exc_info:
        parse_inbox_link_pool(text)

    assert expected in str(exc_info.value)
    assert "rtuFbD4cPhNyWr0B" not in str(exc_info.value)


def test_parse_inbox_link_pool_rejects_conflicting_duplicates():
    with pytest.raises(ValueError, match="邮箱.*重复"):
        parse_inbox_link_pool(
            "same@example.com https://dispose.lol/ib/rtuFbD4cPhNyWr0B\n"
            "same@example.com https://dispose.lol/ib/CtZAKXOthrHrFxcp"
        )
    with pytest.raises(ValueError, match="取件链接.*重复"):
        parse_inbox_link_pool(
            "one@example.com https://dispose.lol/ib/rtuFbD4cPhNyWr0B\n"
            "two@example.com https://dispose.lol/ib/rtuFbD4cPhNyWr0B"
        )


def test_concurrent_allocations_are_unique_and_exhaust_the_pool():
    mailbox = DisposeInboxLinkMailboxPool(pool_text=POOL_TEXT, poll_interval=0.01)

    with ThreadPoolExecutor(max_workers=2) as executor:
        accounts = list(executor.map(lambda _: mailbox.get_email(), range(2)))

    assert {account.email for account in accounts} == {
        "fuchsia.show.4f@icloud.com",
        "viols.kiln-8t@icloud.com",
    }
    assert mailbox.available_count == 2
    with pytest.raises(RuntimeError, match="已用尽"):
        mailbox.get_email()


def test_snapshot_and_wait_for_code_only_use_new_message_details():
    mailbox = DisposeInboxLinkMailboxPool(pool_text=POOL_TEXT, poll_interval=0.01)
    account = mailbox.get_email()
    state = {"new": False}

    def fake_request(entry, path, *, params=None):
        assert entry.email == account.email
        if path == "messages":
            messages = [{"id": "old", "subject": "Old message", "hasDetail": False}]
            if state["new"]:
                messages.insert(0, {"id": "new", "subject": "OpenAI verification", "hasDetail": True})
            return {"address": account.email, "messages": messages, "syncOk": True}
        assert path == "message"
        assert params == {"id": "new"}
        return {
            "address": account.email,
            "message": {
                "id": "new",
                "subject": "OpenAI verification",
                "htmlBody": "<style>.x{color:#123456}</style><p>Your code is <b>804219</b></p>",
                "textBody": "",
            },
        }

    mailbox._request_json = fake_request
    before_ids = mailbox.get_current_ids_strict(account)
    state["new"] = True

    assert before_ids == {"old"}
    assert mailbox.wait_for_code(
        account,
        keyword="OpenAI",
        timeout=0.2,
        before_ids=before_ids,
    ) == "804219"


def test_public_token_links_use_generic_mailbox_api_and_snake_case_messages(monkeypatch):
    mailbox = DisposeInboxLinkMailboxPool(
        pool_text="buyer@example.com https://pickup.example/?token=signed-token",
        poll_interval=0.01,
    )
    account = mailbox.get_email()
    calls = []

    class Response:
        status_code = 200

        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    def get(url, **_kwargs):
        calls.append(url)
        if "/messages/" in url:
            return Response({
                "id": "message-1",
                "subject": "OpenAI verification",
                "sender_name": "OpenAI",
                "sender_address": "noreply@openai.com",
                "text_body": "Your code is 804219",
            })
        return Response({
            "email": "buyer@example.com",
            "messages": [{
                "id": "message-1",
                "subject": "OpenAI verification",
                "sender_name": "OpenAI",
                "sender_address": "noreply@openai.com",
            }],
        })

    monkeypatch.setattr("core.inbox_link_mailbox.requests.get", get)

    assert mailbox.wait_for_code(account, keyword="OpenAI", timeout=0.2) == "804219"
    assert calls == [
        "https://pickup.example/api/public/mailbox/signed-token",
        "https://pickup.example/api/public/mailbox/signed-token/messages/message-1",
    ]


def test_server_rendered_inbox_pages_are_read_without_a_provider_specific_api(monkeypatch):
    mailbox = DisposeInboxLinkMailboxPool(
        pool_text="buyer@example.com https://mail.example/view/inbox",
        poll_interval=0.01,
    )
    account = mailbox.get_email()

    class HtmlResponse:
        status_code = 200
        text = "<html><body><p>OpenAI verification code: <b>739204</b></p></body></html>"

        def json(self):
            raise ValueError("not json")

    monkeypatch.setattr("core.inbox_link_mailbox.requests.get", lambda *_args, **_kwargs: HtmlResponse())

    assert mailbox.wait_for_code(account, keyword="OpenAI", timeout=0.2) == "739204"


def test_wait_for_code_ignores_old_messages():
    mailbox = DisposeInboxLinkMailboxPool(pool_text=POOL_TEXT, poll_interval=0.01)
    account = mailbox.get_email()
    mailbox._request_json = lambda entry, path, params=None: {
        "address": account.email,
        "messages": [{"id": "old", "subject": "Your code is 123456", "hasDetail": False}],
        "syncOk": True,
    }

    with pytest.raises(TimeoutError):
        mailbox.wait_for_code(account, timeout=0.05, before_ids={"old"})


def test_http_errors_never_include_the_full_inbox_key(monkeypatch):
    mailbox = DisposeInboxLinkMailboxPool(pool_text=POOL_TEXT, poll_interval=0.01)
    account = mailbox.get_email()

    def fail_request(*args, **kwargs):
        raise requests.RequestException("failed at https://dispose.lol/api/inbox-link/rtuFbD4cPhNyWr0B/messages")

    monkeypatch.setattr("core.inbox_link_mailbox.requests.get", fail_request)
    with pytest.raises(RuntimeError) as exc_info:
        mailbox.get_current_ids_strict(account)

    assert "rtuFbD4cPhNyWr0B" not in str(exc_info.value)


def test_stored_resource_uses_masked_link_and_runtime_credentials_can_rebuild_pool():
    mailbox = DisposeInboxLinkMailboxPool(pool_text=POOL_TEXT)
    account = mailbox.get_email()
    resource = account.extra["provider_resource"]

    assert resource["metadata"]["inbox_link"] == mask_inbox_link("rtuFbD4cPhNyWr0B")
    assert "rtuFbD4cPhNyWr0B" not in str(resource)

    rebuilt = DisposeInboxLinkMailboxPool.from_config(
        {"provider_account": account.extra["provider_account"]}
    )
    assert rebuilt.get_email().email == account.email
