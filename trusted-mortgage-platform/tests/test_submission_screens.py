import pytest
from sqlalchemy import select

from tmap.kernel.models import Company
from tmap.pods.submission.pod import Submission

from .test_admin_screens import csrf, login
from .test_submission import env as submission_env, ready_file  # noqa: F401
from .test_underwriting import completed
from .test_underwriting_screens import client, env, make_user, owner, post, signed_in, viewer  # noqa: F401


def page_url(loan):
    return f"/admin/loans/{loan.id}/submission"


@pytest.fixture
def subp(registry):
    return registry.get("submission")


@pytest.fixture
def ready(session, registry, company):
    return ready_file(session, registry, company)


def only_sub(session):
    session.expire_all()
    return session.scalars(select(Submission)).one()


def test_blockers_are_listed_and_there_is_no_submit_form(signed_in, session, registry, company):
    loan = completed(session, registry, company)  # underwriting is not ready
    r = signed_in.get(page_url(loan))
    assert r.status_code == 200 and "Not yet:" in r.text
    assert "Underwriting decision is" in r.text and "Open condition: Purchase contract" in r.text
    assert "action=\"" + page_url(loan) + "/submit\"" not in r.text
    # A direct post is refused by the pod and shown as a message, not an error page.
    r = post(signed_in, page_url(loan) + "/submit", channel="email")
    assert r.status_code == 400 and "Cannot submit" in r.text


def test_consumer_file_is_blocked_with_the_reason(signed_in, session, registry, company):
    loan = registry.get("intake").start(session, company.id, section="consumer", actor="owner",
                                        borrower={"full_name": "Sam Home", "email": "sam@example.com"})
    session.commit()
    r = signed_in.get(page_url(loan))
    assert r.status_code == 200 and "The application is not completed" in r.text
    assert 'action="' + page_url(loan) + '/submit"' not in r.text


def test_submit_respond_condition_and_withdraw(signed_in, session, subp, ready):
    page = signed_in.get(page_url(ready)).text
    assert "Nothing blocks this file" in page and f'action="{page_url(ready)}/submit"' in page
    assert "lender_portal" in page and 'name="lender_loan_number"' in page
    assert post(signed_in, page_url(ready) + "/submit", channel="carrier pigeon").status_code == 400
    r = post(signed_in, page_url(ready) + "/submit", channel="lender_portal", lender_loan_number="AC-<1001>")
    assert r.status_code == 303 and r.headers["location"].endswith("/submission?msg=submitted")
    sub = only_sub(session)
    assert sub.status == "submitted" and sub.channel == "lender_portal" and sub.submitted_by == "owner@example.com"
    page = signed_in.get(page_url(ready) + "?msg=submitted").text
    assert "Submitted to the lender." in page and "AC-&lt;1001&gt;" in page and "AC-<1001>" not in page
    assert "Active submission" in page and "via lender_portal" in page and "Submit</button>" not in page
    assert "Clear to close</button>" not in page  # not approved yet
    hidden = {"submission_id": str(sub.id)}

    # A second submit is refused while one is active; a stale submission id is refused.
    assert post(signed_in, page_url(ready) + "/submit", channel="email").status_code == 400
    assert post(signed_in, page_url(ready) + "/respond", kind="in_review", submission_id="999").status_code == 400
    r = post(signed_in, page_url(ready) + "/respond", kind="in_review", **hidden)
    assert r.status_code == 303 and only_sub(session).status == "in_review"
    # Declining needs a reason; approving needs terms.
    r = post(signed_in, page_url(ready) + "/respond", kind="suspended", note=" ", **hidden)
    assert r.status_code == 400 and "record the lender&#x27;s reason" in r.text
    r = post(signed_in, page_url(ready) + "/respond", kind="approved", rate_pct="10.5", **hidden)
    assert r.status_code == 400 and "needs the approved rate and amount" in r.text
    r = post(signed_in, page_url(ready) + "/respond", kind="approved", rate_pct="abc", amount="1", **hidden)
    assert r.status_code == 400 and "not valid numbers" in r.text
    assert only_sub(session).status == "in_review"
    r = post(signed_in, page_url(ready) + "/respond", kind="approved", rate_pct="10.75", amount="$420,000",
             term_months="360", expires="2099-01-31", note="Approved with conditions", **hidden)
    assert r.status_code == 303
    sub = only_sub(session)
    assert sub.status == "approved" and sub.approved_terms["rate_pct"] == "10.75"
    assert sub.approved_terms["amount_cents"] == 420_000_00 and sub.approved_terms["expires"] == "2099-01-31"
    page = signed_in.get(page_url(ready)).text
    assert "10.75%, $420,000.00, 360 months, expires 2099-01-31" in page
    assert "Approved with conditions" in page and "Clear to close</button>" in page

    # A lender condition is logged and reaches underwriting.
    assert post(signed_in, page_url(ready) + "/condition", code="nonsense", text="x", **hidden).status_code == 400
    assert post(signed_in, page_url(ready) + "/condition", code="survey", text=" ", **hidden).status_code == 400
    r = post(signed_in, page_url(ready) + "/condition", code="survey", text="T-47 <affidavit>", **hidden)
    assert r.status_code == 303
    page = signed_in.get(page_url(ready)).text
    assert "survey: T-47 &lt;affidavit&gt;" in page and "T-47 <affidavit>" not in page
    # Clear to close is refused while the lender's condition is open.
    r = post(signed_in, page_url(ready) + "/clear", **hidden)
    assert r.status_code == 400 and "Conditions still open" in r.text and only_sub(session).status == "approved"

    r = post(signed_in, page_url(ready) + "/withdraw", reason="  ", **hidden)
    assert r.status_code == 400 and "Reason is required." in r.text
    r = post(signed_in, page_url(ready) + "/withdraw", reason="Borrower went elsewhere", **hidden)
    assert r.status_code == 303 and r.headers["location"].endswith("msg=withdrawn")
    assert only_sub(session).status == "withdrawn"
    page = signed_in.get(page_url(ready)).text
    assert "Earlier submissions" in page and "Borrower went elsewhere" in page and "Active submission" not in page


