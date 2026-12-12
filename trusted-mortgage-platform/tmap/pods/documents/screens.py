"""Staff screens for the documents pod: the checklist of a loan file, uploads, the facts read from each
document and the person's decision on each fact, waiving and adding items, rejecting a document, and a
signed, short-lived, user-bound download.

Built like the loan screens (same layout, session handling, CSRF, headers and escaping), plus these rules:
- Reading needs `leads.read`; every change needs `leads.write` (owner and processor, not viewer).
- A loan file, requirement, document or fact of another company is answered as "not found".
- An upload is read in pieces and refused as soon as it passes the size limit; only `storage.Rejected`
  text (written to be shown) is shown as is. Any other error text goes through `scrub()`.
- Money facts are stored as cents and shown as dollars. Text facts were already masked by the pod
  (long digit runs show only their last four). No fact value, quote or file content is logged here.
- A download is two steps: a POST (with CSRF) makes a signed link for the signed-in user and redirects to
  an open route that checks the link, that it was issued to this user and that the document belongs to
  this company, then sends the decrypted bytes as an attachment. Every failure there is a bare 403 or 404.
"""
from __future__ import annotations

import hmac
from typing import Callable
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from python_multipart.multipart import FormParser, parse_options_header
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from tmap.kernel import bus, storage
from tmap.pods.access.routes import COOKIE
from tmap.pods.access.screens import (HEADERS, MAX_BODY, Ctx, Raw, _first, back_link, button_form, e, redirect,
                                      shell, stamp, table, to_id)
from tmap.pods.documents.pod import Document, Fact, Requirement
from tmap.pods.documents.rules import DOC_TYPES
from tmap.pods.intake.pod import LoanFile
from tmap.pods.intake.screens import dollars, options, scrub, text_field
from tmap.pods.portal.staff_screens import section as portal_section

MESSAGES = {
    "uploaded": "File uploaded. It will be read shortly.", "waived": "Item waived.", "added": "Item added.",
    "rejected": "Document rejected.", "confirmed": "Fact confirmed.", "corrected": "Fact corrected.",
    "not_on_document": "Fact marked as not on the document.",
    "replied": "Reply sent to the borrower.", "granted": "Portal access granted.",
    "revoked": "Portal access revoked.",
    "bad_reply": "A reply must be 1 to 4000 characters.", "bad_grant": "That is not an email address.",
}
FORM_OVERHEAD = 32 * 1024  # room for the boundary lines, the CSRF field and the file name around the file
READY = ("read", "needs_review")  # documents whose facts a person may still decide


class _TooLarge(Exception):
    def __init__(self, fields: dict[str, str] | None = None):
        super().__init__()
        self.fields = fields or {}  # the text fields that arrived before the limit was hit (the CSRF token)


def show_value(kind: str, value: str | None) -> str:
    """A stored fact value as a person reads it: money in dollars, everything else as stored."""
    if value is None or value == "":
        return ""
    if kind == "money":
        try:
            return dollars(int(value)) if int(value) >= 0 else "-" + dollars(-int(value))
        except ValueError:
            return ""
    return value


async def read_upload(request: Request) -> tuple[dict[str, str], bytes | None, str]:
    """Text fields, the first file's bytes and its name. Reads at most the size limit plus one byte of
    file (and a little form framing), and raises _TooLarge as soon as the body goes past that."""
    cap = storage.MAX_BYTES + 1 + FORM_OVERHEAD
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > cap:
        raise _TooLarge
    ctype = request.headers.get("content-type", "")
    if not ctype.lower().startswith("multipart/form-data"):
        return {}, None, ""
    fields: dict[str, str] = {}
    files: list[tuple[str, bytes]] = []

    def on_field(field) -> None:
        if field.field_name is not None:
            fields.setdefault(field.field_name.decode("utf-8", "replace"), (field.value or b"").decode("utf-8", "replace"))

    def on_file(file) -> None:
        name = (file.file_name or b"").decode("utf-8", "replace")
        file.file_object.seek(0)
        files.append((name, file.file_object.read()))

    # Keep every part in memory: an unencrypted temp file of a loan document must never touch the disk.
    _, params = parse_options_header(ctype)
    boundary = params.get(b"boundary")
    if not boundary:
        return {}, None, ""
    parser = FormParser("multipart/form-data", on_field, on_file, boundary=boundary,
                        config={"MAX_MEMORY_FILE_SIZE": cap + 1})
    total = 0
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > cap:
                raise _TooLarge(fields)
            parser.write(chunk)
        parser.finalize()
    except _TooLarge:
        raise
    except Exception:  # a malformed multipart body
        return {}, None, ""
    finally:
        parser.close()
    if not files:
        return fields, None, ""
    return fields, files[0][1], files[0][0]


