"""SQLAlchemy 2.0 database layer for the FAO WaPOR v3 FastAPI backend & Chat Assistant.

Supports SQLite out of the box for local development (`WAPOR_DATABASE_URL` unset) and
PostgreSQL in production (e.g. `WAPOR_DATABASE_URL=postgresql+psycopg://user:pass@host:5432/wapor`),
with schema managed via Alembic migrations (`alembic.ini` + `migrations/`).

Stores:
  - `study_areas`: User-defined polygons (GeoJSON, bbox, centroid, geodesic area km²/ha, CRS).
  - `analysis_jobs`: Tracked jobs, step logs, JSON results, and strict raw-WaPOR-only metadata
    (`dataset`, `period_start`, `period_end`, `source_variables_json`, `formula`, `is_derived`, `unit`).
  - `chat_messages`: Conversational assistant messages linked to areas and jobs.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Iterator
import uuid

import sqlalchemy as sa
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, JSON, String, Text, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

logger = logging.getLogger("wapor_mcp.db")

REPO_ROOT = Path(__file__).resolve().parent
DEFAULT_SQLITE_PATH = REPO_ROOT / "wapor_app.db"
ALEMBIC_INI_PATH = REPO_ROOT / "alembic.ini"
MIGRATIONS_DIR = REPO_ROOT / "migrations"


def get_database_url() -> str:
    """Resolve the SQLAlchemy database URL from `WAPOR_DATABASE_URL`, defaulting to local SQLite."""
    env_url = os.environ.get("WAPOR_DATABASE_URL", "").strip()
    if env_url:
        # Normalize Heroku/Railway-style postgres:// URLs for SQLAlchemy 2.0
        if env_url.startswith("postgres://"):
            return "postgresql+psycopg://" + env_url[len("postgres://") :]
        return env_url
    sqlite_path = DEFAULT_SQLITE_PATH.as_posix()
    return f"sqlite:///{sqlite_path}"


class Base(DeclarativeBase):
    """Declarative base for all WaPOR assistant database models."""


class StudyArea(Base):
    """Persisted user study area (polygon in WGS84 GeoJSON + geodesic metrics)."""

    __tablename__ = "study_areas"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: uuid.uuid4().hex[:16])
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    geometry_geojson: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    bbox_wgs84: Mapped[list[float]] = mapped_column(JSON, nullable=False)
    centroid_lon: Mapped[float] = mapped_column(Float, nullable=False)
    centroid_lat: Mapped[float] = mapped_column(Float, nullable=False)
    area_km2: Mapped[float] = mapped_column(Float, nullable=False)
    area_ha: Mapped[float] = mapped_column(Float, nullable=False)
    source_crs: Mapped[str] = mapped_column(String(64), nullable=False, default="EPSG:4326")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "geometry": self.geometry_geojson,
            "bbox_wgs84": self.bbox_wgs84,
            "centroid_lon": self.centroid_lon,
            "centroid_lat": self.centroid_lat,
            "area_km2": self.area_km2,
            "area_ha": self.area_ha,
            "source_crs": self.source_crs,
            "created_at_utc": _fmt_dt(self.created_at),
            "updated_at_utc": _fmt_dt(self.updated_at),
        }


class AnalysisJob(Base):
    """Persisted background analysis job, step log, results, and raw-WaPOR-only provenance metadata."""

    __tablename__ = "analysis_jobs"

    job_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    area_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("study_areas.id", ondelete="SET NULL"), nullable=True, index=True
    )
    area_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    job_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    user_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    mcp_tool_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True, default="queued")
    params_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    steps_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Explicit raw-WaPOR-only provenance metadata columns
    dataset: Mapped[str | None] = mapped_column(String(128), nullable=True)
    period_start: Mapped[str | None] = mapped_column(String(32), nullable=True)
    period_end: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_variables_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    formula: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_derived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    unit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    raster_path: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_at_ts: Mapped[float] = mapped_column(Float, nullable=False, index=True, default=time.time)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at_ts: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)

    def to_status_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "batch_id": self.batch_id,
            "area_id": self.area_id,
            "area_name": self.area_name,
            "job_type": self.job_type,
            "user_prompt": self.user_prompt,
            "mcp_tool_name": self.mcp_tool_name,
            "status": self.status,
            "created_at_utc": _fmt_dt(self.created_at),
            "completed_at_utc": _fmt_dt(self.completed_at) if self.completed_at else None,
            "steps": list(self.steps_json or []),
            "error": self.error,
            "has_result": self.result_json is not None,
            "metadata": {
                "dataset": self.dataset,
                "period_start": self.period_start,
                "period_end": self.period_end,
                "source_variables": list(self.source_variables_json or []),
                "formula": self.formula,
                "is_derived": bool(self.is_derived),
                "unit": self.unit,
            },
        }


class ChatMessage(Base):
    """Conversational assistant message linked to a study area and/or analysis job."""

    __tablename__ = "chat_messages"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: uuid.uuid4().hex[:16])
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True, default="default")
    area_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("study_areas.id", ondelete="SET NULL"), nullable=True
    )
    job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("analysis_jobs.job_id", ondelete="SET NULL"), nullable=True
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # 'user' | 'assistant'
    content: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True, default=lambda: datetime.now(timezone.utc)
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "area_id": self.area_id,
            "job_id": self.job_id,
            "role": self.role,
            "content": self.content,
            "metadata": self.metadata_json,
            "created_at_utc": _fmt_dt(self.created_at),
        }


class FieldCropConfirmation(Base):
    """Per-field user-confirmed crop label (never auto-labeled without explicit user confirmation)."""

    __tablename__ = "field_crop_confirmations"

    field_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    area_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("study_areas.id", ondelete="SET NULL"), nullable=True, index=True
    )
    field_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    crop_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    crop_name: Mapped[str] = mapped_column(String(160), nullable=False)
    confirmation_status: Mapped[str] = mapped_column(String(32), nullable=False, default="confirmed")
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirmed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    def to_dict(self) -> dict[str, Any]:
        date_only = self.confirmed_at.strftime("%Y-%m-%d") if self.confirmed_at else ""
        if self.confirmation_status == "unknown":
            display_label = f"unknown crop (marked by user on {date_only})"
        else:
            display_label = f"{self.crop_name}, confirmed by user on {date_only}"
        return {
            "field_key": self.field_key,
            "area_id": self.area_id,
            "field_name": self.field_name,
            "crop_id": self.crop_id,
            "crop_name": self.crop_name,
            "confirmation_status": self.confirmation_status,
            "notes": self.notes,
            "confirmed_at_utc": _fmt_dt(self.confirmed_at),
            "confirmed_date": date_only,
            "display_label": display_label,
        }


class Equation(Base):
    """Persisted agro-hydrological & FAO WaPOR v3 equation with explanation and source citation."""

    __tablename__ = "equations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    formula_display: Mapped[str] = mapped_column(Text, nullable=False)
    formula_engine: Mapped[str | None] = mapped_column(Text, nullable=True)
    required_wapor_vars_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    parameters_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    unit: Mapped[str] = mapped_column(String(64), nullable=False, default="dimensionless")
    description: Mapped[str] = mapped_column(Text, nullable=False)
    interpretation: Mapped[str] = mapped_column(Text, nullable=False)
    source_citation: Mapped[str] = mapped_column(Text, nullable=False)
    source_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    computable_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="formula")
    mcp_tool: Mapped[str] = mapped_column(String(128), nullable=False, default="compute_custom_formula")
    is_derived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    keywords_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=75)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "category": self.category,
            "formula_display": self.formula_display,
            "formula_engine": self.formula_engine,
            "required_wapor_vars": list(self.required_wapor_vars_json or []),
            "parameters": list(self.parameters_json or []),
            "unit": self.unit,
            "description": self.description,
            "interpretation": self.interpretation,
            "source_citation": self.source_citation,
            "source_notes": self.source_notes,
            "computable_mode": self.computable_mode,
            "mcp_tool": self.mcp_tool,
            "is_derived": bool(self.is_derived),
            "keywords": list(self.keywords_json or []),
            "priority": int(self.priority),
            "created_at_utc": _fmt_dt(self.created_at),
        }


def _fmt_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Engine, Session Factory & Migration Runner
# ---------------------------------------------------------------------------

_DB_LOCK = threading.RLock()
_ENGINE: Engine | None = None
_ENGINE_URL: str | None = None
_SESSION_FACTORY: sessionmaker[Session] | None = None


def _build_engine(db_url: str) -> Engine:
    connect_args: dict[str, Any] = {}
    kwargs: dict[str, Any] = {"future": True}
    if db_url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        kwargs["connect_args"] = connect_args
    else:
        kwargs["pool_pre_ping"] = True

    engine = create_engine(db_url, **kwargs)

    if db_url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn: Any, _connection_record: Any) -> None:
            cursor = dbapi_conn.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA busy_timeout=5000")
            finally:
                cursor.close()

    return engine


def run_migrations(db_url: str | None = None) -> None:
    """Apply Alembic migrations (`upgrade head`) against `db_url` (or `WAPOR_DATABASE_URL`)."""
    from alembic import command
    from alembic.config import Config

    target_url = db_url or get_database_url()
    if not ALEMBIC_INI_PATH.is_file() or not MIGRATIONS_DIR.is_dir():
        engine = _build_engine(target_url)
        Base.metadata.create_all(engine)
        engine.dispose()
        return

    cfg = Config(str(ALEMBIC_INI_PATH))
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", target_url.replace("%", "%%"))
    command.upgrade(cfg, "head")


def init_db(db_url: str | None = None, *, use_alembic: bool = True) -> Engine:
    """Initialize (or reconfigure) the database engine and apply migrations."""
    global _ENGINE, _ENGINE_URL, _SESSION_FACTORY
    target_url = db_url or get_database_url()
    with _DB_LOCK:
        if _ENGINE is not None and _ENGINE_URL != target_url:
            _ENGINE.dispose()
            _ENGINE = None
            _SESSION_FACTORY = None

        if _ENGINE is None:
            if target_url.startswith("sqlite:///") and not target_url.endswith(":memory:"):
                file_path = Path(target_url[len("sqlite:///") :])
                file_path.parent.mkdir(parents=True, exist_ok=True)
            if use_alembic:
                run_migrations(target_url)
            _ENGINE = _build_engine(target_url)
            if not use_alembic:
                Base.metadata.create_all(_ENGINE)
            _ENGINE_URL = target_url
            _SESSION_FACTORY = sessionmaker(bind=_ENGINE, expire_on_commit=False, class_=Session)
            try:
                seed_default_equations()
            except Exception as exc:
                logger.warning("Equation catalog seeding skipped/failed: %s", exc)
        return _ENGINE


def reset_db_engine(db_url: str | None = None) -> Engine:
    """Dispose existing engine and initialize fresh engine (primarily for automated tests)."""
    global _ENGINE, _ENGINE_URL, _SESSION_FACTORY
    with _DB_LOCK:
        if _ENGINE is not None:
            _ENGINE.dispose()
            _ENGINE = None
            _ENGINE_URL = None
            _SESSION_FACTORY = None
    return init_db(db_url=db_url, use_alembic=True)


def get_session_factory() -> sessionmaker[Session]:
    with _DB_LOCK:
        if _SESSION_FACTORY is None or _ENGINE_URL != get_database_url():
            init_db()
        assert _SESSION_FACTORY is not None
        return _SESSION_FACTORY


@contextmanager
def get_db_session() -> Iterator[Session]:
    """Context manager yielding a transactional SQLAlchemy Session."""
    factory = get_session_factory()
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Provenance Extraction & DB Job Cleanup (TTL + Max Count)
# ---------------------------------------------------------------------------


def extract_job_metadata(
    job_type: str,
    params: dict[str, Any],
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract standardized raw-WaPOR-only metadata columns from job params & result."""
    res = result or {}
    source_vars: list[str] = []
    if isinstance(res.get("source_variables"), list):
        source_vars = [str(v) for v in res["source_variables"] if v]
    elif isinstance(res.get("variable"), str) and res["variable"]:
        source_vars = [res["variable"]]
    elif isinstance(params.get("variable"), str) and params["variable"]:
        source_vars = [str(params["variable"]).strip().upper()]

    actual_period = res.get("actual_period") if isinstance(res.get("actual_period"), dict) else {}
    req_period = res.get("requested_period") if isinstance(res.get("requested_period"), dict) else {}
    period_start = (
        actual_period.get("start")
        or res.get("period_start")
        or req_period.get("start")
        or params.get("start")
    )
    period_end = (
        actual_period.get("end")
        or res.get("period_end")
        or req_period.get("end")
        or params.get("end")
    )

    is_derived = bool(
        res.get(
            "is_derived",
            job_type in ("derived", "custom_formula", "weakpoints", "growth_stages", "raster_stats", "pixel_inspect", "chart_all_pixels"),
        )
    )

    formula = res.get("formula")
    if not formula and isinstance(res.get("formulas"), dict):
        formula = "; ".join(f"{k} = {v}" for k, v in res["formulas"].items())
    if not formula and not is_derived and source_vars:
        formula = f"raw {source_vars[0]} (pixel * scale_factor + offset)"

    dataset = (
        res.get("dataset")
        or res.get("indicator_name")
        or res.get("variable")
        or (", ".join(source_vars) if source_vars else f"FAO WaPOR v3 ({job_type})")
    )
    unit = res.get("unit")
    if not unit and job_type == "growth_stages":
        unit = "mm"
    elif not unit and job_type == "weakpoints":
        inds = res.get("indicators") if isinstance(res.get("indicators"), dict) else {}
        if inds:
            first_ind = next(iter(inds.values()))
            if isinstance(first_ind, dict):
                unit = first_ind.get("unit")

    return {
        "dataset": str(dataset) if dataset else None,
        "period_start": str(period_start) if period_start else None,
        "period_end": str(period_end) if period_end else None,
        "source_variables": source_vars,
        "formula": str(formula) if formula else None,
        "is_derived": is_derived,
        "unit": str(unit) if unit else None,
    }