def test_clear_to_close(signed_in, session, registry, subp, ready):
    sub = subp.submit(session, ready, actor="owner", channel="email")
    session.commit()
    hidden = {"submission_id": str(sub.id)}
    assert post(signed_in, page_url(ready) + "/clear", **hidden).status_code == 400  # not approved
    post(signed_in, page_url(ready) + "/respond", kind="approved", rate_pct="10.75", amount="400000", **hidden)
    # Closing items (appraisal, title, insurance) must be in hand before the lender can clear it.
    uw = registry.get("underwriting_investor")
    for c in uw.conditions(session, ready.id):
        if c.status == "open" and c.stage == "closing":
            uw.mark(session, c, status="cleared", actor="owner", note="done")
    session.commit()
    r = post(signed_in, page_url(ready) + "/clear", **hidden)
    assert r.status_code == 303 and r.headers["location"].endswith("msg=cleared")
    assert only_sub(session).status == "clear_to_close"
    assert "Clear to close" in signed_in.get(page_url(ready)).text


def test_csrf_is_required(signed_in, session, subp, ready):
    sub = subp.submit(session, ready, actor="owner", channel="email")
    session.commit()
    data = {"submission_id": str(sub.id), "kind": "in_review", "channel": "email", "code": "survey", "text": "x",
            "reason": "x"}
    for path in ("submit", "respond", "condition", "withdraw", "clear"):
        assert signed_in.post(f"{page_url(ready)}/{path}", data=data).status_code == 403
        assert signed_in.post(f"{page_url(ready)}/{path}", data={"csrf_token": "wrong", **data}).status_code == 403
    assert only_sub(session).status == "submitted"


def test_viewer_can_read_but_not_change(client, session, subp, viewer, ready):
    sub = subp.submit(session, ready, actor="owner", channel="email")
    session.commit()
    login(client, viewer)
    r = client.get(page_url(ready))
    assert r.status_code == 200 and "Active submission" in r.text
    assert "<form" not in r.text.replace('<form method="post" action="/admin/sign-out">', "")
    for path, data in (("submit", {"channel": "email"}), ("respond", {"kind": "in_review"}),
                       ("condition", {"code": "survey", "text": "x"}), ("withdraw", {"reason": "x"}),
                       ("clear", {})):
        assert post(client, f"{page_url(ready)}/{path}", submission_id=str(sub.id), **data).status_code == 403
    assert only_sub(session).status == "submitted"


def test_signed_out_user_is_redirected(client, ready):
    r = client.get(page_url(ready))
    assert r.status_code == 303 and r.headers["location"] == "/admin/sign-in"
    r = client.post(page_url(ready) + "/submit", data={"channel": "email"})
    assert r.status_code == 303 and r.headers["location"] == "/admin/sign-in"


def test_other_companys_file_is_not_found(signed_in, session, registry):
    other = Company(slug="other", name="Other")
    session.add(other)
    session.commit()
    foreign = registry.get("intake").start(session, other.id, section="investor", actor="t",
                                           borrower={"full_name": "Eve Other", "email": "eve@example.com",
                                                     "phone": "2145550101", "credit_score_estimate": 700})
    session.commit()
    assert signed_in.get(page_url(foreign)).status_code == 404
    assert post(signed_in, page_url(foreign) + "/submit", channel="email").status_code == 404
    assert post(signed_in, page_url(foreign) + "/withdraw", reason="x", submission_id="1").status_code == 404
