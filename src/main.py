"""TableLift backend: PDF-to-Excel micro-SaaS + ChatGPT plugin host.

Run locally from the project root:
    .venv/bin/uvicorn src.main:app --reload --port 8000

Endpoints:
    GET  /health                          liveness check
    GET  /                                landing page (informational pricing; Stripe buttons live HERE, never in ChatGPT)
    POST /convert                         multipart PDF upload -> xlsx/csv/json download
    POST /billing/checkout                create a Stripe Checkout Session for Pro
    POST /billing/webhook                 Stripe webhook (provisions / revokes Pro)
    GET  /billing/status?email=           account tier + quota (for the site)
    GET  /.well-known/openai-apps-challenge  domain verification for the plugin's MCP URL
    /mcp                                  MCP streamable-HTTP endpoint (what the ChatGPT plugin calls)
"""
from __future__ import annotations

import io
import os

import pdfplumber
from fastapi import FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from . import accounts, ai_extractor, stripe_billing
from .accounts import AIQuotaError, QuotaExceededError
from .ai_extractor import AIDisabledError, AIExtractionError, convert_pdf_ai
from .converter import (
    InvalidPDFError,
    PageLimitError,
    ScannedPDFError,
    convert_pdf,
)
from .pdf_tool import mcp

APP_VERSION = "0.2.0"
CHALLENGE_TOKEN = os.environ.get("OPENAI_APPS_CHALLENGE_TOKEN", "")

app = FastAPI(title="TableLift", version=APP_VERSION)
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "templates"))

# The ChatGPT plugin talks to the MCP tool over HTTPS here.
app.mount("/mcp", mcp.streamable_http_app())


@app.get("/health")
def health():
    return {"ok": True, "service": "tablelift", "version": APP_VERSION}


@app.get("/", response_class=HTMLResponse)
def landing(request: Request):
    return templates.TemplateResponse(
        request,
        "index.html",
        {"billing_configured": stripe_billing.is_configured()},
    )


@app.get("/robots.txt")
def robots():
    # AEO: let Meta's search indexer (meta-webindexer) cite TableLift in
    # Meta AI answers. Verified against Meta's published crawler docs.
    return Response(
        content="User-agent: meta-webindexer\nAllow: /\n\nUser-agent: *\nAllow: /\n",
        media_type="text/plain",
    )


@app.get("/.well-known/openai-apps-challenge")
def openai_domain_challenge():
    # OpenAI issues a token per domain when you register the production MCP URL.
    # Paste it into OPENAI_APPS_CHALLENGE_TOKEN and this endpoint serves it.
    if not CHALLENGE_TOKEN:
        raise HTTPException(status_code=404, detail="Domain verification not configured yet.")
    return Response(content=CHALLENGE_TOKEN, media_type="text/plain")


def _resolve_email(header_email: str | None, form_email: str | None) -> str:
    email = (header_email or form_email or "").strip()
    if not email:
        raise HTTPException(
            status_code=400,
            detail="Email is required (X-Account-Email header or 'email' field) for the free tier quota.",
        )
    return email


