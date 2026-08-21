"""Mailbox pool backed by encrypted public inbox links."""

from __future__ import annotations

import hashlib
import html
import re
import threading
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlencode, urlparse, urlunparse

import requests

from core.base_mailbox import BaseMailbox, MailboxAccount, _extract_verification_link


DEFAULT_DISPOSE_API_BASE = "https://dispose.lol/api/inbox-link"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_INBOX_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_LINK_LIMIT = 4096
_PUBLIC_LINK_PATHS = {"ib", "inbox", "mail", "mailbox", "p", "pickup", "view"}


@dataclass(frozen=True)
class InboxLinkEntry:
    email: str
    inbox_link: str

    @property
    def email_key(self) -> str:
        return self.email.casefold()

    @property
    def resource_id(self) -> str:
        material = f"{self.email_key}\n{self.inbox_link}".encode("utf-8")
        return hashlib.sha256(material).hexdigest()[:20]

    @property
    def masked_link(self) -> str:
        return mask_inbox_link(self.inbox_link)


def _mask_secret(value: str) -> str:
    text = str(value or "")
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:4]}...{text[-4:]}"


def mask_inbox_link(inbox_link: str) -> str:
    text = str(inbox_link or "").strip()
    if not text.lower().startswith("https://"):
        return f"https://dispose.lol/ib/{_mask_secret(text)}"
    try:
        parsed = urlparse(text)
        path = "/".join(
            part if not part or part.lower() in _PUBLIC_LINK_PATHS else _mask_secret(part)
            for part in parsed.path.split("/")
        )
        query = urlencode(
            [(key, _mask_secret(value)) for key, value in parse_qsl(parsed.query, keep_blank_values=True)],
            doseq=True,
        )
        fragment = _mask_secret(parsed.fragment) if parsed.fragment else ""
        return urlunparse((parsed.scheme, parsed.netloc, path, "", query, fragment))
    except Exception:
        return _mask_secret(text)


def _parse_inbox_link(raw_url: str, *, line_number: int) -> str:
    text = str(raw_url or "").strip()
    if not text or len(text) > _LINK_LIMIT:
        raise ValueError(f"第 {line_number} 行取件链接无效")
    try:
        parsed = urlparse(text)
        parsed.port
    except Exception as exc:
        raise ValueError(f"第 {line_number} 行取件链接无效") from exc
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ValueError(f"第 {line_number} 行必须使用不含登录凭据的 HTTPS 取件链接")
    return text


def parse_inbox_link_pool(text: str) -> list[InboxLinkEntry]:
    entries: list[InboxLinkEntry] = []
    seen_pairs: set[tuple[str, str]] = set()
    email_keys: dict[str, int] = {}
    inbox_links: dict[str, int] = {}

    for line_number, raw_line in enumerate(str(text or "").splitlines(), start=1):
        line = raw_line.strip().strip("\ufeff")
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        parts = re.split(r"\s+", line)
        if len(parts) != 2:
            raise ValueError(f"第 {line_number} 行格式错误，应为：邮箱 空格 取件链接")
        email = parts[0].strip()
        if not _EMAIL_RE.fullmatch(email):
            raise ValueError(f"第 {line_number} 行邮箱格式无效")
        inbox_link = _parse_inbox_link(parts[1], line_number=line_number)
        pair = (email.casefold(), inbox_link)
        if pair in seen_pairs:
            continue
        if pair[0] in email_keys:
            raise ValueError(
                f"第 {line_number} 行邮箱与第 {email_keys[pair[0]]} 行重复，但取件链接不同"
            )
        if inbox_link in inbox_links:
            raise ValueError(
                f"第 {line_number} 行取件链接与第 {inbox_links[inbox_link]} 行重复，但邮箱不同"
            )
        seen_pairs.add(pair)
        email_keys[pair[0]] = line_number
        inbox_links[inbox_link] = line_number
        entries.append(InboxLinkEntry(email=email, inbox_link=inbox_link))

    if not entries:
        raise ValueError("链接取件邮箱池为空，请按“邮箱 空格 取件链接”每行填写一组")
    return entries