def prune_jobs_db(
    *,
    now_ts: float | None = None,
    ttl_seconds: float = 3600.0,
    max_jobs: int = 200,
) -> list[str]:
    """Delete expired terminal jobs (past TTL) and oldest jobs above `max_jobs` from the DB.

    Returns the list of deleted `job_id`s so callers can synchronize any in-memory cache.
    """
    now = time.time() if now_ts is None else float(now_ts)
    ttl = max(0.0, float(ttl_seconds))
    cap = max(1, int(max_jobs))
    evicted_ids: list[str] = []

    with _DB_LOCK:
        with get_db_session() as session:
            # 1. Evict completed/failed jobs older than TTL (lightweight scalar projection + atomic SQL DELETE)
            terminal_rows = (
                session.query(AnalysisJob.job_id, AnalysisJob.completed_at_ts, AnalysisJob.created_at_ts)
                .filter(AnalysisJob.status.in_(("completed", "failed")))
                .all()
            )
            expired_ids = [
                jid
                for jid, comp_ts, creat_ts in terminal_rows
                if (now - float(comp_ts if comp_ts is not None else creat_ts)) > ttl
            ]
            if expired_ids:
                session.execute(sa.delete(AnalysisJob).where(AnalysisJob.job_id.in_(expired_ids)))
                evicted_ids.extend(expired_ids)

            # 2. Enforce max_jobs cap across terminal jobs only (never evict active queued/running jobs)
            total_count = session.query(sa.func.count(AnalysisJob.job_id)).scalar() or 0
            excess = int(total_count) - cap
            if excess > 0:
                cap_victim_ids = [
                    r[0]
                    for r in (
                        session.query(AnalysisJob.job_id)
                        .filter(AnalysisJob.status.in_(("completed", "failed")))
                        .order_by(
                            sa.func.coalesce(AnalysisJob.completed_at_ts, AnalysisJob.created_at_ts).asc(),
                            AnalysisJob.created_at_ts.asc(),
                        )
                        .limit(excess)
                        .all()
                    )
                ]
                if cap_victim_ids:
                    session.execute(sa.delete(AnalysisJob).where(AnalysisJob.job_id.in_(cap_victim_ids)))
                    evicted_ids.extend(cap_victim_ids)

    return evicted_ids


