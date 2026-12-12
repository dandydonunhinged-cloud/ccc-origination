"""Go-live readiness: what still stands between this install and taking real business-purpose loans.

Two kinds of check:
- Environment checks (`environment_items`) read only the process settings. In production
  (TMAP_ENV=production) the app refuses to start while any of them is a blocker, so an install cannot
  quietly run with test cookies, a SQLite file, links printed to a console, or borrower files on the
  web server's disk.
- Business checks (`business_items`) read the company's records: approved wording, a postal address,
  verified lenders, staff second factors. They never stop the app; they are shown on the readiness
  page so the owner sees exactly what is left and where to do it.

Each item says what is wrong and what to do about it. No item ever contains a setting's value: names
only, so the page and the startup error are safe to show and to log.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import Session

BLOCKER, WARNING, OK = "blocker", "warning", "ok"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}


@dataclass(frozen=True)
class Item:
    key: str
    status: str          # blocker | warning | ok
    title: str
    detail: str = ""     # what is wrong and what to do; empty when ok
    where: str = ""      # the admin page that fixes it, if any


def is_production(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return env.get("TMAP_ENV", "").strip().lower() == "production"


def _fernet_ok(key: str) -> bool:
    from cryptography.fernet import Fernet
    try:
        Fernet(key)
        return True
    except (ValueError, TypeError):
        return False


def environment_items(env: Mapping[str, str] | None = None) -> list[Item]:
    env = os.environ if env is None else env
    out: list[Item] = []

    def add(key, ok, title, detail, severity=BLOCKER):
        out.append(Item(key, OK if ok else severity, title, "" if ok else detail))

    db = env.get("DATABASE_URL", "")
    add("database", db.startswith(("postgresql", "postgres")), "Production database",
        "DATABASE_URL must point at PostgreSQL. A SQLite file is for a single test machine only.")

    key = env.get("TMAP_SECRET_KEY", "")
    add("secret_key", bool(key) and _fernet_ok(key), "Encryption key",
        "TMAP_SECRET_KEY must be set to a key made with `python -c \"from tmap.kernel import crypto; "
        "print(crypto.new_key())\"`, kept in the host's secret store and backed up offline. Without it "
        "borrower IDs cannot be read.")
    old = [k for k in env.get("TMAP_SECRET_KEY_OLD", "").split(",") if k]
    if old:
        add("secret_key_old", all(_fernet_ok(k) for k in old), "Earlier encryption keys",
            "TMAP_SECRET_KEY_OLD holds a value that is not a valid key.")

    add("cookies", env.get("TMAP_INSECURE_COOKIES") != "1", "Secure cookies",
        "TMAP_INSECURE_COOKIES is set. It lets sign-in cookies travel without HTTPS; remove it.")
    add("print_links", env.get("TMAP_PORTAL_PRINT_LINKS") != "1", "Sign-in links kept private",
        "TMAP_PORTAL_PRINT_LINKS is set. It writes borrowers' sign-in links to the server log; remove it.")
    add("ai_sandbox", env.get("TMAP_AI_SANDBOX") != "1", "Real AI provider",
        "TMAP_AI_SANDBOX is set, so AI suggestions are canned test text. Remove it and set APEX_URL "
        "or ANTHROPIC_API_KEY.")

    url = env.get("TMAP_PUBLIC_URL", "")
    parts = urlsplit(url) if url else None
    public_ok = bool(parts and parts.scheme == "https" and parts.hostname
                     and parts.hostname not in LOCAL_HOSTS)
    add("public_url", public_ok, "Public web address",
        "TMAP_PUBLIC_URL must be the site's https address (for example https://loans.example.com). "
        "Sign-in, unsubscribe and partner links are built from it.")

    hosts = {h.strip().lower() for h in env.get("TMAP_ALLOWED_HOSTS", "").split(",") if h.strip()}
    hosts_ok = bool(hosts) and (not public_ok or parts.hostname.lower() in hosts)
    add("allowed_hosts", hosts_ok, "Allowed host names",
        "TMAP_ALLOWED_HOSTS must list the site's host names (comma separated), including the host in "
        "TMAP_PUBLIC_URL. It stops forged Host headers from building links to another site.")

    storage = env.get("TMAP_STORAGE", "local").strip().lower() or "local"
    if storage == "s3":
        needed = ("TMAP_S3_ENDPOINT", "TMAP_S3_BUCKET", "TMAP_S3_ACCESS_KEY_ID", "TMAP_S3_SECRET_ACCESS_KEY")
        missing = [n for n in needed if not env.get(n)]
        add("storage", not missing, "Document storage",
            "TMAP_STORAGE=s3 but these are not set: " + ", ".join(missing) + ".")
    else:
        allowed = env.get("TMAP_ALLOW_LOCAL_STORAGE") == "1"
        add("storage", allowed, "Document storage",
            "Borrower documents are stored on the web server's disk. Set TMAP_STORAGE=s3 with a private "
            "bucket, or set TMAP_ALLOW_LOCAL_STORAGE=1 only if this one server's disk is encrypted and "
            "backed up.")

    live = env.get("TMAP_LIVE_MESSAGING") == "1"
    smtp = all(env.get(n) for n in ("TMAP_SMTP_HOST", "TMAP_MAIL_FROM"))
    add("email", live and smtp, "Email sending",
        "Email is in the sandbox: borrowers get no sign-in links and nothing is sent. Set the "
        "TMAP_SMTP_* settings and TMAP_MAIL_FROM, then TMAP_LIVE_MESSAGING=1.", severity=WARNING)
    sms = env.get("TMAP_TWILIO_ACCOUNT_SID") and env.get("TMAP_TWILIO_AUTH_TOKEN") and (
        env.get("TMAP_SMS_FROM") or env.get("TMAP_TWILIO_MESSAGING_SERVICE_SID"))
    add("sms", bool(live and sms), "Text messages",
        "Texts are in the sandbox. Set the TMAP_TWILIO_* settings after A2P 10DLC registration is "
        "approved, then TMAP_LIVE_MESSAGING=1.", severity=WARNING)
    return out


def startup_check(env: Mapping[str, str] | None = None) -> None:
    """In production, refuse to start while an environment blocker remains."""
    env = os.environ if env is None else env
    if not is_production(env):
        return
    blockers = [i for i in environment_items(env) if i.status == BLOCKER]
    if blockers:
        lines = "\n".join(f"- {i.title}: {i.detail}" for i in blockers)
        raise RuntimeError(f"TMAP_ENV=production but the install is not ready:\n{lines}")


def business_items(session: Session, registry, company_id: int) -> list[Item]:
    from tmap.kernel.models import Fault, User, get_setting
    from tmap.pods.access.pod import Credential
    from tmap.pods.outreach.pod import Template

    out: list[Item] = []
    compliance = registry.get("compliance")

    def add(key, ok, title, detail, where="", severity=BLOCKER):
        out.append(Item(key, OK if ok else severity, title, "" if ok else detail, where))

    add("postal_address", bool(get_setting(session, company_id, "company_postal_address")),
        "Company postal address",
        "Every marketing email must carry the company's postal address, and the site's disclosures show "
        "it. Record it in the company profile below.", "/admin/readiness#profile")

    add("bp_wording", compliance.wording(session, company_id, "business_purpose_certification") is not None,
        "Business-purpose certification wording",
        "Borrowers are signing the draft wording. Have counsel approve it, then publish it under "
        "Compliance with the key business_purpose_certification.", "/admin/compliance")

    for key, label in (("consent_email", "Email consent wording"), ("consent_sms", "Text consent wording")):
        add(key, compliance.wording(session, company_id, key) is not None, label,
            f"The site's lead form shows draft {label.lower()}. Publish the counsel-approved text under "
            f"Compliance with the key {key}.", "/admin/compliance")

    usable = [t for t in registry.get("lenders").usable_tiers(session, company_id)
              if t[1].section in ("investor", "commercial")]
    lenders = {lender.id for lender, _, _ in usable}
    add("lenders", bool(usable), "Verified investor lenders",
        "No investor or commercial lender program is verified and current, so pricing returns nothing. "
        "Verify the lenders you will use first in the lender verification queue.", "/admin/lenders")
    if usable and len(lenders) < 3:
        out[-1] = Item("lenders", WARNING, "Verified investor lenders",
                       f"Only {len(lenders)} lender(s) verified. Three or more lets pricing compare offers.",
                       "/admin/lenders")

    latest = (select(Template.key, func.max(Template.version).label("v"))
              .where(Template.company_id == company_id).group_by(Template.key).subquery())
    unapproved = session.scalar(
        select(func.count()).select_from(Template)
        .join(latest, (Template.key == latest.c.key) & (Template.version == latest.c.v))
        .where(Template.company_id == company_id, Template.approved_by.is_(None)))
    add("templates", not unapproved, "Outreach message wording",
        f"{unapproved} outreach template(s) have no named approver; live sending refuses them.",
        "/admin/outreach", severity=WARNING)

    no_factor = session.scalar(
        select(func.count()).select_from(User).outerjoin(Credential, Credential.user_id == User.id)
        .where(User.company_id == company_id, User.active.is_(True), Credential.totp_confirmed_at.is_(None)))
    add("second_factor", not no_factor, "Staff second factor",
        f"{no_factor} active staff account(s) have not set up the authenticator app.",
        "/admin/system", severity=WARNING)

    faults = session.scalar(select(func.count()).select_from(Fault).where(Fault.resolved_at.is_(None)))
    add("faults", not faults, "Open system faults",
        f"{faults} self-check fault(s) are open. Review them before taking live loans.",
        "/admin/system", severity=WARNING)
    return out