def build_documents_screens(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter(prefix="/admin")
    access, docs = registry.get("access"), registry.get("documents")

    def forbidden(ctx: Ctx, text: str = "Your role does not allow this.") -> HTMLResponse:
        return shell("Not allowed", f"<p>{e(text)}</p>" + back_link("/admin", "Back to the dashboard"),
                     ctx, status=403)

    def not_found(ctx: Ctx, what: str = "loan file") -> HTMLResponse:
        return shell("Not found", f'<p class="err" role="alert">No such {e(what)}.</p>'
                     + back_link("/admin/loans", "All loan files"), ctx, "Loans", 404)

    def bare(status: int) -> Response:
        return Response(status_code=status, headers=HEADERS)

    def authenticate(request: Request, s) -> Ctx | Response:
        found = access.authenticate(s, request.cookies.get(COOKIE))
        if found is None:
            return redirect("/admin/sign-in")
        ctx = Ctx(s, *found)
        if ctx.staff.must_enrol:
            return redirect("/admin/second-factor")
        return ctx

    def csrf_ok(ctx: Ctx, form: dict[str, str]) -> bool:
        return hmac.compare_digest(form.get("csrf_token", "").encode(), ctx.staff.csrf_token.encode())

    def get_route(path: str, permission: str, fn: Callable) -> None:
        def endpoint(request: Request):
            with session_factory() as s:
                ctx = authenticate(request, s)
                if isinstance(ctx, Response):
                    return ctx
                if not ctx.can(permission):
                    return forbidden(ctx)
                return fn(ctx, request)
        router.add_api_route(path, endpoint, methods=["GET"], response_class=HTMLResponse,
                             include_in_schema=False)

    async def read_form(request: Request, limit: int) -> dict[str, str]:
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            raise HTTPException(413, "request too large")
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > limit:
                raise HTTPException(413, "request too large")
        return _first(parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True))

    def post_route(path: str, permission: str, fn: Callable) -> None:
        def run(request: Request, form: dict[str, str]):
            with session_factory() as s:
                ctx = authenticate(request, s)
                if isinstance(ctx, Response):
                    return ctx
                if not csrf_ok(ctx, form):
                    return forbidden(ctx, "The form has expired or was not sent from this site. Reload and try again.")
                if not ctx.can(permission):
                    return forbidden(ctx)
                return fn(ctx, request, form)

        async def endpoint(request: Request):
            form = await read_form(request, MAX_BODY)
            return await run_in_threadpool(run, request, form)
        router.add_api_route(path, endpoint, methods=["POST"], response_class=HTMLResponse,
                             include_in_schema=False)

    def find_loan(ctx: Ctx, raw_id: str) -> LoanFile | None:
        loan_id = to_id(raw_id)
        loan = ctx.s.get(LoanFile, loan_id) if loan_id is not None else None
        return loan if loan is not None and loan.company_id == ctx.user.company_id else None

    def owned(ctx: Ctx, model, raw_id: str, loan: LoanFile):
        row_id = to_id(raw_id)
        row = ctx.s.get(model, row_id) if row_id is not None else None
        ok = row is not None and row.company_id == ctx.user.company_id and row.loan_file_id == loan.id
        return row if ok else None

    # -- the page ------------------------------------------------------------
    def fact_actions(ctx: Ctx, loan: LoanFile, doc: Document, f: Fact) -> Raw | str:
        if f.status != "proposed" or doc.status not in READY or not ctx.can("leads.write"):
            return ""
        base = f"/admin/loans/{loan.id}/facts/{f.id}"
        if f.proposed is None:
            return Raw(f'<form class="inline" method="post" action="{base}/confirm">{ctx.csrf()}'
                       f'<label class="hint">Value to enter<input name="value" required maxlength="100" '
                       f'autocomplete="off"></label><button class="act">Confirm this value</button></form>'
                       + button_form(ctx, f"{base}/reject", "Not on document"))
        return Raw(button_form(ctx, f"{base}/confirm", "Confirm")
                   + f'<form class="inline" method="post" action="{base}/correct">{ctx.csrf()}'
                     f'<label class="hint">Correct value<input name="value" required maxlength="100" '
                     f'autocomplete="off"></label><button class="act">Correct</button></form>'
                   + button_form(ctx, f"{base}/reject", "Not on document"))

    def fact_table(ctx: Ctx, loan: LoanFile, doc: Document, facts: list[Fact]) -> Raw:
        rows = []
        for f in facts:
            status = f.status
            if f.status in ("confirmed", "corrected") and f.value is not None:
                status += f": {show_value(f.kind, f.value)}"
            if f.confirmed_by:
                status += f" by {f.confirmed_by}"
            rows.append([f.name.replace("_", " "), show_value(f.kind, f.proposed) or "nothing read",
                         f.quote or "", status, fact_actions(ctx, loan, doc, f)])
        return table(["Fact", "Proposed value", "Quote from the document", "Status", "Decision"], rows)

    def document_block(ctx: Ctx, loan: LoanFile, doc: Document, facts: list[Fact]) -> str:
        label = DOC_TYPES.get(doc.code, {}).get("label", doc.code)
        out = (f'<div class="box" style="background:#fff;border:1px solid #d9e0e7;border-radius:.5rem;'
               f'padding:.6rem .9rem;margin:.6rem 0"><p><strong>{e(doc.filename)}</strong> '
               f'({e(label)}, {doc.size:,} bytes) - status <strong>{e(doc.status)}</strong></p>'
               f'<p class="hint">Uploaded {e(stamp(doc.uploaded_at))} by {e(doc.uploaded_by)}'
               + (f"; read by {e(doc.reader)}" if doc.reader else "") + "</p>")
        if doc.flags:
            out += ('<div role="alert" style="border:1px solid #b42318;background:#fff1f0;padding:.4rem .8rem;'
                    'border-radius:.3rem"><strong>Warnings</strong><ul>'
                    + "".join(f"<li>{e(flag)}</li>" for flag in doc.flags) + "</ul></div>")
        if doc.review_note:
            out += f'<p><strong>Review note:</strong> {e(doc.review_note)}</p>'
        if facts:
            out += fact_table(ctx, loan, doc, facts)
            if doc.status == "needs_review" and any(f.status == "proposed" and f.proposed is None for f in facts):
                out += '<p class="hint">Nothing could be read for some facts. Enter each value from the document, or mark it as not on the document.</p>'
        out += button_form(ctx, f"/admin/loans/{loan.id}/documents/{doc.id}/download", "Download")
        if ctx.can("leads.write") and doc.status != "rejected":
            out += (f'<details><summary>Reject this document</summary><form class="box" method="post" '
                    f'action="/admin/loans/{loan.id}/documents/{doc.id}/reject">{ctx.csrf()}'
                    f'<label>Reason, shown to the borrower<textarea name="reason" required maxlength="500" '
                    f'rows="2"></textarea></label><button>Reject document</button></form></details>')
        return out + "</div>"

    def documents_page(ctx: Ctx, request: Request, loan: LoanFile, error: str = "", status: int = 200):
        s, can_write = ctx.s, ctx.can("leads.write")
        reqs = docs.requirements(s, loan.id)
        all_docs = s.scalars(select(Document).where(Document.loan_file_id == loan.id)
                             .order_by(Document.id)).all()
        by_req: dict[int | None, list[Document]] = {}
        for d in all_docs:
            by_req.setdefault(d.requirement_id, []).append(d)
        facts: dict[int, list[Fact]] = {}
        for f in s.scalars(select(Fact).where(Fact.loan_file_id == loan.id).order_by(Fact.id)):
            facts.setdefault(f.document_id, []).append(f)
        key = request.query_params.get("msg", "")
        text = MESSAGES.get(key)
        body = ""
        if text and not error:
            body = (f'<p class="err" role="alert">{e(text)}</p>' if key.startswith("bad_")
                    else f'<p class="ok" role="status">{e(text)}</p>')
        if error:
            body += f'<p class="err" role="alert">{e(error)}</p>'
        body += back_link(f"/admin/loans/{loan.id}", f"Loan file {loan.id}")
        body += "<h2>Checklist</h2>"
        if not reqs:
            body += '<p class="hint">No checklist yet. It is built when the application is marked complete.</p>'
        for r in reqs:
            body += (f'<h3>{e(r.label)}</h3><p>{e("Required" if r.required else "Optional")}; status '
                     f'<strong>{e(r.status)}</strong>; needs {r.count} accepted. <span class="hint">{e(r.reason)}'
                     + (f" Note: {e(r.note)}" if r.note and r.note != r.reason else "") + "</span></p>")
            body += "".join(document_block(ctx, loan, d, facts.get(d.id, [])) for d in by_req.get(r.id, []))
            if can_write and r.status != "waived":
                body += (f'<form class="box" method="post" enctype="multipart/form-data" '
                         f'action="/admin/loans/{loan.id}/requirements/{r.id}/upload">{ctx.csrf()}'
                         f'<label>Upload a file<span class="hint">PDF, JPEG, PNG or Excel, up to '
                         f'{storage.MAX_BYTES // (1024 * 1024)} MB.</span>'
                         f'<input type="file" name="file" required></label><button>Upload</button></form>'
                         f'<details><summary>Waive this item</summary><form class="box" method="post" '
                         f'action="/admin/loans/{loan.id}/requirements/{r.id}/waive">{ctx.csrf()}'
                         f'<label>Reason<input name="reason" required maxlength="500"></label>'
                         f'<button>Waive</button></form></details>')
        loose = by_req.get(None, [])
        if loose:
            body += "<h3>Other documents</h3>" + "".join(document_block(ctx, loan, d, facts.get(d.id, [])) for d in loose)
        if can_write:
            types = [(c, d["label"]) for c, d in DOC_TYPES.items()]
            opts = "".join(f'<option value="{e(c)}">{e(label)}</option>' for c, label in types)
            body += (f'<h2>Add an item</h2><form class="box" method="post" action="/admin/loans/{loan.id}/requirements">'
                     f'{ctx.csrf()}<label>Document type<select name="code" required><option value=""></option>{opts}'
                     f'</select></label><label>Note, optional<input name="note" maxlength="500"></label>'
                     f'<button>Add to the checklist</button></form>')
        body += portal_section(ctx, registry, loan)
        return shell(f"Documents for loan file {loan.id}", body, ctx, "Loans", status)

    def page_for(ctx: Ctx, request: Request):
        loan = find_loan(ctx, request.path_params["loan_id"])
        return not_found(ctx) if loan is None else documents_page(ctx, request, loan)
    get_route("/loans/{loan_id}/documents", "leads.read", page_for)

    # -- changes -------------------------------------------------------------
    def shown(exc: Exception, form: dict) -> str:
        return str(exc) if isinstance(exc, storage.Rejected) else scrub(str(exc), form)

    def change(ctx: Ctx, request: Request, form: dict, message: str, action: Callable[[LoanFile], object],
               settle: bool = True):
        loan = find_loan(ctx, request.path_params["loan_id"])
        if loan is None:
            return not_found(ctx)
        loan_id = loan.id
        try:
            action(loan)
        except LookupError as gone:
            return not_found(ctx, str(gone))
        except ValueError as exc:
            ctx.s.rollback()
            return documents_page(ctx, request, loan_for_error(ctx, loan_id), shown(exc, form), 400)
        ctx.s.commit()
        if settle:
            bus.run_cycle(ctx.s, registry, in_request=True)
        return redirect(f"/admin/loans/{loan_id}/documents?msg={message}")

    def loan_for_error(ctx: Ctx, loan_id: int) -> LoanFile:
        return ctx.s.get(LoanFile, loan_id)

    def requirement_of(ctx, request, loan) -> Requirement:
        row = owned(ctx, Requirement, request.path_params["req_id"], loan)
        if row is None:
            raise LookupError("checklist item")
        return row

    def document_of(ctx, request, loan) -> Document:
        row = owned(ctx, Document, request.path_params["doc_id"], loan)
        if row is None:
            raise LookupError("document")
        return row

    def fact_of(ctx, request, loan) -> tuple[Fact, Document]:
        fact = owned(ctx, Fact, request.path_params["fact_id"], loan)
        if fact is None:
            raise LookupError("fact")
        return fact, ctx.s.get(Document, fact.document_id)

    def waive(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            req = requirement_of(ctx, request, loan)
            docs.waive(ctx.s, req, actor=ctx.user.email, reason=text_field(form, "reason", "Reason", 500, required=True))
        return change(ctx, request, form, "waived", action)
    post_route("/loans/{loan_id}/requirements/{req_id}/waive", "leads.write", waive)

    def add_item(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            code = form.get("code", "").strip()
            if code not in DOC_TYPES:
                raise ValueError("Choose a document type from the list.")
            note = text_field(form, "note", "Note", 500)
            docs.add_requirement(ctx.s, loan, code=code, actor=ctx.user.email, source="staff", note=note)
        return change(ctx, request, form, "added", action)
    post_route("/loans/{loan_id}/requirements", "leads.write", add_item)

    def reject_document(ctx: Ctx, request: Request, form: dict):
        def action(loan):
            doc = document_of(ctx, request, loan)
            if doc.status == "rejected":
                raise ValueError("This document is already rejected.")
            docs.reject_document(ctx.s, doc, actor=ctx.user.email,
                                 reason=text_field(form, "reason", "Reason", 500, required=True))
        return change(ctx, request, form, "rejected", action)
    post_route("/loans/{loan_id}/documents/{doc_id}/reject", "leads.write", reject_document)

    def decide(message: str, how: str) -> Callable:
        def handler(ctx: Ctx, request: Request, form: dict):
            def action(loan):
                fact, doc = fact_of(ctx, request, loan)
                if doc.status not in READY:
                    raise ValueError("This document is no longer waiting for a decision.")
                if how == "reject":
                    docs.reject_fact(ctx.s, fact, actor=ctx.user.email)
                    return
                value = text_field(form, "value", "Value", 100, required=how == "correct")
                docs.confirm_fact(ctx.s, fact, actor=ctx.user.email, value=value)
            return change(ctx, request, form, message, action)
        return handler
    post_route("/loans/{loan_id}/facts/{fact_id}/confirm", "leads.write", decide("confirmed", "confirm"))
    post_route("/loans/{loan_id}/facts/{fact_id}/correct", "leads.write", decide("corrected", "correct"))
    post_route("/loans/{loan_id}/facts/{fact_id}/reject", "leads.write", decide("not_on_document", "reject"))

    # -- upload (multipart) ---------------------------------------------------
    def upload_done(request: Request, fields: dict, data: bytes | None, filename: str, too_large: bool):
        with session_factory() as s:
            ctx = authenticate(request, s)
            if isinstance(ctx, Response):
                return ctx
            # An over-limit body is never read to its end, so its CSRF field may not have arrived; nothing
            # is changed in that case, only the refusal is shown.
            if not too_large and not csrf_ok(ctx, fields):
                return forbidden(ctx, "The form has expired or was not sent from this site. Reload and try again.")
            if not ctx.can("leads.write"):
                return forbidden(ctx)
            loan = find_loan(ctx, request.path_params["loan_id"])
            if loan is None:
                return not_found(ctx)
            req = owned(ctx, Requirement, request.path_params["req_id"], loan)
            if req is None:
                return not_found(ctx, "checklist item")
            too_large = too_large or (data is not None and len(data) > storage.MAX_BYTES)
            try:
                if too_large:
                    raise storage.Rejected(f"Files must be {storage.MAX_BYTES // (1024 * 1024)} MB or smaller.")
                if req.status == "waived":
                    raise ValueError("This item was waived. Add it again to collect a file for it.")
                if not data:
                    raise storage.Rejected("Choose a file to upload.")
                docs.upload(s, loan, data, filename=filename, actor=ctx.user.email, requirement=req)
            except ValueError as exc:  # includes storage.Rejected
                s.rollback()
                return documents_page(ctx, request, s.get(LoanFile, loan.id), shown(exc, {}), 413 if too_large else 400)
            s.commit()  # the worker reads it on its next turn
            return redirect(f"/admin/loans/{loan.id}/documents?msg=uploaded")

    async def upload(request: Request):
        # Sign-in is checked before the body is read, so an anonymous caller makes us read nothing.
        with session_factory() as s:
            gate = authenticate(request, s)
        if isinstance(gate, Response):
            return gate
        too_large, fields, data, filename = False, {}, None, ""
        try:
            fields, data, filename = await read_upload(request)
        except _TooLarge as big:
            too_large, fields = True, big.fields
        return await run_in_threadpool(upload_done, request, fields, data, filename, too_large)
    router.add_api_route("/loans/{loan_id}/requirements/{req_id}/upload", upload, methods=["POST"],
                         response_class=HTMLResponse, include_in_schema=False)

    # -- download --------------------------------------------------------------
    def make_link(ctx: Ctx, request: Request, form: dict):
        loan = find_loan(ctx, request.path_params["loan_id"])
        doc = owned(ctx, Document, request.path_params["doc_id"], loan) if loan is not None else None
        if doc is None:
            return not_found(ctx, "document")
        return redirect(f"/admin/documents/open/{storage.sign_link(doc.id, ctx.user.id)}")
    post_route("/loans/{loan_id}/documents/{doc_id}/download", "leads.read", make_link)

    def open_document(ctx: Ctx, request: Request):
        try:
            doc_id, user_id = storage.open_link(request.path_params["token"])
        except ValueError:
            return bare(403)
        if user_id != ctx.user.id:
            return bare(403)
        doc = ctx.s.get(Document, doc_id)
        if doc is None or doc.company_id != ctx.user.company_id:
            return bare(404)
        try:
            data = docs.file_bytes(doc)
        except Exception:  # a missing or altered stored file: say nothing about why
            return bare(404)
        return Response(data, media_type=doc.content_type, headers={
            "Content-Disposition": f'attachment; filename="{doc.filename}"',
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store", "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; sandbox"})
    get_route("/documents/open/{token}", "leads.read", open_document)

    return router