# ---------------------------------------------------------------------------
# Equations Knowledge-Base Seed & Queries
# ---------------------------------------------------------------------------


def seed_default_equations() -> int:
    """Idempotently seed `DEFAULT_EQUATIONS` into the `equations` table. Returns count inserted."""
    from equations_catalog import DEFAULT_EQUATIONS

    inserted = 0
    with _DB_LOCK:
        with get_db_session() as session:
            existing_ids = {row[0] for row in session.query(Equation.id).all()}
            existing_codes = {row[0].lower() for row in session.query(Equation.code).all()}
            now = datetime.now(timezone.utc)
            for item in DEFAULT_EQUATIONS:
                if item["id"] in existing_ids or item["code"].lower() in existing_codes:
                    continue
                session.add(
                    Equation(
                        id=item["id"],
                        code=item["code"],
                        name=item["name"],
                        category=item["category"],
                        formula_display=item["formula_display"],
                        formula_engine=item.get("formula_engine"),
                        required_wapor_vars_json=list(item.get("required_wapor_vars") or []),
                        parameters_json=list(item.get("parameters") or []),
                        unit=item.get("unit") or "dimensionless",
                        description=item["description"],
                        interpretation=item.get("interpretation") or "",
                        source_citation=item["source_citation"],
                        source_notes=item.get("source_notes"),
                        computable_mode=item.get("computable_mode") or "formula",
                        mcp_tool=item.get("mcp_tool") or "compute_custom_formula",
                        is_derived=bool(item.get("is_derived", True)),
                        keywords_json=list(item.get("keywords") or []),
                        priority=int(item.get("priority", 75)),
                        created_at=now,
                    )
                )
                inserted += 1
    return inserted


