# Copyright (c) 2026 Ankan Ghosh
# All rights reserved.

"""
Xeno CRM API — main application entry point.

Start the server:
    uvicorn app.main:app --reload --port 8000
"""

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from sqlalchemy import text

from app.database import engine, Base, ensure_performance_indexes, get_db

# Import models so Base.metadata knows about all tables
from app import models  # noqa: F401

# Import routers
from fastapi.responses import JSONResponse

from app.ai import AIUnavailable
from app.routers import (
    analytics, customers, segments, campaigns, webhooks, channel_stub,
    perf_lab, insights, datasets,
)

logger = logging.getLogger("uvicorn.error")


# ---------------------------------------------------------------------------
# Lifespan — create tables on startup
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        Base.metadata.create_all(bind=engine)
        ensure_performance_indexes()
        logger.info("Database tables created successfully.")
        
        # Verify DB connection and auto-seed if empty
        from app.database import SessionLocal
        from app.models import Customer
        from app.seed import seed
        
        db = SessionLocal()
        try:
            # Simple query to check connection
            db.execute(text("SELECT 1"))
            # Check if seeding is needed
            if db.query(Customer).count() == 0:
                logger.info("Customers table is empty. Auto-running seed data...")
                seed()
        finally:
            db.close()
            
    except Exception as e:
        logger.warning(f"Could not create tables (database may not be configured yet): {e}")
    yield


# ---------------------------------------------------------------------------
# App instance
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Xeno CRM API",
    description="AI-native Mini CRM for reaching shoppers — built for ThreadCo.",
    version="0.1.0",
    lifespan=lifespan,
)

# ---------------------------------------------------------------------------
# CORS — open for development, tighten before production
# ---------------------------------------------------------------------------
origins = [
    "http://localhost:5173", 
    "http://localhost:5174", 
    "http://localhost:3000",
    "https://thread-co-beige.vercel.app",
    "https://thethreadco.vercel.app",
]
frontend_url = os.getenv("FRONTEND_URL")
if frontend_url:
    origins.append(frontend_url)

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    # Vercel gives each preview deployment a unique subdomain. Restrict the
    # pattern to this project's preview hostname instead of allowing all
    # browser origins.
    allow_origin_regex=r"https://thread-[a-z0-9-]+-ankan00vs-projects\.vercel\.app",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Register routers
# ---------------------------------------------------------------------------
app.include_router(customers.router)
app.include_router(analytics.router)
app.include_router(segments.router)
app.include_router(campaigns.router)
app.include_router(webhooks.router)
app.include_router(channel_stub.router)
app.include_router(perf_lab.router)
app.include_router(insights.router)
app.include_router(datasets.router)


@app.exception_handler(AIUnavailable)
async def ai_unavailable_handler(request, exc):
    """The LLM being unconfigured is a 503, not a crash.

    Registered centrally so every AI-backed endpoint degrades the same way
    instead of each one needing its own try/except.
    """
    return JSONResponse(status_code=503, content={"detail": str(exc)})

# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

@app.get("/")
def health_check():
    return {"status": "ok", "service": "xeno-crm"}


@app.get("/healthz", include_in_schema=False)
def liveness_check():
    """Return process liveness without touching dependencies.

    This endpoint is deliberately inexpensive so platform checks and the
    external keep-warm job do not create database load or expose DB failures.
    Use ``/health`` when a database-readiness check is required.
    """
    return {"status": "ok", "service": "xeno-crm"}


@app.get("/health")
def db_health_check(db: Session = Depends(get_db)):
    """Health check endpoint that tests DB connectivity."""
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ok", "service": "xeno-crm", "database": "connected"}
    except Exception as e:
        return {"status": "error", "service": "xeno-crm", "database": "disconnected", "error": str(e)}
