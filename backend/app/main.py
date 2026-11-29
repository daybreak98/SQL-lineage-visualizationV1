import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware

from app.api.health_controller import router as health_router
from app.api.analyze_controller import router as analyze_router
from app.api.metadata_controller import router as metadata_router
from app.api.format_controller import router as format_router
from app.api.subfield_controller import router as subfield_router
from app.db.sqlite import run_migrations
from app.middleware.local_delivery import LocalDeliveryGuardMiddleware

app = FastAPI(title="SQL Lineage Workbench", version="0.3.0-c09")
_etl_scope_setting = os.environ.get("SUBFIELD_ETL_WRITE_SCOPE")
# Automatic write scope is on by default; an explicit 0 rolls it back.
# Preserve the prior opt-in for the separate manual selected-root lane.
app.state.etl_write_scope_enabled = _etl_scope_setting in (None, "1")
app.state.etl_write_scope_explicitly_enabled = _etl_scope_setting == "1"
app.state.a02_joint_review_enabled = os.environ.get("SUBFIELD_A02_JOINT_REVIEW", "1") == "1"

run_migrations()

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^http://(127\.0\.0\.1|localhost)(:\d+)?$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["127.0.0.1", "localhost", "testserver"],
)
app.add_middleware(LocalDeliveryGuardMiddleware)

app.include_router(health_router, prefix="/api")
app.include_router(analyze_router, prefix="/api")
app.include_router(metadata_router, prefix="/api")
app.include_router(format_router, prefix="/api")
app.include_router(subfield_router, prefix="/api")