def list_equations(
    *,
    query: str | None = None,
    category: str | None = None,
) -> list[dict[str, Any]]:
    """Return persisted equations ordered by priority desc, optionally filtered by query/category."""
    with get_db_session() as session:
        q_obj = session.query(Equation)
        if category and category.strip():
            q_obj = q_obj.filter(sa.func.lower(Equation.category) == category.strip().lower())
        rows = q_obj.order_by(Equation.priority.desc(), Equation.name.asc()).all()
        items = [r.to_dict() for r in rows]

    if query and query.strip():
        needle = query.strip().lower()
        filtered: list[dict[str, Any]] = []
        for it in items:
            hay = " ".join(
                [
                    it["code"],
                    it["name"],
                    it["category"],
                    it["formula_display"],
                    it["description"],
                    it["source_citation"],
                    " ".join(it.get("keywords") or []),
                    " ".join(it.get("required_wapor_vars") or []),
                ]
            ).lower()
            if needle in hay:
                filtered.append(it)
        return filtered
    return items


def get_equation(code_or_id: str) -> dict[str, Any] | None:
    """Fetch a single equation by exact `id` or case-insensitive `code`."""
    key = (code_or_id or "").strip()
    if not key:
        return None
    with get_db_session() as session:
        row = session.get(Equation, key)
        if row is None:
            row = session.query(Equation).filter(sa.func.lower(Equation.code) == key.lower()).first()
        return row.to_dict() if row is not None else None


