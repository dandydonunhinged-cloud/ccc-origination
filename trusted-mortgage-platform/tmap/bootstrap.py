"""Builds the running system: which pods exist and the first company."""
from __future__ import annotations

from sqlalchemy import select

import tmap.kernel.ai as _ai_tables  # registers the AI call log table
_ = _ai_tables
from tmap.kernel.db import Base
from tmap.kernel.messaging import connector_from_env, smtp_from_env
from tmap.kernel.models import Company
from tmap.kernel.pod import Registry
from tmap.kernel.sentinel import KernelPod
from tmap.pods.access.pod import AccessPod
from tmap.pods.capture.pod import CapturePod
from tmap.pods.compliance.pod import CompliancePod
from tmap.pods.crm.pod import CrmPod
from tmap.pods.intake.pod import IntakePod
from tmap.pods.lenders.pod import LendersPod
from tmap.pods.pricing.pod import PricingPod
from tmap.pods.documents.pod import DocumentsPod
from tmap.pods.underwriting.consumer import UnderwritingConsumerPod
from tmap.pods.disclosures.pod import DisclosuresPod
from tmap.pods.underwriting.pod import UnderwritingInvestorPod
from tmap.pods.portal.pod import PortalPod
from tmap.pods.closing.pod import ClosingPod
from tmap.pods.funding.pod import FundingPod
from tmap.pods.comp.pod import CompPod
from tmap.pods.postclose.pod import PostClosePod
from tmap.pods.partners.pod import PartnersPod
from tmap.pods.reporting.pod import ReportingPod
from tmap.pods.submission.pod import SubmissionPod
from tmap.pods.outreach.pod import OutreachPod
from tmap.pods.prospecting.pod import ProspectingPod
from tmap.pods.site.pod import SitePod

DEFAULT_COMPANY = ("tmat", "Trusted Mortgage Advisors of Texas")


def build_registry(env=None) -> Registry:
    """Sandbox senders unless TMAP_LIVE_MESSAGING=1 and the sender's own variables are all set."""
    registry = Registry()
    connector, mailer = connector_from_env(env), smtp_from_env(env)
    for pod in (KernelPod(), AccessPod(), CapturePod(), CrmPod(), CompliancePod(), OutreachPod(connector),
                ProspectingPod(), SitePod(), LendersPod(), IntakePod(), PricingPod(), DocumentsPod(),
                UnderwritingInvestorPod(), UnderwritingConsumerPod(), DisclosuresPod(), PortalPod(mailer), SubmissionPod(),
                ClosingPod(), FundingPod(), CompPod(), PostClosePod(), PartnersPod(mailer), ReportingPod()):
        registry.register(pod)
    problems = registry.validate()
    if problems:
        raise RuntimeError("pod wiring is broken: " + "; ".join(problems))
    return registry


def init_db(engine) -> None:
    """Bring the database to the current schema.

    A throwaway in-memory database (the tests) is built straight from the models, which is
    faster; anything that keeps data is migrated, so existing loan files are never rebuilt.
    """
    if engine.url.drivername.startswith("sqlite") and engine.url.database in (None, "", ":memory:"):
        Base.metadata.create_all(engine)
        return
    from tmap.kernel import migrate
    migrate.upgrade(engine)


def ensure_company(session, slug: str = DEFAULT_COMPANY[0], name: str = DEFAULT_COMPANY[1]) -> Company:
    company = session.scalars(select(Company).where(Company.slug == slug)).one_or_none()
    if company is None:
        company = Company(slug=slug, name=name)
        session.add(company)
        session.commit()
    return company
