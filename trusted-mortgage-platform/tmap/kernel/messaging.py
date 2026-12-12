"""Real email and text senders.

Nothing here is used unless TMAP_LIVE_MESSAGING=1 and every variable a sender needs is set; the
factories return None otherwise and callers keep their sandbox. Error messages never carry
credentials.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import smtplib
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any

import httpx

TIMEOUT = 15
E164 = re.compile(r"^\+[1-9]\d{7,14}$")
RESERVED_HEADERS = {"from", "to", "subject", "message-id", "date", "mime-version", "content-type"}


class SendError(Exception):
    """A message could not be handed to the provider. Safe to log and store."""


def _live_switch(env: Mapping[str, str]) -> bool:
    return env.get("TMAP_LIVE_MESSAGING") == "1"


def _missing(env: Mapping[str, str], names: tuple[str, ...]) -> bool:
    return any(not (env.get(n) or "").strip() for n in names)


# -- email ----------------------------------------------------------------------------------
@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    user: str
    password: str = field(repr=False)
    sender: str


class SmtpMailer:
    """Sends through an SMTP server, always encrypted: SSL on port 465, otherwise STARTTLS is
    required and the session is dropped if the server does not offer it."""

    live = True

    def __init__(self, config: SmtpConfig, timeout: float = TIMEOUT) -> None:
        self.config, self.timeout = config, timeout

    def send(self, to: str, subject: str, body: str, headers: Mapping[str, str] | None = None,
             unsubscribe_url: str | None = None) -> str:
        c = self.config
        msg = EmailMessage()
        try:
            msg["From"], msg["To"], msg["Subject"] = c.sender, to, subject
            domain = c.sender.rsplit("@", 1)[-1].strip("> ") or None
            message_id = make_msgid(domain=domain)
            msg["Message-ID"] = message_id
            for key, value in (headers or {}).items():
                if key.lower() not in RESERVED_HEADERS:
                    msg[key] = value
            if unsubscribe_url:
                if "List-Unsubscribe" in msg:
                    del msg["List-Unsubscribe"]
                if "List-Unsubscribe-Post" in msg:
                    del msg["List-Unsubscribe-Post"]
                msg["List-Unsubscribe"] = f"<{unsubscribe_url}>"
                msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
            msg.set_content(body)
        except (ValueError, TypeError) as exc:
            raise SendError(f"email could not be built: {exc}") from None
        context = ssl.create_default_context()
        try:
            if c.port == 465:
                smtp = smtplib.SMTP_SSL(c.host, c.port, timeout=self.timeout, context=context)
            else:
                smtp = smtplib.SMTP(c.host, c.port, timeout=self.timeout)
            with smtp:
                if c.port != 465:
                    smtp.ehlo()
                    smtp.starttls(context=context)  # raises if the server cannot encrypt
                    smtp.ehlo()
                smtp.login(c.user, c.password)
                smtp.send_message(msg)
        except smtplib.SMTPNotSupportedError:
            raise SendError("mail server does not offer STARTTLS; refusing to send unencrypted") from None
        except smtplib.SMTPAuthenticationError:
            raise SendError("mail server rejected the sign-in") from None
        except smtplib.SMTPRecipientsRefused:
            raise SendError("mail server refused the recipient") from None
        except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
            raise SendError(f"mail send failed ({type(exc).__name__})") from None
        return message_id


def smtp_from_env(env: Mapping[str, str] | None = None) -> SmtpMailer | None:
    env = os.environ if env is None else env
    names = ("TMAP_SMTP_HOST", "TMAP_SMTP_USER", "TMAP_SMTP_PASSWORD", "TMAP_MAIL_FROM")
    if not _live_switch(env) or _missing(env, names):
        return None
    try:
        port = int((env.get("TMAP_SMTP_PORT") or "587").strip())
    except ValueError:
        return None
    return SmtpMailer(SmtpConfig(env["TMAP_SMTP_HOST"].strip(), port, env["TMAP_SMTP_USER"],
                                 env["TMAP_SMTP_PASSWORD"], env["TMAP_MAIL_FROM"].strip()))


mailer_from_env = smtp_from_env


# -- text -----------------------------------------------------------------------------------
class TwilioSms:
    live = True

    def __init__(self, account_sid: str, auth_token: str, from_number: str | None = None,
                 messaging_service_sid: str | None = None, client: httpx.Client | None = None,
                 timeout: float = TIMEOUT) -> None:
        if not (from_number or messaging_service_sid):
            raise ValueError("a sending number or a messaging service is required")
        if from_number and not E164.match(from_number):
            raise ValueError("the sending number must be in E.164 form, like +12145550100")
        self.account_sid, self._token = account_sid, auth_token
        self.from_number, self.messaging_service_sid = from_number, messaging_service_sid
        self._client, self.timeout = client, timeout

    @property
    def url(self) -> str:
        return f"https://api.twilio.com/2010-04-01/Accounts/{self.account_sid}/Messages.json"

    def send(self, to: str, body: str) -> str:
        if not E164.match(to or ""):
            raise SendError("recipient is not an E.164 phone number")
        data = {"To": to, "Body": body}
        if self.messaging_service_sid:
            data["MessagingServiceSid"] = self.messaging_service_sid
        else:
            data["From"] = self.from_number
        client = self._client or httpx.Client(timeout=self.timeout)
        try:
            resp = client.post(self.url, data=data, auth=(self.account_sid, self._token),
                               timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise SendError(f"text send failed ({type(exc).__name__})") from None
        finally:
            if self._client is None:
                client.close()
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if resp.status_code not in (200, 201):
            detail = ""
            if isinstance(payload, dict):
                detail = f": {payload.get('code', '')} {str(payload.get('message', ''))[:120]}".rstrip()
            raise SendError(f"text provider refused the message (HTTP {resp.status_code}){detail}")
        sid = payload.get("sid") if isinstance(payload, dict) else None
        if not sid:
            raise SendError("text provider gave no message id")
        return str(sid)


def twilio_from_env(env: Mapping[str, str] | None = None,
                    client: httpx.Client | None = None) -> TwilioSms | None:
    env = os.environ if env is None else env
    if not _live_switch(env) or _missing(env, ("TMAP_TWILIO_ACCOUNT_SID", "TMAP_TWILIO_AUTH_TOKEN")):
        return None
    service = (env.get("TMAP_TWILIO_MESSAGING_SERVICE_SID") or "").strip() or None
    number = (env.get("TMAP_SMS_FROM") or "").strip() or None
    if not (service or number):
        return None
    try:
        return TwilioSms(env["TMAP_TWILIO_ACCOUNT_SID"].strip(), env["TMAP_TWILIO_AUTH_TOKEN"],
                         from_number=None if service else number, messaging_service_sid=service,
                         client=client)
    except ValueError:
        return None


def verify_twilio_signature(auth_token: str, url: str, params: Mapping[str, list[str]] | Mapping[str, str],
                            signature: str) -> bool:
    """Twilio signs the full URL followed by every form field, sorted by name, as name+value."""
    parts = [url]
    for key in sorted(params):
        value = params[key]
        for v in sorted(value) if isinstance(value, list) else [value]:
            parts.append(f"{key}{v}")
    digest = hmac.new(auth_token.encode(), "".join(parts).encode(), hashlib.sha1).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), signature or "")


# -- outreach connector ---------------------------------------------------------------------
class LiveConnector:
    """Routes outreach messages to the real senders. A channel with no sender configured raises,
    which the pod treats like any send failure: the message stays queued and is tried again."""

    live = True

    def __init__(self, mailer: SmtpMailer | None = None, sms: TwilioSms | None = None) -> None:
        self.mailer, self.sms = mailer, sms

    def send(self, message: Any) -> str:
        if message.channel == "email":
            if self.mailer is None:
                raise SendError("email sending is not configured")
            return self.mailer.send(message.to_address, message.subject or "", message.body,
                                    headers=message.headers or None)
        if message.channel == "sms":
            if self.sms is None:
                raise SendError("text sending is not configured")
            return self.sms.send(message.to_address, message.body)
        raise SendError(f"unknown channel {message.channel}")


def connector_from_env(env: Mapping[str, str] | None = None) -> LiveConnector | None:
    mailer, sms = smtp_from_env(env), twilio_from_env(env)
    return LiveConnector(mailer, sms) if (mailer or sms) else None