def upsert_equation(payload: dict[str, Any]) -> dict[str, Any]:
    """Create or update an equation row in the database."""
    code = str(payload["code"]).strip()
    eq_id = str(payload.get("id") or f"eq_{code.lower().replace(' ', '_')}").strip()
    now = datetime.now(timezone.utc)
    with _DB_LOCK:
        with get_db_session() as session:
            row = session.get(Equation, eq_id)
            if row is None:
                row = session.query(Equation).filter(sa.func.lower(Equation.code) == code.lower()).first()
            if row is None:
                row = Equation(
                    id=eq_id,
                    code=code,
                    name=str(payload["name"]).strip(),
                    category=str(payload.get("category") or "Custom Equation").strip(),
                    formula_display=str(payload["formula_display"]).strip(),
                    formula_engine=payload.get("formula_engine"),
                    required_wapor_vars_json=list(payload.get("required_wapor_vars") or []),
                    parameters_json=list(payload.get("parameters") or []),
                    unit=str(payload.get("unit") or "dimensionless").strip(),
                    description=str(payload["description"]).strip(),
                    interpretation=str(payload.get("interpretation") or "").strip(),
                    source_citation=str(payload["source_citation"]).strip(),
                    source_notes=payload.get("source_notes"),
                    computable_mode=str(payload.get("computable_mode") or "formula").strip(),
                    mcp_tool=str(payload.get("mcp_tool") or "compute_custom_formula").strip(),
                    is_derived=bool(payload.get("is_derived", True)),
                    keywords_json=list(payload.get("keywords") or [code.lower()]),
                    priority=int(payload.get("priority", 75)),
                    created_at=now,
                )
                session.add(row)
            else:
                row.code = code
                row.name = str(payload["name"]).strip()
                row.category = str(payload.get("category") or row.category).strip()
                row.formula_display = str(payload["formula_display"]).strip()
                row.formula_engine = payload.get("formula_engine", row.formula_engine)
                row.required_wapor_vars_json = list(payload.get("required_wapor_vars") or row.required_wapor_vars_json)
                row.parameters_json = list(payload.get("parameters") or row.parameters_json)
                row.unit = str(payload.get("unit") or row.unit).strip()
                row.description = str(payload["description"]).strip()
                row.interpretation = str(payload.get("interpretation") or row.interpretation).strip()
                row.source_citation = str(payload["source_citation"]).strip()
                row.source_notes = payload.get("source_notes", row.source_notes)
                row.computable_mode = str(payload.get("computable_mode") or row.computable_mode).strip()
                row.mcp_tool = str(payload.get("mcp_tool") or row.mcp_tool).strip()
                row.is_derived = bool(payload.get("is_derived", row.is_derived))
                row.keywords_json = list(payload.get("keywords") or row.keywords_json)
                row.priority = int(payload.get("priority", row.priority))
            session.flush()
            return row.to_dict()


