import os
import sys

# Ensure workspace root and Veritas backend are in sys.path
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# Load .env file into environment
root_env = os.path.join(BASE_DIR, ".env")
if os.path.exists(root_env):
    try:
        with open(root_env, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ[k.strip()] = v.strip().strip("'\"")
    except Exception:
        pass

veritas_backend = os.path.join(BASE_DIR, "Veritas", "backend")
backend_app_dir = os.path.join(veritas_backend, "app")
if os.path.exists(veritas_backend) and veritas_backend not in sys.path:
    sys.path.insert(0, veritas_backend)

# Enable this file to also act as the 'app' namespace package for submodules
__path__ = [backend_app_dir]

from typing import List, Dict, Any, Optional
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from server.database import init_db, get_db
from server.models import VerificationRequest, TrustReport, AppealCreate, AppealResolution
from server.registry import MerchantRegistry, seed_default_registry
from server.cache_manager import CacheManager
from argus.engine import ArgusEngine
from argus.paypal_gateway import PayPalGateway
from argus.appeals import AppealsManager

# Initialize Database on startup
init_db()

# Seed default verified merchants if empty
with get_db() as conn:
    count = conn.execute("SELECT count(*) FROM merchants;").fetchone()[0]
    if count == 0:
        seed_default_registry()

app = FastAPI(
    title="VERITAS Unified Trust & Agreement Platform",
    description="Unified Gateway: ARGUS Pre-Settlement Fraud Interceptor & ACCORD Conversational Consensus Engine on PayPal Rails",
    version="2.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def add_no_cache_headers_for_ui(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if not path.startswith("/api/") or path.startswith("/api/status"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response

# -------------------------------------------------------------
# 1. CORE VERIFICATION ENDPOINTS (Called by Frontends or Accord)
# -------------------------------------------------------------
@app.post("/api/v1/checkout/verify", response_model=TrustReport, tags=["ARGUS Engine"])
def verify_checkout_intent(req: VerificationRequest):
    """
    Main verification pipeline:
    - Resolves merchant & website identity in shared registry.
    - Evaluates 7-day conditional verification cache (<2ms).
    - If cache miss: coordinates single-flight parallel multi-worker engine.
    - Returns explainable TrustReport with 3-tier risk decision.
    """
    return ArgusEngine.verify_transaction(req)

@app.post("/api/verify", response_model=TrustReport, tags=["ARGUS Engine"])
def verify_checkout_intent_legacy(req: VerificationRequest):
    return ArgusEngine.verify_transaction(req)

# -------------------------------------------------------------
# 2. PAYPAL ORDERS LIFECYCLE (Sandbox Integration)
# -------------------------------------------------------------
class OrderCreateReq(BaseModel):
    amount: float
    currency: str = "USD"
    brand_name: str = "Merchant"

class OrderActionReq(BaseModel):
    order_id: str
    merchant_id: Optional[str] = "MCH-DEFAULT"
    reason: Optional[str] = "PHISHING_DETECTED"

@app.get("/api/v1/paypal/config", tags=["PayPal"])
def get_paypal_config():
    creds = PayPalGateway.get_credentials()
    return {
        "client_id": creds["client_id"],
        "currency": "USD",
        "intent": "authorize",
        "mode": "sandbox",
        "configured": bool(creds["client_id"] and creds["client_secret"])
    }

@app.post("/api/v1/paypal/create-order", tags=["PayPal"])
def create_paypal_order(req: OrderCreateReq):
    return PayPalGateway.create_order(req.amount, req.currency, req.brand_name)

@app.post("/api/v1/paypal/authorize-order", tags=["PayPal"])
def authorize_paypal_order(req: OrderActionReq):
    return PayPalGateway.authorize_order(req.order_id)

@app.post("/api/v1/paypal/capture-order", tags=["PayPal"])
def capture_paypal_order(req: OrderActionReq):
    return PayPalGateway.capture_order(req.order_id)

@app.post("/api/v1/paypal/void-order", tags=["PayPal"])
def void_paypal_order(req: OrderActionReq):
    return PayPalGateway.void_order(req.order_id, req.merchant_id or "MCH-DEFAULT", req.reason or "SUSPICIOUS_ACTIVITY")

# -------------------------------------------------------------
# 3. GLOBAL MERCHANT TRUST REGISTRY (AG Grid Data Provider)
# -------------------------------------------------------------
@app.get("/api/v1/registry", tags=["Trust Registry"])
def get_merchant_registry():
    """Returns joined merchant-website records for AG Grid Registry table."""
    return MerchantRegistry.list_all_records()

@app.get("/api/v1/audit-log", tags=["Audit Ledger"])
def get_audit_log(limit: int = 50):
    """Returns recent transaction audits for AG Grid Audit Log table."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM audit_logs ORDER BY rowid DESC LIMIT ?;", (limit,))
        return [dict(r) for r in cursor.fetchall()]

@app.get("/api/audit-log", tags=["Audit Ledger"])
def get_audit_log_legacy():
    return get_audit_log()

# -------------------------------------------------------------
# 4. MERCHANT GRIEVANCE & APPEAL RESOLUTION
# -------------------------------------------------------------
@app.get("/api/v1/appeals", tags=["Appeals Center"])
def get_appeals():
    """Returns all appeal tickets for AG Grid Appeals Center."""
    return AppealsManager.list_appeals()

@app.post("/api/v1/appeals/submit", tags=["Appeals Center"])
def submit_appeal(req: AppealCreate):
    """Allows a restricted merchant to submit evidence and challenge an automated freeze."""
    return AppealsManager.create_appeal(req)

@app.post("/api/v1/appeals/resolve", tags=["Appeals Center"])
def resolve_appeal(req: AppealResolution):
    """Admin action to approve/reject an appeal, restoring merchant access live."""
    try:
        return AppealsManager.resolve_appeal(req)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

# -------------------------------------------------------------
# 5. CACHE MANAGEMENT & CHANGE DETECTION HOOK
# -------------------------------------------------------------
class InvalidationReq(BaseModel):
    merchant_id: str
    website_id: str
    reason: str = "MANUAL_CHANGE_DETECTED"

@app.post("/api/v1/cache/invalidate", tags=["Cache Management"])
def invalidate_cache(req: InvalidationReq):
    CacheManager.invalidate(req.merchant_id, req.website_id, req.reason)
    return {"status": "SUCCESS", "message": f"Cache invalidated for merchant {req.merchant_id}"}

# -------------------------------------------------------------
# 6. RENDER CLOUD HEALTH CHECK & POSTMAN DOWNLOADS
# -------------------------------------------------------------
@app.get("/api/v1/health", tags=["System"])
def health_check():
    return {
        "status": "HEALTHY",
        "platform": "VERITAS Unified Platform",
        "subsystems": ["ARGUS", "ACCORD"],
        "database": "SQLite WAL",
        "timestamp": os.path.exists("argus.db")
    }

@app.get("/status", tags=["System"])
@app.get("/api/status", tags=["System"])
def system_status():
    return {
        "platform": "VERITAS Unified Platform",
        "version": "2.0.0",
        "status": "ALL_SYSTEMS_ACTIVE",
        "subsystems": {
            "accord": {
                "name": "ACCORD Conversational Financial Agreements",
                "status": "ACTIVE",
                "ui": "/accord",
                "ingest_demo": "/accord/ingest"
            },
            "argus": {
                "name": "ARGUS Pre-Settlement Fraud Interceptor",
                "status": "ACTIVE",
                "ui": "/argus",
                "simulator": "/argus/simulator"
            }
        },
        "docs_url": "/docs",
        "api_v1": "/api/v1"
    }

@app.get("/api/v1/postman/collection", tags=["Postman"])
def download_postman_collection():
    collection_path = os.path.join(BASE_DIR, "postman", "argus_api_collection.json")
    if os.path.exists(collection_path):
        return FileResponse(collection_path, media_type="application/json", filename="argus_api_collection.json")
    raise HTTPException(status_code=404, detail="Postman collection file not found")

@app.get("/api/v1/postman/environment", tags=["Postman"])
def download_postman_environment():
    env_path = os.path.join(BASE_DIR, "postman", "argus_environment.json")
    if os.path.exists(env_path):
        return FileResponse(env_path, media_type="application/json", filename="argus_environment.json")
    raise HTTPException(status_code=404, detail="Postman environment file not found")

# -------------------------------------------------------------
# 7. ATTACH ACCORD, AUTH & WHATSAPP ROUTERS
# -------------------------------------------------------------
if os.path.exists(veritas_backend):
    try:
        from app.accord.router import router as accord_router
        from app.api.v1.auth import router as auth_router
        from app.api.v1.health import router as health_router
        from app.payments.router import router as payments_router, accord_payments_router
        from app.whatsapp.router import router as whatsapp_router

        # Health & Readiness
        app.include_router(health_router, prefix="/api/v1")

        # User Authentication (/api/v1/auth/login, /api/v1/auth/register, /api/v1/auth/me)
        app.include_router(auth_router, prefix="/api/v1")

        # ACCORD Ingestion & Agreement routes
        app.include_router(accord_router, prefix="/api/v1/accord", tags=["ACCORD Agreements"])
        app.include_router(accord_router, prefix="/accord/api", tags=["ACCORD Agreements"])

        # Payments & PayPal routes
        app.include_router(payments_router, prefix="/api/v1", tags=["ACCORD Payments"])
        app.include_router(accord_payments_router, prefix="/api/v1", tags=["ACCORD Payments"])

        # WhatsApp Webhook routes
        app.include_router(whatsapp_router, prefix="/api/v1/whatsapp", tags=["WhatsApp Webhooks"])
        print("[VERITAS] ACCORD, Auth, Payments, and WhatsApp routers loaded successfully.")
    except Exception as e:
        print(f"[VERITAS] Warning loading ACCORD routers: {e}")

# -------------------------------------------------------------
# 8. STATIC ASSETS & DUAL-FRONTEND MOUNTING
# -------------------------------------------------------------
dist_dir = os.path.join(BASE_DIR, "Veritas", "frontend", "dist")
assets_dir = os.path.join(dist_dir, "assets")
static_dir = os.path.join(BASE_DIR, "static")
js_dir = os.path.join(static_dir, "js")

if os.path.exists(assets_dir):
    app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")
if os.path.exists(js_dir):
    app.mount("/js", StaticFiles(directory=js_dir), name="js")

# Argus SOC Portal
@app.get("/argus", tags=["ARGUS UI"])
@app.get("/argus/simulator", tags=["ARGUS UI"])
async def serve_argus_ui():
    if os.path.exists(os.path.join(static_dir, "index.html")):
        return FileResponse(os.path.join(static_dir, "index.html"))
    return {"service": "ARGUS Fraud Interceptor", "status": "ACTIVE"}

# Veritas Unified HomePage & ACCORD React UI
@app.get("/", tags=["VERITAS UI"])
@app.get("/veritas", tags=["VERITAS UI"])
@app.get("/accord", tags=["ACCORD UI"])
@app.get("/accord/ingest", tags=["ACCORD UI"])
async def serve_veritas_react_ui():
    if os.path.exists(os.path.join(dist_dir, "index.html")):
        return FileResponse(os.path.join(dist_dir, "index.html"))
    if os.path.exists(os.path.join(static_dir, "index.html")):
        return FileResponse(os.path.join(static_dir, "index.html"))
    return {"platform": "VERITAS Unified Platform", "status": "ACTIVE"}

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    print("=" * 70)
    print("[VERITAS] STARTING UNIFIED PLATFORM")
    print("   * Subsystem 1: ACCORD  (Conversational Ingestion & Expense Splits)")
    print("   * Subsystem 2: ARGUS   (Autonomous Pre-Settlement Fraud Interceptor)")
    print(f"   * Serving on:   http://0.0.0.0:{port}")
    print(f"   * Homepage:     http://localhost:{port}/")
    print(f"   * ACCORD UI:    http://localhost:{port}/accord")
    print(f"   * ARGUS Portal: http://localhost:{port}/argus")
    print(f"   * API Docs:     http://localhost:{port}/docs")
    print("=" * 70)
    uvicorn.run(app, host="0.0.0.0", port=port)