@app.post("/convert")
async def convert(
    file: UploadFile = File(...),
    email: str | None = Form(None),
    x_account_email: str | None = Header(None, alias="X-Account-Email"),
    output_format: str = Query("xlsx", pattern="^(xlsx|csv|json)$"),
):
    """Upload a PDF, get back a spreadsheet. Free tier: 5/day, 10 pages/file."""
    user_email = _resolve_email(x_account_email, email)

    pdf_bytes = await file.read()
    if not pdf_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    # Page count first, so quota + page-limit checks run before extraction.
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            n_pages = len(pdf.pages)
    except Exception:
        raise HTTPException(status_code=400, detail="Could not read this file as a PDF.")

    try:
        acct = accounts.check_and_record(user_email, n_pages)
    except QuotaExceededError as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    _, page_cap = accounts.tier_limits(acct)
    ai_used = False
    try:
        file_bytes, ext, pages, tables = convert_pdf(
            pdf_bytes, max_pages=page_cap, output_format=output_format
        )
    except ScannedPDFError as exc:
        # Scanned / image-only PDF: fall back to AI extraction when configured.
        if not ai_extractor.ai_enabled():
            raise HTTPException(status_code=422, detail=str(exc))
        try:
            included_fit, overage_fit = accounts.check_ai_quota(user_email, n_pages)
        except AIQuotaError as qexc:
            raise HTTPException(status_code=402, detail=str(qexc))
        try:
            file_bytes, ext, pages, tables = convert_pdf_ai(
                pdf_bytes, max_pages=page_cap, output_format=output_format
            )
        except AIDisabledError as dexc:
            raise HTTPException(status_code=503, detail=str(dexc))
        except AIExtractionError as aexc:
            raise HTTPException(status_code=502, detail=str(aexc))
        # Record only after success: failed model calls never burn quota.
        accounts.record_ai_usage(user_email, included_fit, overage_fit)
        ai_used = True
    except (InvalidPDFError, PageLimitError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        raise HTTPException(status_code=500, detail="Conversion failed. Please try a different file.")

    stem = os.path.splitext(file.filename or "document")[0] or "document"
    filename = f"{stem}.{ext}"
    media = {
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "csv": "text/csv",
        "json": "application/json",
    }[ext]

    if ext == "json":
        return JSONResponse(content={
            "filename": filename,
            "pages": pages,
            "tables_extracted": tables,
            "data": file_bytes.decode("utf-8"),
        })

    return Response(
        content=file_bytes,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Pages": str(pages),
            "X-Tables": str(tables),
            "X-AI-Extracted": "true" if ai_used else "false",
        },
    )


@app.post("/billing/checkout")
async def billing_checkout(request: Request):
    """Start a Stripe Checkout Session for the Pro subscription. Website only."""
    if not stripe_billing.is_configured():
        raise HTTPException(
            status_code=503,
            detail="Billing is not configured yet (STRIPE_SECRET_KEY / STRIPE_PRICE_ID).",
        )
    body = await request.json()
    email = (body.get("email") or "").strip()
    if "@" not in email:
        raise HTTPException(status_code=400, detail="A valid email is required.")
    try:
        url = stripe_billing.create_checkout_session(email)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not start checkout: {exc}")
    return {"url": url}


@app.post("/billing/webhook")
async def billing_webhook(request: Request):
    """Stripe webhook: provisions Pro on successful checkout, revokes on cancel."""
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")
    try:
        event = stripe_billing.verify_webhook_event(payload, sig)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")

    etype = event.get("type", "")
    data = event.get("data", {}).get("object", {}) or {}

    if etype == "checkout.session.completed":
        email = data.get("customer_email") or data.get("customer_details", {}).get("email")
        customer = data.get("customer")
        if email:
            accounts.set_pro(email, stripe_customer_id=customer)
    elif etype == "customer.subscription.deleted":
        customer = data.get("customer")
        if customer:
            # Find the account by stripe customer id and downgrade.
            from .accounts import _load_store, _norm  # local import: internal helper

            for key, raw in _load_store().items():
                if raw.get("stripe_customer_id") == customer:
                    accounts.cancel_pro(_norm(key))
                    break

    return {"received": True}


@app.get("/billing/status")
def billing_status(email: str = Query(...)):
    try:
        acct = accounts.get_account(email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    remaining, cap = accounts.remaining_today(email)
    _, page_cap = accounts.tier_limits(acct)
    status = {
        "email": acct.email,
        "plan": "pro" if acct.is_pro else "free",
        "conversions_remaining_today": remaining,
        "conversions_per_day": cap,
        "max_pages_per_file": page_cap,
        "ai_configured": ai_extractor.ai_enabled(),
    }
    status.update(accounts.ai_status(email))
    return status