def get_field_crop_confirmation(field_key: str) -> dict[str, Any] | None:
    """Fetch persisted user-confirmed crop label for a field by `field_key` or `area_id`."""
    key = (field_key or "").strip()
    if not key:
        return None
    with get_db_session() as session:
        row = session.get(FieldCropConfirmation, key)
        if row is None:
            row = (
                session.query(FieldCropConfirmation)
                .filter(FieldCropConfirmation.area_id == key)
                .first()
            )
        return row.to_dict() if row is not None else None


def save_field_crop_confirmation(
    *,
    field_key: str,
    crop_name: str,
    crop_id: str | None = None,
    confirmation_status: str = "confirmed",
    area_id: str | None = None,
    field_name: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """Persist or update a user-confirmed crop label for a field."""
    clean_key = (field_key or "").strip()
    if not clean_key:
        raise ValueError("field_key is required.")
    status_norm = str(confirmation_status or "confirmed").strip().lower()
    if status_norm not in ("confirmed", "other", "unknown"):
        status_norm = "confirmed"
    clean_crop = "Unknown" if status_norm == "unknown" else (crop_name or "").strip()
    if not clean_crop:
        raise ValueError("crop_name is required unless confirmation_status is 'unknown'.")
    now = datetime.now(timezone.utc)
    with _DB_LOCK:
        with get_db_session() as session:
            valid_area_id = (
                area_id if (area_id and session.get(StudyArea, area_id) is not None) else None
            )
            row = session.get(FieldCropConfirmation, clean_key)
            if row is None:
                row = FieldCropConfirmation(
                    field_key=clean_key,
                    area_id=valid_area_id,
                    field_name=(field_name or "").strip() or None,
                    crop_id=(crop_id or "").strip() or None,
                    crop_name=clean_crop,
                    confirmation_status=status_norm,
                    notes=(notes or "").strip() or None,
                    confirmed_at=now,
                )
                session.add(row)
            else:
                row.area_id = valid_area_id or row.area_id
                if field_name:
                    row.field_name = field_name.strip()
                row.crop_id = (crop_id or "").strip() or None
                row.crop_name = clean_crop
                row.confirmation_status = status_norm
                row.notes = (notes or "").strip() or None
                row.confirmed_at = now
            session.flush()
            return row.to_dict()
