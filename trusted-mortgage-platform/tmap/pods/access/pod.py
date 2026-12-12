"""Access pod: staff sign-in, second factor, sessions, roles, market switches."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
from datetime import datetime, timedelta
from urllib.parse import quote

from sqlalchemy import Boolean, ForeignKey, Integer, String, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from tmap.kernel import crypto
from tmap.kernel.db import Base, UTCDateTime, utcnow
from tmap.kernel.models import audit, DEFAULT_MARKETS, get_setting, set_setting, User
from tmap.kernel.pod import Check, CheckResult, Pod

SESSION_HOURS = 12
MAX_FAILURES, LOCK_MINUTES = 5, 15
MIN_PASSWORD = 12
SCRYPT = dict(n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)
SEGMENTS = {"investor", "commercial", "consumer"}

# What each role may do. "owner" may do everything.
ROLE_PERMISSIONS = {
    "owner": {"*"},
    "processor": {"leads.read", "leads.write", "tasks.read", "tasks.write", "system.read"},
    "viewer": {"leads.read", "tasks.read"},
}


class SignInError(Exception):
    """Deliberately carries no detail: the caller must not learn which part failed."""


class Credential(Base):
    __tablename__ = "access_credentials"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    totp_secret_enc: Mapped[str | None] = mapped_column(String(300))
    totp_confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_totp_step: Mapped[int] = mapped_column(Integer, default=0)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime)


class StaffSession(Base):
    __tablename__ = "access_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    must_enrol: Mapped[bool] = mapped_column(Boolean, default=False)
    ip: Mapped[str | None] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class SignInAttempt(Base):
    __tablename__ = "access_signin_attempts"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    email: Mapped[str] = mapped_column(String(320), index=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    ok: Mapped[bool] = mapped_column(Boolean)
    reason: Mapped[str] = mapped_column(String(30))
    ip: Mapped[str | None] = mapped_column(String(60))


# -- passwords and one-time codes -----------------------------------------
def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"password must be at least {MIN_PASSWORD} characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)
    return f"scrypt${SCRYPT['n']}${SCRYPT['r']}${SCRYPT['p']}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, digest = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                             maxmem=SCRYPT["maxmem"], dklen=len(digest) // 2)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got.hex(), digest)


_DUMMY_HASH = hash_password("x" * MIN_PASSWORD)


def totp_code(secret_b32: str, step: int) -> str:
    """RFC 6238: 30-second steps, SHA-1, six digits."""
    mac = hmac.new(base64.b32decode(secret_b32), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    return f"{(struct.unpack('>I', mac[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def totp_step(now: datetime) -> int:
    return int(now.timestamp()) // 30


def _matching_step(secret_b32: str, code: str, now: datetime) -> int | None:
    code = (code or "").replace(" ", "")
    for step in (totp_step(now) + d for d in (0, -1, 1)):
        if hmac.compare_digest(totp_code(secret_b32, step), code):
            return step
    return None


def _token_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def can(user: User, permission: str) -> bool:
    granted = ROLE_PERMISSIONS.get(user.role, set())
    return "*" in granted or permission in granted


class AccessPod(Pod):
    name = "access"
    emits = frozenset({"company.settings.changed"})

    # -- accounts ----------------------------------------------------------
    def create_user(self, session: Session, company_id: int, *, email: str, full_name: str, password: str,
                    role: str = "owner", nmls_id: str | None = None, actor: str = "system") -> User:
        if role not in ROLE_PERMISSIONS:
            raise ValueError(f"unknown role {role}")
        user = User(company_id=company_id, email=email.strip().lower(), full_name=full_name.strip(),
                    role=role, nmls_id=nmls_id)
        session.add(user)
        session.flush()
        session.add(Credential(user_id=user.id, password_hash=hash_password(password)))
        audit(session, company_id=company_id, actor=actor, entity="user", entity_id=user.id,
              action="create", after={"email": user.email, "role": role})
        return user

    def begin_totp(self, session: Session, user: User, issuer: str) -> dict:
        cred = session.get(Credential, user.id)
        if cred.totp_confirmed_at is not None:
            raise ValueError("a second factor is already set up")
        secret = base64.b32encode(secrets.token_bytes(20)).decode()
        cred.totp_secret_enc = crypto.encrypt(secret)
        uri = (f"otpauth://totp/{quote(issuer)}:{quote(user.email)}"
               f"?secret={secret}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30")
        return {"secret": secret, "uri": uri}

    def confirm_totp(self, session: Session, user: User, code: str, now: datetime | None = None) -> bool:
        now = now or utcnow()
        cred = session.get(Credential, user.id)
        if cred.totp_secret_enc is None or cred.totp_confirmed_at is not None:
            return False
        step = _matching_step(crypto.decrypt(cred.totp_secret_enc), code, now)
        if step is None:
            # Wrong codes count toward the same lockout as wrong passwords. On lockout every open
            # session is ended, so guessing has to start again from the password. Caller commits.
            cred.failed_attempts += 1
            if cred.failed_attempts >= MAX_FAILURES:
                cred.locked_until, cred.failed_attempts = now + timedelta(minutes=LOCK_MINUTES), 0
                for s in session.scalars(select(StaffSession).where(StaffSession.user_id == user.id,
                                                                    StaffSession.revoked_at.is_(None))):
                    s.revoked_at = now
            return False
        cred.failed_attempts = 0
        cred.totp_confirmed_at, cred.last_totp_step = now, step
        for s in session.scalars(select(StaffSession).where(StaffSession.user_id == user.id,
                                                            StaffSession.revoked_at.is_(None))):
            s.must_enrol = False
        audit(session, company_id=user.company_id, actor=user.email, entity="user", entity_id=user.id,
              action="second_factor_on")
        return True

    # -- sign-in -----------------------------------------------------------
    def sign_in(self, session: Session, company_id: int, email: str, password: str, code: str | None = None,
                now: datetime | None = None, ip: str | None = None) -> tuple[str, StaffSession]:
        """Returns (raw session token, session). Raises SignInError on any failure.

        Failed attempts are recorded even though the caller gets an error, so the
        caller must commit in both cases.
        """
        now = now or utcnow()
        email = (email or "").strip().lower()

        def fail(reason: str, cred: Credential | None = None):
            session.add(SignInAttempt(company_id=company_id, email=email[:320], at=now, ok=False,
                                      reason=reason, ip=ip))
            if cred is not None:
                cred.failed_attempts += 1
                if cred.failed_attempts >= MAX_FAILURES:
                    cred.locked_until, cred.failed_attempts = now + timedelta(minutes=LOCK_MINUTES), 0
            raise SignInError()

        user = session.scalars(select(User).where(User.company_id == company_id, User.email == email)).one_or_none()
        cred = session.get(Credential, user.id) if user else None
        if user is None or cred is None or not user.active:
            verify_password(password or "", _DUMMY_HASH)  # same work as a real check
            fail("unknown_account")
        if cred.locked_until is not None and cred.locked_until > now:
            fail("locked")  # does not extend the lock
        if not verify_password(password or "", cred.password_hash):
            fail("bad_password", cred)
        if cred.totp_confirmed_at is not None:
            step = _matching_step(crypto.decrypt(cred.totp_secret_enc), code or "", now)
            if step is None:
                fail("bad_code", cred)
            if step <= cred.last_totp_step:
                fail("code_reused", cred)
            cred.last_totp_step = step
        cred.failed_attempts, cred.locked_until = 0, None
        raw = secrets.token_urlsafe(32)
        staff_session = StaffSession(
            user_id=user.id, token_hash=_token_hash(raw), csrf_token=secrets.token_urlsafe(32),
            must_enrol=cred.totp_confirmed_at is None, ip=ip, created_at=now,
            expires_at=now + timedelta(hours=SESSION_HOURS))
        session.add(staff_session)
        session.add(SignInAttempt(company_id=company_id, email=email, at=now, ok=True, reason="ok", ip=ip))
        return raw, staff_session

    def authenticate(self, session: Session, raw_token: str | None,
                     now: datetime | None = None) -> tuple[User, StaffSession] | None:
        if not raw_token:
            return None
        now = now or utcnow()
        staff_session = session.scalars(select(StaffSession).where(
            StaffSession.token_hash == _token_hash(raw_token))).one_or_none()
        if staff_session is None or staff_session.revoked_at is not None or staff_session.expires_at <= now:
            return None
        user = session.get(User, staff_session.user_id)
        return (user, staff_session) if user and user.active else None

    def sign_out(self, session: Session, staff_session: StaffSession, now: datetime | None = None) -> None:
        staff_session.revoked_at = now or utcnow()

    # -- settings ----------------------------------------------------------
    def markets(self, session: Session, company_id: int) -> list[dict]:
        return get_setting(session, company_id, "enabled_markets", DEFAULT_MARKETS)

    def set_markets(self, session: Session, user: User, markets: list[dict]) -> list[dict]:
        clean = []
        for m in markets:
            state, segment = str(m.get("state", "")).upper(), m.get("segment")
            if len(state) != 2 or not state.isalpha() or segment not in SEGMENTS:
                raise ValueError(f"not a valid market: {m}")
            if segment == "consumer" and self.registry is not None:
                gap = self.registry.get("compliance").consumer_licence_gap(session, user.company_id, state)
                if gap:
                    raise ValueError(f"consumer loans in {state} cannot be switched on: {gap}. "
                                     "Record the licences under Compliance first.")
            if {"state": state, "segment": segment} not in clean:
                clean.append({"state": state, "segment": segment})
        set_setting(session, user.company_id, "enabled_markets", clean, actor=user.email)
        self.emit(session, "company.settings.changed", {"key": "enabled_markets", "value": clean},
                  user.company_id)
        return clean

    # -- self-checks -------------------------------------------------------
    def checks(self) -> list[Check]:
        def no_second_factor(session, now):
            emails = session.scalars(select(User.email).join(Credential, Credential.user_id == User.id).where(
                User.active.is_(True), Credential.totp_confirmed_at.is_(None))).all()
            return CheckResult(not emails, f"{len(emails)} active account(s) have no second factor")

        def expired_sessions(session, now):
            n = session.scalar(select(func.count()).select_from(StaffSession).where(
                StaffSession.revoked_at.is_(None), StaffSession.expires_at <= now))
            return CheckResult(n == 0, f"{n} expired session(s) not yet revoked")

        def revoke_expired(session, now):
            for s in session.scalars(select(StaffSession).where(
                    StaffSession.revoked_at.is_(None), StaffSession.expires_at <= now)):
                s.revoked_at = now

        return [
            Check("accounts_without_second_factor", no_second_factor,
                  description="Every active staff account has a confirmed second factor"),
            Check("expired_sessions_active", expired_sessions, remedy=revoke_expired,
                  description="Sessions past expiry are revoked"),
        ]

    # -- weekly review -----------------------------------------------------
    def optimize(self, session: Session, now: datetime) -> list[dict]:
        since = now - timedelta(days=7)
        rows = session.execute(
            select(SignInAttempt.reason, func.count()).where(SignInAttempt.at >= since, SignInAttempt.ok.is_(False))
            .group_by(SignInAttempt.reason).order_by(SignInAttempt.reason)).all()
        findings = [{"kind": "failed_sign_ins_by_reason", "window_days": 7, "rows": [list(r) for r in rows]}]
        unknown = dict(rows).get("unknown_account", 0)
        if unknown >= 20:
            findings.append({"kind": "proposal", "detail":
                             f"{unknown} sign-in attempts on unknown accounts this week: add per-address throttling"})
        return findings