class DisposeInboxLinkMailboxPool(BaseMailbox):
    """Allocate one public inbox link to each registration worker."""

    def __init__(
        self,
        *,
        pool_text: str,
        poll_interval: float = 3,
        proxy: str | None = None,
        api_base: str = DEFAULT_DISPOSE_API_BASE,
    ):
        self._entries = parse_inbox_link_pool(pool_text)
        self._next_index = 0
        self._allocation_lock = threading.Lock()
        self._allocated: dict[str, InboxLinkEntry] = {}
        self.poll_interval = max(float(poll_interval or 3), 0.1)
        self.proxy = {"http": proxy, "https": proxy} if proxy else None
        self.api_base = str(api_base or DEFAULT_DISPOSE_API_BASE).rstrip("/")

    @classmethod
    def from_config(cls, config: dict) -> "DisposeInboxLinkMailboxPool":
        pool_text = str(config.get("dispose_inbox_link_pool_text") or "")
        if not pool_text.strip():
            provider_account = dict(config.get("provider_account") or {})
            credentials = dict(provider_account.get("credentials") or {})
            email = str(credentials.get("email") or provider_account.get("login_identifier") or "").strip()
            inbox_link = str(credentials.get("inbox_link") or "").strip()
            inbox_key = str(credentials.get("inbox_key") or "").strip()
            if email and inbox_link:
                pool_text = f"{email} {inbox_link}"
            elif email and _INBOX_KEY_RE.fullmatch(inbox_key):
                pool_text = f"{email} https://dispose.lol/ib/{inbox_key}"
        return cls(
            pool_text=pool_text,
            poll_interval=config.get("dispose_inbox_link_poll_interval", 3),
            proxy=config.get("proxy") or None,
        )

    @property
    def available_count(self) -> int:
        return len(self._entries)

    def get_email(self) -> MailboxAccount:
        with self._allocation_lock:
            if self._next_index >= len(self._entries):
                raise RuntimeError(f"链接取件邮箱池已用尽: total={len(self._entries)}")
            entry = self._entries[self._next_index]
            self._next_index += 1
            self._allocated[entry.email_key] = entry

        provider_name = "dispose_inbox_link"
        return MailboxAccount(
            email=entry.email,
            account_id=entry.resource_id,
            extra={
                "provider_account": {
                    "provider_type": "mailbox",
                    "provider_name": provider_name,
                    "login_identifier": entry.email,
                    "display_name": entry.email,
                    "credentials": {
                        "email": entry.email,
                        "inbox_link": entry.inbox_link,
                    },
                    "metadata": {
                        "source": "dispose_inbox_link",
                        "inbox_link": entry.masked_link,
                    },
                },
                "provider_resource": {
                    "provider_type": "mailbox",
                    "provider_name": provider_name,
                    "resource_type": "mailbox",
                    "resource_identifier": entry.resource_id,
                    "handle": entry.email,
                    "display_name": entry.email,
                    "metadata": {
                        "email": entry.email,
                        "source": "dispose_inbox_link",
                        "inbox_link": entry.masked_link,
                    },
                },
            },
        )

    def _entry_for_account(self, account: MailboxAccount) -> InboxLinkEntry:
        email_key = str(getattr(account, "email", "") or "").strip().casefold()
        entry = self._allocated.get(email_key)
        if entry is not None:
            return entry
        extra = dict(getattr(account, "extra", {}) or {})
        provider_account = dict(extra.get("provider_account") or {})
        credentials = dict(provider_account.get("credentials") or {})
        email = str(credentials.get("email") or getattr(account, "email", "") or "").strip()
        inbox_link = str(credentials.get("inbox_link") or "").strip()
        inbox_key = str(credentials.get("inbox_key") or "").strip()
        if not inbox_link and _INBOX_KEY_RE.fullmatch(inbox_key):
            inbox_link = f"https://dispose.lol/ib/{inbox_key}"
        if _EMAIL_RE.fullmatch(email) and inbox_link:
            return InboxLinkEntry(email=email, inbox_link=_parse_inbox_link(inbox_link, line_number=1))
        raise RuntimeError(f"链接取件邮箱缺少收件凭据: {getattr(account, 'email', '')}")

    @staticmethod
    def _url_with_params(url: str, params: dict | None = None) -> str:
        parsed = urlparse(url)
        query = list(parse_qsl(parsed.query, keep_blank_values=True))
        query.extend((str(key), str(value)) for key, value in (params or {}).items())
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, urlencode(query), ""))

    def _request_urls(self, entry: InboxLinkEntry, path: str, params: dict | None = None) -> list[str]:
        parsed = urlparse(entry.inbox_link)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        segments = [unquote(part) for part in parsed.path.split("/") if part]
        fragment_query = parse_qs(parsed.fragment.lstrip("?"))
        link_query = parse_qs(parsed.query)
        token = (link_query.get("token") or fragment_query.get("token") or [""])[0]
        if not token and len(segments) >= 2 and segments[0] == "p":
            token = "/".join(segments[1:])
        urls: list[str] = []

        def add(url: str, extra: dict | None = None):
            candidate = self._url_with_params(url, extra)
            if candidate not in urls:
                urls.append(candidate)

        if token:
            public_url = f"{origin}/api/public/mailbox/{quote(token, safe='')}"
            if path == "message" and params and params.get("id") is not None:
                public_url += f"/messages/{quote(str(params['id']), safe='')}"
            add(public_url)
        if len(segments) == 2 and segments[0] == "ib":
            add(f"{origin}/api/inbox-link/{quote(segments[1], safe='')}/{path}", params)
            if (parsed.hostname or "").lower() == "dispose.lol":
                add(f"{self.api_base}/{quote(segments[1], safe='')}/{path}", params)
        add(entry.inbox_link, params)
        suffix_path = parsed.path.rstrip("/") + f"/{path}"
        add(urlunparse((parsed.scheme, parsed.netloc, suffix_path, "", parsed.query, "")), params)
        return urls

    def _request_json(self, entry: InboxLinkEntry, path: str, *, params: dict | None = None) -> dict:
        reached = False
        last_status = 0
        last_error = ""
        original_link = self._url_with_params(entry.inbox_link)
        for url in self._request_urls(entry, path.lstrip("/"), params):
            try:
                response = requests.get(
                    url,
                    headers={"accept": "application/json"},
                    proxies=self.proxy,
                    timeout=20,
                )
            except requests.RequestException as exc:
                last_error = exc.__class__.__name__
                continue
            reached = True
            last_status = response.status_code
            if response.status_code == 410:
                raise RuntimeError("链接取件地址已过期")
            if response.status_code == 429:
                raise RuntimeError("链接取件服务请求过于频繁")
            if response.status_code >= 400:
                continue
            try:
                payload = response.json()
            except ValueError:
                body = str(getattr(response, "text", "") or "")
                if path == "messages" and url == original_link and body.strip():
                    message_id = hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()[:24]
                    return {
                        "messages": [{
                            "id": f"page-{message_id}",
                            "subject": "取件页面",
                            "htmlBody": body,
                        }]
                    }
                continue
            if isinstance(payload, list) and path == "messages":
                return {"messages": payload}
            if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                return payload["data"]
            if isinstance(payload, dict):
                return payload
        if not reached:
            suffix = f" ({last_error})" if last_error else ""
            raise RuntimeError(f"链接取件服务请求失败{suffix}")
        if last_status == 404:
            raise RuntimeError("链接取件地址不存在或已失效")
        raise RuntimeError("取件链接没有返回兼容的邮件数据")

    def _messages(self, entry: InboxLinkEntry) -> list[dict]:
        payload = self._request_json(entry, "messages")
        address = str(payload.get("address") or payload.get("email") or "").strip()
        if address and address.casefold() != entry.email_key:
            raise RuntimeError("取件链接返回的邮箱与配置邮箱不一致")
        if payload.get("syncOk") is False:
            raise RuntimeError("链接取件服务同步邮箱失败")
        messages = payload.get("messages") or []
        if not isinstance(messages, list):
            raise RuntimeError("链接取件服务邮件列表格式无效")
        return [item for item in messages if isinstance(item, dict)]

    def _message_detail(self, entry: InboxLinkEntry, message_id: str) -> dict:
        payload = self._request_json(entry, "message", params={"id": message_id})
        message = payload.get("message") if isinstance(payload.get("message"), dict) else payload
        if not isinstance(message, dict):
            raise RuntimeError("链接取件服务邮件详情格式无效")
        return message

    @staticmethod
    def _message_id(message: dict) -> str:
        return str(message.get("id") or "").strip()

    @staticmethod
    def _message_text(message: dict) -> str:
        combined = " ".join(
            str(message.get(key) or "")
            for key in (
                "subject", "sender", "from", "sender_name", "sender_address", "preview",
                "textBody", "text_body", "body", "htmlBody", "html_body",
            )
        )
        combined = html.unescape(combined)
        combined = re.sub(r"<style[^>]*>.*?</style>", " ", combined, flags=re.I | re.S)
        combined = re.sub(r"<script[^>]*>.*?</script>", " ", combined, flags=re.I | re.S)
        combined = re.sub(r"<[^>]+>", " ", combined)
        combined = re.sub(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", " ", combined)
        return re.sub(r"\s+", " ", combined).strip()

    def _complete_message(self, entry: InboxLinkEntry, message: dict) -> dict:
        message_id = self._message_id(message)
        has_body = any(
            str(message.get(key) or "").strip()
            for key in ("textBody", "text_body", "body", "htmlBody", "html_body")
        )
        if message_id and (message.get("hasDetail") or not has_body):
            detail = self._message_detail(entry, message_id)
            merged = dict(message)
            merged.update(detail)
            return merged
        return message

    def get_current_ids_strict(self, account: MailboxAccount) -> set:
        entry = self._entry_for_account(account)
        return {
            message_id
            for message in self._messages(entry)
            if (message_id := self._message_id(message))
        }

    def get_current_ids(self, account: MailboxAccount) -> set:
        return self.get_current_ids_strict(account)

    def wait_for_code(
        self,
        account: MailboxAccount,
        keyword: str = "",
        timeout: int = 120,
        before_ids: set | None = None,
        code_pattern: str | None = None,
    ) -> str:
        entry = self._entry_for_account(account)
        seen = {str(item) for item in (before_ids or set())}
        pattern = re.compile(code_pattern or r"(?<!#)(?<!\d)(\d{6})(?!\d)")
        deadline = time.monotonic() + max(float(timeout or 0), 0.1)
        while time.monotonic() < deadline:
            for summary in self._messages(entry):
                message_id = self._message_id(summary)
                if message_id and message_id in seen:
                    continue
                message = self._complete_message(entry, summary)
                text = self._message_text(message)
                if message_id:
                    seen.add(message_id)
                if keyword and keyword.casefold() not in text.casefold():
                    continue
                match = pattern.search(text)
                if match:
                    return match.group(1) if match.groups() else match.group(0)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(self.poll_interval, remaining))
        raise TimeoutError(f"等待验证码超时 ({timeout}s)")

    def wait_for_link(
        self,
        account: MailboxAccount,
        keyword: str = "",
        timeout: int = 120,
        before_ids: set | None = None,
    ) -> str:
        entry = self._entry_for_account(account)
        seen = {str(item) for item in (before_ids or set())}
        deadline = time.monotonic() + max(float(timeout or 0), 0.1)
        while time.monotonic() < deadline:
            for summary in self._messages(entry):
                message_id = self._message_id(summary)
                if message_id and message_id in seen:
                    continue
                message = self._complete_message(entry, summary)
                text = self._message_text(message)
                if message_id:
                    seen.add(message_id)
                link = _extract_verification_link(text, keyword)
                if link:
                    return link
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(self.poll_interval, remaining))
        raise TimeoutError(f"等待验证链接超时 ({timeout}s)")
