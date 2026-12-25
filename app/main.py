import os
import re
from pathlib import Path
from sqlalchemy.orm.attributes import flag_modified
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import re
from typing import List

from fastapi import APIRouter, FastAPI, Depends, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import auth, models, schemas
from .db import SessionLocal, engine, get_db

models.Base.metadata.create_all(bind=engine)

IST = timezone(timedelta(hours=5, minutes=30))

DEFAULT_ROLES = {
    "admin": "Administrator",
    "project_manager": "Project Manager",
    "operator_retouching": "Operator (Retouching)",
    "operator_cgi": "Operator (CGI/DTP)",
    "qc": "QC / Pre-flight",
    "client": "Client (External Reviewer)",
}

DEFAULT_COMPLEXITY_TIERS = [
    {
        "client_name": None,
        "slug": "standard",
        "label": "Standard",
        "sla_hours": 24,
        "est_hours": 2.0,
        "rate": 2500.0,
        "currency": "INR",
        "color": "emerald",
        "is_custom": False,
        "sort_order": 1,
    },
    {
        "client_name": None,
        "slug": "medium",
        "label": "Medium",
        "sla_hours": 48,
        "est_hours": 4.5,
        "rate": 5500.0,
        "currency": "INR",
        "color": "blue",
        "is_custom": False,
        "sort_order": 2,
    },
    {
        "client_name": None,
        "slug": "complex",
        "label": "Complex",
        "sla_hours": 72,
        "est_hours": 8.0,
        "rate": 10000.0,
        "currency": "INR",
        "color": "purple",
        "is_custom": False,
        "sort_order": 3,
    },
    {
        "client_name": None,
        "slug": "custom",
        "label": "Custom",
        "sla_hours": 96,
        "est_hours": 12.0,
        "rate": 0.0,
        "currency": "INR",
        "color": "amber",
        "is_custom": True,
        "sort_order": 4,
    },
]


class BulkJobAllocate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    job_ids: List[int] = Field(..., alias="jobIds")
    owner_id: int | None = Field(default=None, alias="ownerId")
    assigned_to: str = Field(..., alias="assignedTo")
    priority: str | None = None
    allocation_notes: str = Field(default="", alias="allocationNotes")


class CloneClientRateCardRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    client_name: str = Field(..., alias="clientName")
    currency: str = "INR"


def _normalize_client_name(raw: str | None) -> str | None:
    if not raw:
        return None
    clean = raw.strip()
    return clean if clean else None


def _get_role_slug(user: models.User) -> str:
    if not user or getattr(user, "role", None) is None:
        return ""
    return (user.role.name or "").strip().lower()


def require_roles(*allowed_roles: str):
    allowed = {r.strip().lower() for r in allowed_roles}

    def _checker(current_user: models.User = Depends(auth.get_current_user)) -> models.User:
        role_slug = _get_role_slug(current_user)
        if role_slug not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{role_slug or 'unknown'}' is not authorized for this action",
            )
        return current_user

    return _checker


def ensure_artwork_time_columns():
    with engine.begin() as conn:
        conn.execute(
            text("ALTER TABLE artworks ADD COLUMN IF NOT EXISTS actual_hours DOUBLE PRECISION DEFAULT 0.0")
        )
        conn.execute(
            text("ALTER TABLE artworks ADD COLUMN IF NOT EXISTS work_started_at TIMESTAMP NULL")
        )
        conn.execute(
            text("ALTER TABLE artworks ADD COLUMN IF NOT EXISTS operator_time_logs JSONB DEFAULT '{}'::jsonb")
        )
        conn.execute(
            text("ALTER TABLE artworks ADD COLUMN IF NOT EXISTS phase_time_logs JSONB DEFAULT '[]'::jsonb")
        )
        conn.execute(
            text("ALTER TABLE artworks ADD COLUMN IF NOT EXISTS version_history JSONB DEFAULT '[]'::jsonb")
        )
        conn.execute(
            text("ALTER TABLE artworks ADD COLUMN IF NOT EXISTS pins JSONB DEFAULT '[]'::jsonb")
        )
        # Client-specific rate card migration on complexity_tiers
        conn.execute(
            text("ALTER TABLE complexity_tiers ADD COLUMN IF NOT EXISTS client_name VARCHAR NULL")
        )
        conn.execute(
            text("ALTER TABLE complexity_tiers ADD COLUMN IF NOT EXISTS currency VARCHAR DEFAULT 'INR' NOT NULL")
        )
        conn.execute(
            text("ALTER TABLE complexity_tiers DROP CONSTRAINT IF EXISTS complexity_tiers_slug_key")
        )
        conn.execute(
            text("DROP INDEX IF EXISTS ix_complexity_tiers_slug")
        )
        conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_complexity_tiers_slug ON complexity_tiers (slug)")
        )
        conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_complexity_tiers_client_name ON complexity_tiers (client_name)")
        )
        conn.execute(
            text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE NOT NULL")
        )
        conn.execute(
            text("""
                CREATE TABLE IF NOT EXISTS app_settings (
                    key VARCHAR PRIMARY KEY,
                    value JSONB NOT NULL,
                    updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW()
                )
            """)
        )


def seed_roles():
    with SessionLocal() as db:
        for role_name, label in DEFAULT_ROLES.items():
            existing = (
                db.query(models.Role)
                .filter(func.lower(models.Role.name) == role_name)
                .first()
            )
            if not existing:
                db.add(models.Role(name=role_name, description=label))
            elif existing.description != label:
                existing.description = label
        db.commit()


def seed_complexity_tiers():
    with SessionLocal() as db:
        existing_defaults = (
            db.query(models.ComplexityTier)
            .filter(models.ComplexityTier.client_name.is_(None))
            .count()
        )
        if existing_defaults == 0:
            for item in DEFAULT_COMPLEXITY_TIERS:
                db.add(models.ComplexityTier(**item))
            db.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_artwork_time_columns()
    seed_roles()
    seed_complexity_tiers()
    yield


from fastapi import File, UploadFile
from fastapi.staticfiles import StaticFiles

app = FastAPI(title="Premedia Hub API", lifespan=lifespan)

UPLOADS_DIR = Path(os.getenv("UPLOADS_DIR", "/tmp/premedia_uploads"))
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=str(UPLOADS_DIR)), name="uploads")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

api = APIRouter(prefix="/api")


def _slugify(text_val: str) -> str:
    clean = re.sub(r"[^a-z0-9]+", "_", text_val.strip().lower()).strip("_")
    return clean or "tier"


def _parse_status(raw: str) -> models.ArtworkStatus:
    val = (raw or "new").strip()
    for member in models.ArtworkStatus:
        if member.value == val or member.value.lower() == val.lower():
            return member
    return models.ArtworkStatus.NEW


def _compute_shift_hours(start_utc: datetime, end_utc: datetime) -> float:
    """
    Calculates working hours in IST studio shift (09:30 - 18:30 Mon-Sat),
    automatically excluding 13:00 - 14:00 lunch break, overnight hours, and Sundays.
    """
    if not start_utc or not end_utc or end_utc <= start_utc:
        return 0.0

    start_ist = start_utc.replace(tzinfo=timezone.utc).astimezone(IST)
    end_ist = end_utc.replace(tzinfo=timezone.utc).astimezone(IST)

    total_seconds = 0.0
    cursor_day = start_ist.date()
    last_day = end_ist.date()

    while cursor_day <= last_day:
        if cursor_day.weekday() != 6:  # Exclude Sunday (6)
            morning_start = datetime(cursor_day.year, cursor_day.month, cursor_day.day, 9, 30, tzinfo=IST)
            morning_end = datetime(cursor_day.year, cursor_day.month, cursor_day.day, 13, 0, tzinfo=IST)
            afternoon_start = datetime(cursor_day.year, cursor_day.month, cursor_day.day, 14, 0, tzinfo=IST)
            afternoon_end = datetime(cursor_day.year, cursor_day.month, cursor_day.day, 18, 30, tzinfo=IST)

            for seg_start, seg_end in ((morning_start, morning_end), (afternoon_start, afternoon_end)):
                overlap_start = max(start_ist, seg_start)
                overlap_end = min(end_ist, seg_end)
                if overlap_end > overlap_start:
                    total_seconds += (overlap_end - overlap_start).total_seconds()

        cursor_day += timedelta(days=1)

    return round(total_seconds / 3600.0, 2)


def _credit_operator_hours(job: models.Artwork, session_hours: float, actor_key: str = ""):
    if session_hours <= 0:
        return
    logs = dict(job.operator_time_logs or {})
    key = (actor_key or "").strip()
    if not key:
        raw_assigned = (job.assigned_to or "").strip()
        if raw_assigned and raw_assigned.lower() != "unassigned":
            key = raw_assigned.split(",")[0].strip()
    if key:
        logs[key] = round(float(logs.get(key, 0.0)) + session_hours, 2)
        job.operator_time_logs = logs



def _determine_phase_key_and_label(job: models.Artwork) -> tuple[str, str]:
    logs = list(getattr(job, "phase_time_logs", None) or [])
    st = job.status.value if hasattr(job.status, "value") else str(job.status)
    if st == "rework":
        rework_count = sum(1 for entry in logs if str(entry.get("phaseKey", "")).startswith("rework")) + 1
        return f"rework_{rework_count}", f"Rework Pass #{rework_count}"
    if st == "qc":
        return "qc_inspection", "QC Inspection"
    if st == "review":
        return "client_proofing", "Client Proofing"
    initial_count = sum(1 for entry in logs if str(entry.get("phaseKey", "")).startswith("initial_production"))
    if initial_count == 0:
        return "initial_production", "1st Job Production (Initial)"
    return f"production_pass_{initial_count + 1}", f"Studio Pass #{initial_count + 1}"


def _pause_other_running_jobs_for_actor(db, current_job_id: int, actor_id, actor_email: str, actor_name: str, now_utc):
    candidates = (
        db.query(models.Artwork)
        .filter(
            models.Artwork.id != current_job_id,
            models.Artwork.work_started_at.isnot(None),
        )
        .all()
    )
    now_naive = now_utc.replace(tzinfo=None) if getattr(now_utc, "tzinfo", None) else now_utc
    for other in candidates:
        ws = other.work_started_at
        if ws is None:
            continue
        ws_naive = ws.replace(tzinfo=None) if getattr(ws, "tzinfo", None) else ws
        elapsed_sec = int(max(0, (now_naive - ws_naive).total_seconds()))
        auto_elapsed = round(max(0.01, elapsed_sec / 3600.0), 2) if elapsed_sec > 0 else 0.0
        _record_phase_time(other, auto_elapsed, elapsed_sec, actor_name or actor_email or "Studio", now_naive)
        other.actual_hours = round(float(other.actual_hours or 0.0) + auto_elapsed, 2)
        _credit_operator_hours(other, auto_elapsed, actor_email)
        try:
            flag_modified(other, "phase_time_logs")
            flag_modified(other, "operator_time_logs")
        except Exception:
            pass
        other.work_started_at = None

def _record_phase_time(job: models.Artwork, hours_spent: float, seconds_spent: int, actor: str, ended_at: datetime, phase_key: str = "", phase_label: str = ""):
    if hours_spent <= 0 and seconds_spent <= 0:
        return
    logs = list(getattr(job, "phase_time_logs", None) or [])
    if not phase_key or not phase_label:
        phase_key, phase_label = _determine_phase_key_and_label(job)
    started_iso = job.work_started_at.isoformat() + "Z" if getattr(job, "work_started_at", None) else None
    logs.append({
        "id": f"phase-{len(logs) + 1}-{int(ended_at.timestamp())}",
        "phaseKey": phase_key,
        "phaseLabel": phase_label,
        "hours": round(float(hours_spent), 4),
        "seconds": int(max(seconds_spent, round(float(hours_spent) * 3600))),
        "actor": actor or job.assigned_to or "Operator",
        "startedAt": started_iso,
        "endedAt": ended_at.isoformat() + "Z",
    })
    job.phase_time_logs = logs


def _get_version_history(job: models.Artwork) -> list:
    raw = getattr(job, "version_history", None)
    if isinstance(raw, list) and len(raw) > 0:
        return list(raw)
    if job.file_url:
        return [
            {
                "version": 1,
                "label": "v1",
                "fileUrl": job.file_url,
                "notes": job.notes or "Initial submission",
                "submittedBy": job.assigned_to or "Studio",
                "status": job.status.value if hasattr(job.status, "value") else str(job.status),
                "feedback": "",
                "timestamp": (job.created_at.isoformat() + "Z") if getattr(job, "created_at", None) else datetime.utcnow().isoformat() + "Z",
            }
        ]
    return []


def _record_version_submission(job: models.Artwork, file_url: str, notes: str, actor: str, now_utc: datetime):
    history = _get_version_history(job)
    if len(history) == 1 and history[0].get("stage") == "ingest" and not history[0].get("feedback"):
        history[0]["fileUrl"] = file_url or history[0].get("fileUrl", "")
        history[0]["notes"] = notes or history[0].get("notes", "")
        history[0]["submittedBy"] = actor or job.assigned_to or "Studio"
        history[0]["stage"] = "qc_submitted"
        history[0]["timestamp"] = now_utc.isoformat() + "Z"
    else:
        next_ver = len(history) + 1
        history.append(
            {
                "version": next_ver,
                "label": f"v{next_ver}",
                "fileUrl": file_url or job.file_url or "",
                "notes": notes or f"Revision v{next_ver} submitted for QC",
                "submittedBy": actor or job.assigned_to or "Studio",
                "stage": "qc_submitted",
                "feedback": "",
                "timestamp": now_utc.isoformat() + "Z",
            }
        )
    job.version_history = history


def _attach_version_feedback(job: models.Artwork, feedback_text: str, decision: str, actor: str, now_utc: datetime):
    history = _get_version_history(job)
    if not history:
        return
    latest = dict(history[-1])
    latest["feedback"] = feedback_text or latest.get("feedback", "")
    latest["decision"] = decision
    latest["reviewedBy"] = actor
    latest["reviewedAt"] = now_utc.isoformat() + "Z"
    history[-1] = latest
    job.version_history = history


def _normalize_pins(raw_pins) -> list:
    if not isinstance(raw_pins, list):
        return []
    cleaned = []
    for idx, p in enumerate(raw_pins):
        if not isinstance(p, dict):
            continue
        cleaned.append(
            {
                "id": p.get("id") or (idx + 1),
                "x": max(0, min(100, int(p.get("x", 50)))),
                "y": max(0, min(100, int(p.get("y", 50)))),
                "author": str(p.get("author") or "Client Reviewer"),
                "comment": str(p.get("comment") or "").strip(),
                "version": int(p.get("version") or 1),
                "timestamp": str(p.get("timestamp") or ""),
                "resolved": bool(p.get("resolved", False)),
                "resolvedBy": str(p.get("resolvedBy") or ""),
            }
        )
    return cleaned


def _serialize_job(job: models.Artwork) -> dict:
    data = schemas.JobResponse.model_validate(job).model_dump()
    now_utc = datetime.utcnow()
    live_session_hours = (
        _compute_shift_hours(job.work_started_at, now_utc)
        if job.work_started_at and job.status in (models.ArtworkStatus.ACTIVE, models.ArtworkStatus.REWORK)
        else 0.0
    )
    banked_hours = float(job.actual_hours or 0.0)
    versions = _get_version_history(job)
    pins_list = _normalize_pins(getattr(job, "pins", None))

    data["assignedTo"] = job.assigned_to or "Unassigned"
    data["fileUrl"] = job.file_url or ""
    data["projectCode"] = job.project_code or ""
    data["projectName"] = job.project_name or ""
    data["clientName"] = job.client_name or ""
    data["complexityTier"] = job.complexity_tier or "standard"
    data["estimatedHours"] = job.estimated_hours or 2.0
    data["actualHours"] = banked_hours
    data["liveSessionHours"] = live_session_hours
    data["effectiveActualHours"] = round(banked_hours + live_session_hours, 2)
    data["workStartedAt"] = job.work_started_at.isoformat() + "Z" if job.work_started_at else None
    data["operatorTimeLogs"] = job.operator_time_logs or {}
    data["phaseTimeLogs"] = getattr(job, "phase_time_logs", None) or []
    p_key, p_lbl = _determine_phase_key_and_label(job)
    data["activePhaseKey"] = p_key
    data["activePhaseLabel"] = p_lbl
    data["versionHistory"] = versions
    data["currentVersion"] = len(versions) if versions else 1
    data["pins"] = pins_list
    data["unresolvedPinCount"] = sum(1 for p in pins_list if not p.get("resolved"))
    data["billableAmount"] = job.billable_amount or 0.0
    data["billingStatus"] = job.billing_status or "unbilled"
    return data


@app.get("/")
def read_root():
    return {"status": "ok", "message": "Premedia Hub API is running"}


@api.get(
    "/users",
    response_model=List[schemas.UserResponse],
    dependencies=[Depends(auth.get_current_user)],
)
def get_users(db: Session = Depends(get_db)):
    return db.query(models.User).all()


@api.patch(
    "/users/{user_id}",
    response_model=schemas.UserResponse,
)
def update_user_role(
    user_id: int,
    payload: dict,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    if _get_role_slug(current_user) != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can change user roles",
        )
    target = db.query(models.User).filter(models.User.id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    new_role_slug = str((payload or {}).get("role") or "").strip().lower()
    if not new_role_slug:
        raise HTTPException(status_code=400, detail="Role slug is required")

    if target.id == current_user.id and new_role_slug != "admin":
        raise HTTPException(
            status_code=400,
            detail="You cannot remove your own Administrator role",
        )

    role_obj = (
        db.query(models.Role)
        .filter(func.lower(models.Role.name) == new_role_slug)
        .first()
    )
    if not role_obj:
        raise HTTPException(status_code=400, detail=f"Unknown role: {new_role_slug}")

    old_role_name = target.role.name if getattr(target, "role", None) else "unassigned"
    target.role_id = role_obj.id
    _append_admin_audit_log(
        db,
        current_user,
        "USER_ROLE_CHANGED",
        f"User #{target.id} ({target.email})",
        f"Changed security role from '{old_role_name}' to '{role_obj.name}'",
    )
    db.commit()
    db.refresh(target)
    return target


@api.patch("/users/{user_id}/password")
def reset_user_password(
    user_id: int,
    payload: dict,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    if _get_role_slug(current_user) != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can reset user passwords",
        )
    target = db.query(models.User).filter(models.User.id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    raw_pw = str((payload or {}).get("password") or "")
    if len(raw_pw) < 8 or len(raw_pw) > 128:
        raise HTTPException(
            status_code=400,
            detail="New password must be between 8 and 128 characters",
        )

    target.hashed_password = auth.hash_password(raw_pw)
    _append_admin_audit_log(
        db,
        current_user,
        "USER_PASSWORD_RESET",
        f"User #{target.id} ({target.email})",
        f"Administrator reset account password for {target.full_name or target.email}",
    )
    db.commit()
    return {"status": "ok", "userId": target.id}


@api.patch(
    "/users/{user_id}/status",
    response_model=schemas.UserResponse,
)
def toggle_user_suspension(
    user_id: int,
    payload: dict,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    if _get_role_slug(current_user) != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can suspend or reactivate user accounts",
        )
    target = db.query(models.User).filter(models.User.id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    if "is_active" not in (payload or {}) and "isActive" not in (payload or {}):
        raise HTTPException(status_code=400, detail="is_active boolean flag is required")

    raw_flag = payload.get("is_active") if "is_active" in payload else payload.get("isActive")
    next_active = bool(raw_flag)

    if target.id == current_user.id and not next_active:
        raise HTTPException(
            status_code=400,
            detail="You cannot suspend your own active administrator account",
        )

    target.is_active = next_active
    action_code = "USER_REACTIVATED" if next_active else "USER_SUSPENDED"
    detail_msg = (
        f"Reactivated system account for {target.full_name or target.email}"
        if next_active
        else f"Suspended system account for {target.full_name or target.email} (audit trail preserved)"
    )
    _append_admin_audit_log(
        db,
        current_user,
        action_code,
        f"User #{target.id} ({target.email})",
        detail_msg,
    )
    db.commit()
    db.refresh(target)
    return target

@api.post(
    "/users",
    response_model=schemas.UserResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(auth.require_admin_or_first_user)],
)
def create_user(user: schemas.UserCreate, db: Session = Depends(get_db)):
    existing_user = (
        db.query(models.User).filter(models.User.email == user.email).first()
    )
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered",
        )

    role_obj = (
        db.query(models.Role)
        .filter(func.lower(models.Role.name) == user.role.lower())
        .first()
    )
    if not role_obj:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Role '{user.role}' not recognized",
        )

    new_user = models.User(
        email=user.email,
        hashed_password=auth.hash_password(user.password),
        full_name=user.full_name,
        role_id=role_obj.id,
    )
    db.add(new_user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered",
        )
    db.refresh(new_user)
    return new_user


@api.post("/auth/login", response_model=schemas.LoginResponse)
def login(credentials: schemas.LoginRequest, db: Session = Depends(get_db)):
    user = auth.authenticate_user(db, credentials.email, credentials.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )
    return {"token": auth.create_access_token(user), "user": user}


# =====================================================================
# COMPLEXITY TIERS ENDPOINTS (Studio Default & Client Rate Cards)
# =====================================================================

@api.get(
    "/complexity-tiers",
    response_model=List[schemas.ComplexityTierResponse],
    dependencies=[Depends(auth.get_current_user)],
)
def get_complexity_tiers(client_name: str | None = None, db: Session = Depends(get_db)):
    clean_client = _normalize_client_name(client_name)
    query = db.query(models.ComplexityTier)
    if clean_client:
        client_rows = (
            query.filter(func.lower(models.ComplexityTier.client_name) == clean_client.lower())
            .order_by(models.ComplexityTier.sort_order.asc(), models.ComplexityTier.id.asc())
            .all()
        )
        if client_rows:
            return client_rows
        return (
            db.query(models.ComplexityTier)
            .filter(models.ComplexityTier.client_name.is_(None))
            .order_by(models.ComplexityTier.sort_order.asc(), models.ComplexityTier.id.asc())
            .all()
        )

    return (
        query.order_by(
            models.ComplexityTier.client_name.asc().nullsfirst(),
            models.ComplexityTier.sort_order.asc(),
            models.ComplexityTier.id.asc(),
        ).all()
    )


@api.post(
    "/complexity-tiers/clone-for-client",
    response_model=List[schemas.ComplexityTierResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(auth.require_admin_or_first_user)],
)
def clone_tiers_for_client(payload: CloneClientRateCardRequest, db: Session = Depends(get_db)):
    clean_client = _normalize_client_name(payload.client_name)
    if not clean_client:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Client name is required")

    existing = (
        db.query(models.ComplexityTier)
        .filter(func.lower(models.ComplexityTier.client_name) == clean_client.lower())
        .order_by(models.ComplexityTier.sort_order.asc(), models.ComplexityTier.id.asc())
        .all()
    )
    if existing:
        return existing

    defaults = (
        db.query(models.ComplexityTier)
        .filter(models.ComplexityTier.client_name.is_(None))
        .order_by(models.ComplexityTier.sort_order.asc(), models.ComplexityTier.id.asc())
        .all()
    )
    source = defaults if defaults else [
        models.ComplexityTier(**item) for item in DEFAULT_COMPLEXITY_TIERS
    ]

    created_rows = []
    for item in source:
        row = models.ComplexityTier(
            client_name=clean_client,
            slug=item.slug,
            label=item.label,
            sla_hours=item.sla_hours,
            est_hours=item.est_hours,
            rate=item.rate,
            currency=(payload.currency or "INR").strip().upper(),
            color=item.color,
            is_custom=item.is_custom,
            sort_order=item.sort_order,
        )
        db.add(row)
        created_rows.append(row)

    db.commit()
    for row in created_rows:
        db.refresh(row)
    return created_rows


@api.post(
    "/complexity-tiers",
    response_model=schemas.ComplexityTierResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(auth.require_admin_or_first_user)],
)
def create_complexity_tier(payload: schemas.ComplexityTierCreate, db: Session = Depends(get_db)):
    clean_client = _normalize_client_name(payload.client_name)
    base_slug = _slugify(payload.slug or payload.label)
    slug = base_slug
    counter = 2

    def _slug_exists(candidate: str) -> bool:
        q = db.query(models.ComplexityTier).filter(models.ComplexityTier.slug == candidate)
        if clean_client:
            q = q.filter(func.lower(models.ComplexityTier.client_name) == clean_client.lower())
        else:
            q = q.filter(models.ComplexityTier.client_name.is_(None))
        return q.first() is not None

    while _slug_exists(slug):
        slug = f"{base_slug}_{counter}"
        counter += 1

    max_order = db.query(func.max(models.ComplexityTier.sort_order)).scalar() or 0
    tier = models.ComplexityTier(
        client_name=clean_client,
        slug=slug,
        label=payload.label.strip(),
        sla_hours=max(1, int(payload.sla_hours)),
        est_hours=max(0.5, float(payload.est_hours)),
        rate=max(0.0, float(payload.rate)),
        currency=(payload.currency or "INR").strip().upper(),
        color=payload.color or "emerald",
        is_custom=bool(payload.is_custom),
        sort_order=payload.sort_order if payload.sort_order > 0 else max_order + 1,
    )
    db.add(tier)
    db.commit()
    db.refresh(tier)
    return tier


@api.patch(
    "/complexity-tiers/{tier_id}",
    response_model=schemas.ComplexityTierResponse,
    dependencies=[Depends(auth.require_admin_or_first_user)],
)
def update_complexity_tier(
    tier_id: int, payload: schemas.ComplexityTierUpdate, db: Session = Depends(get_db)
):
    tier = db.query(models.ComplexityTier).filter(models.ComplexityTier.id == tier_id).first()
    if not tier:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Complexity tier not found")

    if payload.label is not None and payload.label.strip():
        tier.label = payload.label.strip()
    if payload.sla_hours is not None:
        tier.sla_hours = max(1, int(payload.sla_hours))
    if payload.est_hours is not None:
        tier.est_hours = max(0.5, float(payload.est_hours))
    if payload.rate is not None:
        tier.rate = max(0.0, float(payload.rate))
    if payload.currency is not None and payload.currency.strip():
        tier.currency = payload.currency.strip().upper()
    if payload.color is not None:
        tier.color = payload.color
    if payload.is_custom is not None:
        tier.is_custom = payload.is_custom
    if payload.sort_order is not None:
        tier.sort_order = payload.sort_order

    db.commit()
    db.refresh(tier)
    return tier


@api.delete(
    "/complexity-tiers/{tier_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(auth.require_admin_or_first_user)],
)
def delete_complexity_tier(tier_id: int, db: Session = Depends(get_db)):
    tier = db.query(models.ComplexityTier).filter(models.ComplexityTier.id == tier_id).first()
    if not tier:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Complexity tier not found")
    if tier.client_name is None:
        default_count = (
            db.query(models.ComplexityTier)
            .filter(models.ComplexityTier.client_name.is_(None))
            .count()
        )
        if default_count <= 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="At least one Studio Default complexity tier must remain configured",
            )
    db.delete(tier)
    db.commit()
    return None


# =====================================================================
# PREMEDIA WORKFLOW / JOBS ENDPOINTS
# =====================================================================

@api.get("/jobs", dependencies=[Depends(auth.get_current_user)])
def get_jobs(db: Session = Depends(get_db)):
    jobs = db.query(models.Artwork).order_by(models.Artwork.id.desc()).all()
    return [_serialize_job(j) for j in jobs]


@api.post(
    "/jobs",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_roles("admin", "project_manager"))],
)
def create_job(job: schemas.JobCreate, db: Session = Depends(get_db)):
    due_naive = job.sla_due_date.replace(tzinfo=None) if job.sla_due_date else None
    parsed_status = _parse_status(job.status)
    now_utc = datetime.utcnow()
    initial_versions = []
    if job.file_url:
        initial_versions.append(
            {
                "version": 1,
                "label": "v1",
                "fileUrl": job.file_url,
                "notes": job.notes or "Initial brief & artwork ingested",
                "submittedBy": job.assigned_to or "Intake",
                "stage": "ingest",
                "feedback": "",
                "timestamp": now_utc.isoformat() + "Z",
            }
        )

    new_job = models.Artwork(
        title=job.title,
        file_url=job.file_url or "",
        file_size_mb=job.file_size_mb,
        status=parsed_status,
        owner_id=job.owner_id,
        assigned_to=job.assigned_to or "Unassigned",
        notes=job.notes or "",
        project_code=job.project_code or "",
        project_name=job.project_name or "",
        client_name=job.client_name or "",
        brand_name=job.brand_name or "",
        sku_code=job.sku_code or "",
        complexity_tier=job.complexity_tier or "standard",
        sla_hours=job.sla_hours,
        estimated_hours=job.estimated_hours,
        actual_hours=0.0,
        work_started_at=now_utc if parsed_status == models.ArtworkStatus.ACTIVE else None,
        operator_time_logs={},
        version_history=initial_versions,
        pins=[],
        billing_currency=job.billing_currency or "INR",
        billable_amount=job.billable_amount,
        billing_status=job.billing_status or "unbilled",
        print_process=job.print_process or "Offset Litho",
        color_profile=job.color_profile or "CMYK + Spot (Pantone)",
        trim_size=job.trim_size or "",
        bleed_mm=job.bleed_mm,
        priority=job.priority or "normal",
        sla_due_date=due_naive,
        preflight_status=job.preflight_status or "passed",
        preflight_checks=job.preflight_checks or {},
        skill_required=job.skill_required or "Packaging / Dieline",
    )
    db.add(new_job)
    db.commit()
    db.refresh(new_job)
    return _serialize_job(new_job)


@api.patch(
    "/jobs/bulk-allocate",
    dependencies=[Depends(require_roles("admin", "project_manager"))],
)
def bulk_allocate_jobs(payload: BulkJobAllocate, db: Session = Depends(get_db)):
    if not payload.job_ids:
        return []

    jobs = db.query(models.Artwork).filter(models.Artwork.id.in_(payload.job_ids)).all()
    now_utc = datetime.utcnow()
    is_unallocating = (payload.assigned_to or "").strip().lower() in ("", "unassigned", "none")

    for job in jobs:
        if job.work_started_at and job.status in (models.ArtworkStatus.ACTIVE, models.ArtworkStatus.REWORK):
            elapsed = _compute_shift_hours(job.work_started_at, now_utc)
            job.actual_hours = round(float(job.actual_hours or 0.0) + elapsed, 2)
            _credit_operator_hours(job, elapsed)
            job.work_started_at = None

        if "owner_id" in payload.model_fields_set:
            job.owner_id = payload.owner_id
        job.assigned_to = payload.assigned_to
        if payload.priority:
            job.priority = payload.priority
        if payload.allocation_notes is not None:
            job.allocation_notes = payload.allocation_notes

        if is_unallocating:
            job.status = models.ArtworkStatus.NEW
            job.work_started_at = None
        elif job.status == models.ArtworkStatus.NEW:
            job.work_started_at = None

    db.commit()
    for job in jobs:
        db.refresh(job)
    return [_serialize_job(j) for j in jobs]


@api.patch(
    "/jobs/{job_id}/allocate",
    dependencies=[Depends(require_roles("admin", "project_manager"))],
)
def allocate_job(job_id: int, payload: schemas.JobAllocate, db: Session = Depends(get_db)):
    job = db.query(models.Artwork).filter(models.Artwork.id == job_id).first()
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    now_utc = datetime.utcnow()
    is_unallocating = (payload.assigned_to or "").strip().lower() in ("", "unassigned", "none")

    if job.work_started_at and job.status in (models.ArtworkStatus.ACTIVE, models.ArtworkStatus.REWORK):
        elapsed = _compute_shift_hours(job.work_started_at, now_utc)
        job.actual_hours = round(float(job.actual_hours or 0.0) + elapsed, 2)
        _credit_operator_hours(job, elapsed)
        job.work_started_at = None

    if "owner_id" in payload.model_fields_set:
        job.owner_id = payload.owner_id
    job.assigned_to = payload.assigned_to
    if payload.complexity_tier:
        job.complexity_tier = payload.complexity_tier
    if payload.estimated_hours is not None:
        job.estimated_hours = payload.estimated_hours
    if payload.billable_amount is not None:
        job.billable_amount = payload.billable_amount
    if payload.priority:
        job.priority = payload.priority
    if payload.allocation_notes is not None:
        job.allocation_notes = payload.allocation_notes

    if is_unallocating:
        job.status = models.ArtworkStatus.NEW
        job.work_started_at = None
    elif job.status == models.ArtworkStatus.NEW:
        job.work_started_at = None

    db.commit()
    db.refresh(job)
    return _serialize_job(job)


@api.patch("/jobs/{job_id}/command")
def command_job(
    job_id: int,
    cmd: schemas.JobCommand,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    job = db.query(models.Artwork).filter(models.Artwork.id == job_id).first()
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    role_slug = _get_role_slug(current_user)
    now_utc = datetime.utcnow()
    data = cmd.payload or {}
    actor_email = data.get("logged_by") or data.get("loggedBy") or current_user.email or ""
    actor_name = current_user.full_name or actor_email or "Studio"

    # Server-side RBAC boundary checks
    if role_slug == "client":
        if (
            cmd.commandName in ("UPDATE_BILLING", "APPLY_CHANGE_ORDER")
            or "billingStatus" in data
            or "billing_status" in data
            or "billableAmount" in data
            or "billable_amount" in data
        ):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Clients cannot modify billing or commercial fees")
        if "status" in data and data["status"]:
            requested = _parse_status(data["status"])
            if requested not in (models.ArtworkStatus.APPROVED, models.ArtworkStatus.REWORK):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Client reviewers can only approve or request revisions on proofs",
                )

    if ("billingStatus" in data or "billing_status" in data or cmd.commandName == "UPDATE_BILLING") and role_slug not in (
        "admin",
        "project_manager",
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators and project managers can update billing status",
        )

    # 1. Persist pin annotations / resolution state if provided
    if "pins" in data and isinstance(data["pins"], list):
        job.pins = _normalize_pins(data["pins"])

    # 2. Handle direct session / handoff hours logging
    if "session_hours" in data or "sessionHours" in data:
        raw_session = data.get("session_hours") if "session_hours" in data else data.get("sessionHours")
        session_hrs = max(0.0, float(raw_session or 0.0))
        elapsed_sec = int((now_utc - job.work_started_at).total_seconds()) if job.work_started_at else int(round(session_hrs * 3600))
        _record_phase_time(job, session_hrs, max(0, elapsed_sec), actor_name or actor_email, now_utc)
        job.actual_hours = round(float(job.actual_hours or 0.0) + session_hrs, 2)
        _credit_operator_hours(job, session_hrs, actor_email)
        job.work_started_at = None
    elif "actual_hours" in data or "actualHours" in data:
        raw_total = data.get("actual_hours") if "actual_hours" in data else data.get("actualHours")
        new_total = max(0.0, float(raw_total or 0.0))
        delta = round(new_total - float(job.actual_hours or 0.0), 2)
        job.actual_hours = new_total
        if delta > 0:
            _credit_operator_hours(job, delta, actor_email)
        job.work_started_at = None

    incoming_file_url = data.get("file_url") or data.get("fileUrl") or ""
    incoming_notes = data.get("notes") if "notes" in data else None

    # 3. Handle status transition & zero-button shift timer lifecycle
    is_pausing_or_logging = ("session_hours" in data or "sessionHours" in data) or (
        ("workStartedAt" in data and data.get("workStartedAt") is None)
        or ("work_started_at" in data and data.get("work_started_at") is None)
    )
    if "status" in data and data["status"]:
        next_status = _parse_status(data["status"])

        if (
            next_status in (models.ArtworkStatus.QC, models.ArtworkStatus.REVIEW, models.ArtworkStatus.APPROVED)
            and job.work_started_at
            and "session_hours" not in data
            and "sessionHours" not in data
            and "actual_hours" not in data
            and "actualHours" not in data
        ):
            auto_elapsed = _compute_shift_hours(job.work_started_at, now_utc)
            elapsed_sec = int(max(0, (now_utc - job.work_started_at).total_seconds()))
            _record_phase_time(job, auto_elapsed, elapsed_sec, actor_name or actor_email, now_utc)
            job.actual_hours = round(float(job.actual_hours or 0.0) + auto_elapsed, 2)
            _credit_operator_hours(job, auto_elapsed, actor_email)
            job.work_started_at = None

        explicit_start = data.get("workStartedAt") or data.get("work_started_at")
        if cmd.commandName in ("QC_REJECT", "CLIENT_REJECT", "REJECT_TO_OPERATOR", "CLIENT_REQUEST_CHANGES") or (next_status == models.ArtworkStatus.REWORK and not explicit_start):
            job.work_started_at = None
        elif explicit_start:
            job.work_started_at = now_utc
        elif next_status == models.ArtworkStatus.ACTIVE and not job.work_started_at and not is_pausing_or_logging:
            job.work_started_at = now_utc
        elif next_status in (models.ArtworkStatus.QC, models.ArtworkStatus.REVIEW, models.ArtworkStatus.APPROVED, models.ArtworkStatus.NEW):
            job.work_started_at = None

        # Record version snapshot on QC submission
        if next_status == models.ArtworkStatus.QC or cmd.commandName == "SUBMIT_QC":
            _record_version_submission(
                job,
                incoming_file_url or job.file_url or "",
                incoming_notes or job.notes or "",
                actor_name,
                now_utc,
            )

        # Record review feedback on rejection / approval
        if cmd.commandName in ("CLIENT_REJECT", "QC_REJECT", "CLIENT_REQUEST_CHANGES") or (
            next_status == models.ArtworkStatus.REWORK and incoming_notes
        ):
            _attach_version_feedback(
                job,
                incoming_notes or "Revision requested",
                "changes_requested",
                actor_name,
                now_utc,
            )
        elif next_status == models.ArtworkStatus.APPROVED or cmd.commandName == "CLIENT_APPROVE":
            _attach_version_feedback(
                job,
                incoming_notes or "Approved for commercial release",
                "approved",
                actor_name,
                now_utc,
            )

        job.status = next_status
        if next_status == models.ArtworkStatus.APPROVED and (job.billing_status or "unbilled") == "unbilled":
            job.billing_status = "ready_to_invoice"

    # 4. Handle billing status updates (unbilled / ready_to_invoice / invoiced / paid)
    raw_billing = data.get("billing_status") or data.get("billingStatus")
    if raw_billing:
        clean_billing = str(raw_billing).strip().lower()
        if clean_billing in ("unbilled", "ready_to_invoice", "invoiced", "paid"):
            job.billing_status = clean_billing

    # 5. Handle commercial change-order billable amount adjustments (Admin / PM only)
    if "billable_amount" in data or "billableAmount" in data or cmd.commandName == "APPLY_CHANGE_ORDER":
        if role_slug not in ("admin", "project_manager"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only administrators and project managers can adjust billable amounts",
            )
        raw_amt = data.get("billable_amount") if "billable_amount" in data else data.get("billableAmount")
        if raw_amt is not None:
            job.billable_amount = max(0.0, float(raw_amt or 0.0))

    if incoming_file_url:
        job.file_url = incoming_file_url
    if incoming_notes is not None:
        job.notes = incoming_notes
    if "assigned_to" in data and data["assigned_to"]:
        job.assigned_to = data["assigned_to"]
    elif "assignedTo" in data and data["assignedTo"]:
        job.assigned_to = data["assignedTo"]
    if "priority" in data and data["priority"]:
        job.priority = data["priority"]

    # Commit-boundary invariant: if this job is now running, pause & log every other running job in DB
    if job.work_started_at is not None:
        _pause_other_running_jobs_for_actor(
            db,
            job.id,
            getattr(current_user, 'id', None),
            actor_email,
            actor_name,
            now_utc,
        )

    db.commit()
    db.refresh(job)
    return _serialize_job(job)



def _append_admin_audit_log(
    db: Session,
    actor_user: models.User,
    action: str,
    target_label: str,
    details: str,
):
    import json as _json
    row = db.execute(text("SELECT value FROM app_settings WHERE key = 'admin_audit_logs'")).fetchone()
    existing = list(row[0]) if (row and isinstance(row[0], list)) else []
    actor_name = getattr(actor_user, "full_name", None) or getattr(actor_user, "email", None) or "Administrator"
    actor_role = _get_role_slug(actor_user) or "admin"
    entry = {
        "auditId": f"ADM-{len(existing) + 1:04d}",
        "timestamp": datetime.utcnow().replace(tzinfo=timezone.utc).isoformat(),
        "actor": actor_name,
        "role": actor_role,
        "action": action,
        "targetJob": target_label,
        "details": details,
    }
    updated = ([entry] + existing)[:300]
    db.execute(
        text("""
            INSERT INTO app_settings (key, value, updated_at)
            VALUES ('admin_audit_logs', CAST(:val AS jsonb), NOW())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
        """),
        {"val": _json.dumps(updated)},
    )


@api.get("/admin/audit-logs")
def get_admin_audit_logs(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    row = db.execute(text("SELECT value FROM app_settings WHERE key = 'admin_audit_logs'")).fetchone()
    logs = list(row[0]) if (row and isinstance(row[0], list)) else []
    return {"logs": logs}


DEFAULT_RBAC_MATRIX = {
    "admin": ["intake", "allocation", "timeline", "dam", "workspace", "qc", "proofing", "billing", "analytics", "admin"],
    "project_manager": ["intake", "allocation", "timeline", "dam", "workspace", "qc", "proofing", "billing", "analytics"],
    "operator_retouching": ["workspace", "timeline", "dam"],
    "operator_cgi": ["workspace", "timeline", "dam"],
    "qc": ["qc", "proofing", "timeline", "dam"],
    "client": ["proofing", "dam"],
}
VALID_MODULE_KEYS = {"intake", "allocation", "timeline", "dam", "workspace", "qc", "proofing", "billing", "analytics", "admin"}


@api.get("/settings/rbac")
def get_rbac_matrix(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    row = db.execute(text("SELECT value FROM app_settings WHERE key = 'rbac_matrix'")).fetchone()
    if row and isinstance(row[0], dict):
        merged = {**DEFAULT_RBAC_MATRIX}
        for role_slug, mods in row[0].items():
            if isinstance(mods, list):
                merged[role_slug] = [m for m in mods if m in VALID_MODULE_KEYS]
        if "admin" not in merged.get("admin", []):
            merged["admin"] = list(dict.fromkeys(merged.get("admin", []) + ["admin"]))
        return {"matrix": merged}
    return {"matrix": DEFAULT_RBAC_MATRIX}


@api.put("/settings/rbac")
def update_rbac_matrix(
    payload: dict,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    role_slug = _get_role_slug(current_user)
    if role_slug != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can modify the RBAC permission matrix",
        )
    raw_matrix = payload.get("matrix") if isinstance(payload, dict) else None
    if not isinstance(raw_matrix, dict):
        raise HTTPException(status_code=400, detail="Invalid RBAC matrix payload")

    sanitized = {}
    for r_slug, mods in raw_matrix.items():
        if not isinstance(r_slug, str) or not isinstance(mods, list):
            continue
        cleaned = [m for m in dict.fromkeys(mods) if m in VALID_MODULE_KEYS]
        sanitized[r_slug] = cleaned

    # Prevent admin self-lockout from Admin module
    admin_mods = sanitized.get("admin", list(DEFAULT_RBAC_MATRIX["admin"]))
    if "admin" not in admin_mods:
        admin_mods.append("admin")
    sanitized["admin"] = admin_mods

    import json as _json
    db.execute(
        text("""
            INSERT INTO app_settings (key, value, updated_at)
            VALUES ('rbac_matrix', CAST(:val AS jsonb), NOW())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
        """),
        {"val": _json.dumps(sanitized)},
    )
    _append_admin_audit_log(
        db,
        current_user,
        "RBAC_MATRIX_UPDATED",
        "RBAC Security Matrix",
        "Updated module tab access permissions across system roles",
    )
    db.commit()
    return {"matrix": sanitized}


@api.get("/settings/billing-master")
def get_billing_master(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    row_clients = db.execute(
        text("SELECT value FROM app_settings WHERE key = 'client_master'")
    ).fetchone()
    row_tpl = db.execute(
        text("SELECT value FROM app_settings WHERE key = 'invoice_template'")
    ).fetchone()
    clients = row_clients[0] if row_clients and isinstance(row_clients[0], list) else []
    template = row_tpl[0] if row_tpl and isinstance(row_tpl[0], dict) else None
    return {"clients": clients, "invoiceTemplate": template}


@api.put("/settings/billing-master")
def update_billing_master(
    payload: dict,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    role_slug = _get_role_slug(current_user)
    if role_slug not in {"admin", "project_manager"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators or project managers can update Client Master or Invoice Template",
        )
    import json as _json

    if isinstance(payload.get("clients"), list):
        db.execute(
            text("""
                INSERT INTO app_settings (key, value, updated_at)
                VALUES ('client_master', CAST(:val AS jsonb), NOW())
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """),
            {"val": _json.dumps(payload["clients"])},
        )
        _append_admin_audit_log(
            db,
            current_user,
            "CLIENT_MASTER_UPDATED",
            "Client Master & Billing Registry",
            f"Saved {len(payload['clients'])} client master record(s)",
        )

    if isinstance(payload.get("invoiceTemplate"), dict):
        db.execute(
            text("""
                INSERT INTO app_settings (key, value, updated_at)
                VALUES ('invoice_template', CAST(:val AS jsonb), NOW())
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """),
            {"val": _json.dumps(payload["invoiceTemplate"])},
        )
        _append_admin_audit_log(
            db,
            current_user,
            "INVOICE_TEMPLATE_UPDATED",
            "Studio Tax Invoice Template",
            "Updated Studio Invoice Template, branding logo, and remittance details",
        )

    db.commit()
    return get_billing_master(db=db, current_user=current_user)


def _current_indian_fy() -> str:
    from datetime import datetime
    now = datetime.utcnow()
    start_yr = now.year if now.month >= 4 else now.year - 1
    end_yr = (start_yr + 1) % 100
    return f"{start_yr}-{end_yr:02d}"


@api.get("/settings/next-invoice-number")
def preview_next_invoice_number(
    doc_type: str = "INV",
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    fy = _current_indian_fy()
    prefix_key = "CN" if doc_type.upper() == "CN" else "INV"
    row = db.execute(
        text("SELECT value FROM app_settings WHERE key = 'invoice_sequence'")
    ).fetchone()
    seq_map = row[0] if row and isinstance(row[0], dict) else {}
    bucket = f"{prefix_key}:{fy}"
    next_num = int(seq_map.get(bucket, 0)) + 1
    return {
        "docType": prefix_key,
        "fy": fy,
        "sequence": next_num,
        "invoiceNumber": f"{prefix_key}/{fy}/{next_num:04d}",
    }


@api.post("/settings/next-invoice-number")
def allocate_next_invoice_number(
    payload: dict = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    role_slug = _get_role_slug(current_user)
    if role_slug not in {"admin", "project_manager"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators or project managers can allocate invoice numbers",
        )
    import json as _json
    payload = payload or {}
    prefix_key = "CN" if str(payload.get("docType", "INV")).upper() == "CN" else "INV"
    custom_prefix = str(payload.get("prefix") or f"{prefix_key}/{_current_indian_fy()}/").strip()
    fy = _current_indian_fy()
    row = db.execute(
        text("SELECT value FROM app_settings WHERE key = 'invoice_sequence'")
    ).fetchone()
    seq_map = dict(row[0]) if row and isinstance(row[0], dict) else {}
    bucket = f"{prefix_key}:{fy}"
    next_num = int(seq_map.get(bucket, 0)) + 1
    seq_map[bucket] = next_num
    db.execute(
        text("""
            INSERT INTO app_settings (key, value, updated_at)
            VALUES ('invoice_sequence', CAST(:val AS jsonb), NOW())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
        """),
        {"val": _json.dumps(seq_map)},
    )
    allocated_ref = f"{custom_prefix}{next_num:04d}" if custom_prefix.endswith(("/", "-")) else f"{custom_prefix}/{next_num:04d}"
    _append_admin_audit_log(
        db,
        current_user,
        "INVOICE_NUMBER_ALLOCATED",
        allocated_ref,
        f"Allocated sequential {prefix_key} reference {allocated_ref} (FY {fy})",
    )
    db.commit()
    return {
        "docType": prefix_key,
        "fy": fy,
        "sequence": next_num,
        "invoiceNumber": allocated_ref,
    }


@api.post("/jobs/{job_id}/proof-link")
def create_proof_share_link(
    job_id: int,
    payload: dict = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    role_slug = _get_role_slug(current_user)
    if role_slug not in {"admin", "project_manager", "qc"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators, project managers, or QC inspectors can generate client proof links",
        )
    job = db.query(models.Artwork).filter(models.Artwork.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    import json as _json
    import secrets as _secrets
    from datetime import datetime, timedelta

    payload = payload or {}
    hours = int(payload.get("expiresInHours") or 72)
    hours = max(1, min(hours, 24 * 30))
    now = datetime.utcnow()
    expires_at = now + timedelta(hours=hours)
    token = _secrets.token_urlsafe(24)

    row = db.execute(
        text("SELECT value FROM app_settings WHERE key = 'proof_share_tokens'")
    ).fetchone()
    tokens_map = dict(row[0]) if row and isinstance(row[0], dict) else {}

    # Revoke prior active tokens for the same job so only the newest link is active
    for existing_tok, meta in list(tokens_map.items()):
        if isinstance(meta, dict) and int(meta.get("jobId", 0)) == job_id and not meta.get("revoked"):
            meta["revoked"] = True
            meta["revokedReason"] = "superseded"

    tokens_map[token] = {
        "jobId": job_id,
        "createdAt": now.isoformat() + "Z",
        "expiresAt": expires_at.isoformat() + "Z",
        "createdBy": current_user.name or current_user.email,
        "revoked": False,
        "usedAt": None,
        "approvedBy": None,
    }

    db.execute(
        text("""
            INSERT INTO app_settings (key, value, updated_at)
            VALUES ('proof_share_tokens', CAST(:val AS jsonb), NOW())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
        """),
        {"val": _json.dumps(tokens_map)},
    )
    _append_admin_audit_log(
        db,
        current_user,
        "PROOF_LINK_CREATED",
        f"Job #{job_id} ({job.project_code or job.title})",
        f"Generated shareable client proofing link (expires in {hours}h)",
    )
    db.commit()
    return {
        "token": token,
        "jobId": job_id,
        "expiresAt": expires_at.isoformat() + "Z",
        "expiresInHours": hours,
    }


@api.delete("/jobs/{job_id}/proof-link")
def revoke_proof_share_link(
    job_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    role_slug = _get_role_slug(current_user)
    if role_slug not in {"admin", "project_manager", "qc"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators, project managers, or QC inspectors can revoke client proof links",
        )
    import json as _json
    from datetime import datetime

    row = db.execute(
        text("SELECT value FROM app_settings WHERE key = 'proof_share_tokens'")
    ).fetchone()
    tokens_map = dict(row[0]) if row and isinstance(row[0], dict) else {}
    changed = 0
    for tok, meta in tokens_map.items():
        if isinstance(meta, dict) and int(meta.get("jobId", 0)) == job_id and not meta.get("revoked"):
            meta["revoked"] = True
            meta["revokedAt"] = datetime.utcnow().isoformat() + "Z"
            meta["revokedReason"] = "revoked_by_studio"
            changed += 1

    db.execute(
        text("""
            INSERT INTO app_settings (key, value, updated_at)
            VALUES ('proof_share_tokens', CAST(:val AS jsonb), NOW())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
        """),
        {"val": _json.dumps(tokens_map)},
    )
    _append_admin_audit_log(
        db,
        current_user,
        "PROOF_LINK_REVOKED",
        f"Job #{job_id}",
        f"Revoked {changed} active shareable proofing link(s)",
    )
    db.commit()
    return {"revokedCount": changed}


def _resolve_valid_proof_token(db: Session, token: str):
    from datetime import datetime

    row = db.execute(
        text("SELECT value FROM app_settings WHERE key = 'proof_share_tokens'")
    ).fetchone()
    tokens_map = dict(row[0]) if row and isinstance(row[0], dict) else {}
    meta = tokens_map.get(token)
    if not isinstance(meta, dict):
        raise HTTPException(status_code=404, detail="Invalid or unknown proofing link.")

    if meta.get("usedAt"):
        raise HTTPException(
            status_code=410,
            detail=f"This proof link was already signed off and locked by {meta.get('approvedBy') or 'the client'}.",
        )

    if meta.get("revoked"):
        raise HTTPException(
            status_code=410,
            detail="This proofing link has been revoked or superseded by a newer revision.",
        )

    exp_str = str(meta.get("expiresAt") or "").rstrip("Z")
    if exp_str:
        try:
            if datetime.utcnow() > datetime.fromisoformat(exp_str):
                raise HTTPException(status_code=410, detail="This proofing link has expired.")
        except ValueError:
            pass

    job_id = int(meta.get("jobId") or 0)
    job = db.query(models.Artwork).filter(models.Artwork.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Associated artwork job not found.")

    return tokens_map, meta, job


@api.get("/public/proof/{token}")
def get_public_proof_session(
    token: str,
    db: Session = Depends(get_db),
):
    _, meta, job = _resolve_valid_proof_token(db, token)
    row_tpl = db.execute(
        text("SELECT value FROM app_settings WHERE key = 'invoice_template'")
    ).fetchone()
    tpl = row_tpl[0] if row_tpl and isinstance(row_tpl[0], dict) else {}

    serialized = serialize_artwork(job)
    return {
        "tokenMeta": {
            "expiresAt": meta.get("expiresAt"),
            "createdBy": meta.get("createdBy"),
        },
        "studioBranding": {
            "studioName": tpl.get("studioName") or "PremediaHub Packaging & Reprographics",
            "logoDataUrl": tpl.get("logoDataUrl") or "",
        },
        "job": {
            "id": serialized.get("id"),
            "title": serialized.get("title"),
            "project_code": serialized.get("project_code"),
            "project_name": serialized.get("project_name"),
            "client_name": serialized.get("client_name"),
            "sku_code": serialized.get("sku_code"),
            "print_process": serialized.get("print_process"),
            "color_profile": serialized.get("color_profile"),
            "trim_size": serialized.get("trim_size"),
            "bleed_mm": serialized.get("bleed_mm"),
            "file_url": serialized.get("file_url"),
            "status": serialized.get("status"),
            "notes": serialized.get("notes"),
            "pins": serialized.get("pins") or [],
            "version_history": serialized.get("version_history") or [],
        },
    }


@api.post("/public/proof/{token}/decision")
def submit_public_proof_decision(
    token: str,
    payload: dict,
    db: Session = Depends(get_db),
):
    import json as _json
    from datetime import datetime

    tokens_map, meta, job = _resolve_valid_proof_token(db, token)
    action = str((payload or {}).get("action") or "").strip().lower()
    approver_name = str((payload or {}).get("approverName") or "").strip()
    approver_email = str((payload or {}).get("approverEmail") or "").strip()
    comment = str((payload or {}).get("comment") or "").strip()
    incoming_pins = (payload or {}).get("pins")

    if isinstance(incoming_pins, list):
        job.pins = _json.dumps(incoming_pins)

    if action == "pin":
        db.commit()
        return {"ok": True, "pins": _json.loads(job.pins) if isinstance(job.pins, str) else (job.pins or [])}

    if not approver_name:
        raise HTTPException(status_code=400, detail="Approver full name is required.")

    actor_label = f"{approver_name} ({approver_email})" if approver_email else approver_name
    now_iso = datetime.utcnow().isoformat() + "Z"

    if action == "approve":
        job.status = "approved"
        job.billing_status = "unbilled"
        tag = f"[Client Approved via Share Link by {actor_label} @ {now_iso}]"
        job.notes = f"{job.notes} | {tag}" if job.notes else tag

        # Automatically expire & lock the share link immediately upon final approval
        meta["usedAt"] = now_iso
        meta["approvedBy"] = actor_label
        meta["revoked"] = True
        meta["revokedReason"] = "approved_single_use"
        db.execute(
            text("""
                INSERT INTO app_settings (key, value, updated_at)
                VALUES ('proof_share_tokens', CAST(:val AS jsonb), NOW())
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """),
            {"val": _json.dumps(tokens_map)},
        )
        db.commit()
        return {
            "ok": True,
            "locked": True,
            "status": "approved",
            "approvedBy": actor_label,
            "approvedAt": now_iso,
        }

    if action == "rework":
        if not comment:
            raise HTTPException(status_code=400, detail="Revision instructions are required when requesting rework.")
        job.status = "rework"
        job.work_started_at = None
        tag = f"[Client Rework via Share Link by {actor_label}]: {comment}"
        job.notes = f"{job.notes} | {tag}" if job.notes else tag
        db.commit()
        return {
            "ok": True,
            "locked": False,
            "status": "rework",
        }

    raise HTTPException(status_code=400, detail="Unsupported decision action.")


MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MB limit
ALLOWED_ASSET_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".ai", ".eps"}


def _inspect_artwork_preflight(filename: str, raw_bytes: bytes) -> dict:
    """Deep packaging prepress preflight for PDF and raster artwork."""
    ext = Path(filename or "").suffix.lower()
    size_mb = round(len(raw_bytes) / (1024 * 1024), 2)
    checks = []
    warnings = []
    errors = []
    meta = {
        "filename": filename,
        "format": ext.lstrip(".") or "unknown",
        "file_size_mb": size_mb,
        "pages": 0,
        "trim_box_mm": None,
        "bleed_box_mm": None,
        "bleed_mm": None,
        "live_fonts": [],
        "spot_colors": [],
        "has_dieline": False,
        "color_mode": None,
        "dpi": None,
    }

    def add_check(name: str, status: str, detail: str):
        checks.append({"name": name, "status": status, "detail": detail})
        if status == "fail":
            errors.append(f"{name}: {detail}")
        elif status == "warn":
            warnings.append(f"{name}: {detail}")

    if ext == ".pdf":
        try:
            from pypdf import PdfReader
            from io import BytesIO

            reader = PdfReader(BytesIO(raw_bytes))
            meta["pages"] = len(reader.pages)
            if not reader.pages:
                add_check("PDF Structure", "fail", "PDF contains 0 pages.")
            else:
                page = reader.pages[0]
                pt_to_mm = 25.4 / 72.0

                def box_dims_mm(box):
                    if not box:
                        return None
                    w = abs(float(box.right) - float(box.left)) * pt_to_mm
                    h = abs(float(box.top) - float(box.bottom)) * pt_to_mm
                    return [round(w, 2), round(h, 2)]

                trim = page.trimbox if "/TrimBox" in page else None
                bleed = page.bleedbox if "/BleedBox" in page else None
                media = page.mediabox

                if trim:
                    meta["trim_box_mm"] = box_dims_mm(trim)
                    add_check("TrimBox", "pass", f"Detected {meta['trim_box_mm'][0]} x {meta['trim_box_mm'][1]} mm")
                else:
                    meta["trim_box_mm"] = box_dims_mm(media)
                    add_check("TrimBox", "warn", f"No explicit TrimBox set; using MediaBox ({meta['trim_box_mm'][0]} x {meta['trim_box_mm'][1]} mm)")

                if bleed and trim:
                    b_left = abs(float(trim.left) - float(bleed.left)) * pt_to_mm
                    b_right = abs(float(bleed.right) - float(trim.right)) * pt_to_mm
                    b_top = abs(float(trim.top) - float(bleed.top)) * pt_to_mm
                    b_bot = abs(float(trim.bottom) - float(bleed.bottom)) * pt_to_mm
                    min_bleed = round(min(b_left, b_right, b_top, b_bot), 2)
                    meta["bleed_box_mm"] = box_dims_mm(bleed)
                    meta["bleed_mm"] = min_bleed
                    if min_bleed >= 3.0:
                        add_check("Bleed Allowance", "pass", f"Minimum bleed {min_bleed} mm (>= 3.0 mm)")
                    elif min_bleed >= 1.5:
                        add_check("Bleed Allowance", "warn", f"Minimum bleed {min_bleed} mm (recommended >= 3.0 mm)")
                    else:
                        add_check("Bleed Allowance", "fail", f"Insufficient bleed {min_bleed} mm (< 1.5 mm)")
                else:
                    add_check("Bleed Allowance", "warn", "No separate BleedBox detected; verify 3 mm bleed manually.")

                # Live (un-outlined) font check across all pages
                found_fonts = set()
                for pg in reader.pages:
                    res = pg.get("/Resources")
                    if not res:
                        continue
                    res_obj = res.get_object() if hasattr(res, "get_object") else res
                    fonts = res_obj.get("/Font")
                    if fonts:
                        fonts_obj = fonts.get_object() if hasattr(fonts, "get_object") else fonts
                        for _, fref in fonts_obj.items():
                            try:
                                fobj = fref.get_object() if hasattr(fref, "get_object") else fref
                                fname = str(fobj.get("/BaseFont", "Unknown")).lstrip("/")
                                found_fonts.add(fname)
                            except Exception:
                                pass
                meta["live_fonts"] = sorted(found_fonts)
                if found_fonts:
                    sample = ", ".join(meta["live_fonts"][:4])
                    suffix = f" (+{len(found_fonts) - 4} more)" if len(found_fonts) > 4 else ""
                    add_check("Outlined Fonts", "warn", f"{len(found_fonts)} live font(s) detected: {sample}{suffix}")
                else:
                    add_check("Outlined Fonts", "pass", "No live fonts found (all text appears outlined/vector).")

                # Spot / Pantone & Dieline separation check
                spots = set()
                dieline_keywords = ("die", "dieline", "cut", "crease", "perf", "keyline", "varnish", "foil", "emboss", "white")
                for pg in reader.pages:
                    res = pg.get("/Resources")
                    if not res:
                        continue
                    res_obj = res.get_object() if hasattr(res, "get_object") else res
                    cs_dict = res_obj.get("/ColorSpace")
                    if not cs_dict:
                        continue
                    cs_obj = cs_dict.get_object() if hasattr(cs_dict, "get_object") else cs_dict
                    for _, cs_ref in cs_obj.items():
                        try:
                            val = cs_ref.get_object() if hasattr(cs_ref, "get_object") else cs_ref
                            if isinstance(val, list) and len(val) >= 2:
                                cs_type = str(val[0])
                                if cs_type == "/Separation":
                                    ink = str(val[1]).lstrip("/").replace("#20", " ")
                                    spots.add(ink)
                                elif cs_type == "/DeviceN" and isinstance(val[1], list):
                                    for name in val[1]:
                                        ink = str(name).lstrip("/").replace("#20", " ")
                                        if ink.lower() not in ("cyan", "magenta", "yellow", "black"):
                                            spots.add(ink)
                        except Exception:
                            pass

                meta["spot_colors"] = sorted(spots)
                meta["has_dieline"] = any(any(k in s.lower() for k in ("die", "cut", "crease", "keyline")) for s in spots)
                if spots:
                    d_note = " (includes technical dieline/cut layer)" if meta["has_dieline"] else ""
                    add_check("Spot / Pantone Inks", "pass", f"{len(spots)} spot ink(s): {', '.join(meta['spot_colors'][:5])}{d_note}")
                else:
                    add_check("Spot / Pantone Inks", "warn", "No named spot/Pantone or dieline separations detected.")

        except Exception as exc:
            add_check("PDF Parsing", "fail", f"Could not inspect PDF: {exc}")

    elif ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"):
        try:
            from PIL import Image
            from io import BytesIO

            img = Image.open(BytesIO(raw_bytes))
            meta["color_mode"] = img.mode
            dpi_info = img.info.get("dpi")
            if dpi_info and isinstance(dpi_info, (tuple, list)):
                min_dpi = round(min(dpi_info[0], dpi_info[1]))
                meta["dpi"] = min_dpi
                if min_dpi >= 300:
                    add_check("Image Resolution", "pass", f"{min_dpi} DPI (>= 300 DPI)")
                elif min_dpi >= 150:
                    add_check("Image Resolution", "warn", f"{min_dpi} DPI (below 300 DPI offset/flexo standard)")
                else:
                    add_check("Image Resolution", "fail", f"{min_dpi} DPI (too low for packaging print)")
            else:
                add_check("Image Resolution", "warn", "No DPI metadata embedded in raster file.")

            if img.mode == "CMYK":
                add_check("Color Mode", "pass", "CMYK color space")
            elif img.mode in ("RGB", "RGBA"):
                add_check("Color Mode", "warn", f"{img.mode} detected — convert to CMYK before press release.")
            else:
                add_check("Color Mode", "warn", f"Color mode: {img.mode}")
        except Exception as exc:
            add_check("Image Parsing", "fail", f"Could not inspect image: {exc}")
    else:
        add_check("File Format", "warn", f"Uploaded .{meta['format']} — manual prepress inspection recommended.")

    traffic_light = "fail" if errors else ("warn" if warnings else "pass")
    return {
        **meta,
        "traffic_light": traffic_light,
        "status": traffic_light,
        "checks": checks,
        "warnings": warnings,
        "errors": errors,
        "summary": f"{traffic_light.upper()}: {len(checks)} check(s) run ({len(errors)} fail, {len(warnings)} warn)",
    }


async def upload_artwork_asset(
    request: Request,
    file: UploadFile = File(...),
    current_user: models.User = Depends(auth.get_current_user),
):
    import uuid as _uuid
    orig_name = Path(file.filename or "artwork.pdf").name
    ext = Path(orig_name).suffix.lower()
    if ext not in ALLOWED_ASSET_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file format '{ext}'. Allowed: {', '.join(sorted(ALLOWED_ASSET_EXTS))}",
        )

    raw_bytes = await file.read()
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File exceeds 100 MB studio upload limit.")
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", Path(orig_name).stem).strip("_") or "asset"
    stored_name = f"{_uuid.uuid4().hex[:16]}_{safe_stem}{ext}"

    # Optional S3 / Cloudflare R2 upload when S3_BUCKET is configured, else local /uploads storage
    s3_bucket = os.getenv("S3_BUCKET", "").strip()
    s3_public_base = os.getenv("S3_PUBLIC_URL", "").strip().rstrip("/")
    file_url = ""
    if s3_bucket and s3_public_base:
        try:
            import boto3
            s3_client = boto3.client(
                "s3",
                endpoint_url=os.getenv("S3_ENDPOINT_URL") or None,
                aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID") or None,
                aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY") or None,
            )
            s3_key = f"premedia/{stored_name}"
            s3_client.put_object(
                Bucket=s3_bucket,
                Key=s3_key,
                Body=raw_bytes,
                ContentType=file.content_type or "application/octet-stream",
            )
            file_url = f"{s3_public_base}/{s3_key}"
        except Exception:
            file_url = ""

    if not file_url:
        dest_path = UPLOADS_DIR / stored_name
        dest_path.write_bytes(raw_bytes)
        base_url = str(request.base_url).rstrip("/")
        file_url = f"{base_url}/uploads/{stored_name}"

    preflight = _inspect_artwork_preflight(orig_name, raw_bytes)
    return {
        "fileName": orig_name,
        "fileUrl": file_url,
        "preflightReport": preflight,
    }


app.include_router(api)


# ==============================================================================
# PHASE 1: Packaging Brief Parser (.docx, .xlsx, .pdf)
# ==============================================================================
from io import BytesIO
from fastapi import UploadFile, File, HTTPException

def _extract_packaging_fields(raw_text: str, kv_map: dict) -> dict:
    """Extract structured packaging specs from combined text and table key-value pairs."""
    text = raw_text or ""
    low_kv = {str(k).strip().lower(): str(v).strip() for k, v in kv_map.items() if str(k).strip() and str(v).strip()}

    def find_kv(*keys):
        for k in keys:
            for lk, lv in low_kv.items():
                if k in lk:
                    return lv
        return ""

    def find_regex(pattern: str):
        m = re.search(pattern, text, re.IGNORECASE)
        return m.group(1).strip() if m else ""

    # Pantone / Spot colors
    pantones = sorted(set(re.findall(r"(?:Pantone|PMS)\s*[:#-]?\s*([A-Z0-9-]+(?:\s*[CU])?)", text, re.IGNORECASE)))

    # Barcode (EAN-13 / UPC-A / GS1)
    barcode = find_kv("barcode", "ean", "upc", "gtin") or find_regex(r"(?:barcode|ean|upc|gtin)\s*[:#-]?\s*(\d{8,14})")

    # Dimensions / Trim size
    dimensions = find_kv("dimension", "trim", "size", "flat size", "dieline size") or find_regex(
        r"(\d+(?:\.\d+)?\s*[xX×]\s*\d+(?:\.\d+)?(?:\s*[xX×]\s*\d+(?:\.\d+)?)?\s*(?:mm|cm|in))"
    )

    # Net weight / volume
    net_weight = find_kv("net wt", "net weight", "weight", "volume", "pack size") or find_regex(
        r"(?:net\s*(?:wt|weight|vol|volume|qty)\.?\s*[:#-]?\s*)(\d+(?:\.\d+)?\s*(?:g|gm|gms|kg|ml|l|ltr|oz))"
    )

    # Packaging Type
    packaging_type = find_kv("packaging type", "pack type", "format", "structure")
    if not packaging_type:
        for ptype in ("Folding Carton", "Flexible Pouch", "Stand-up Pouch", "Rigid Box", "Shrink Sleeve", "Label", "Corrugated Box", "Bottle", "Tin", "Blister"):
            if ptype.lower() in text.lower():
                packaging_type = ptype
                break

    # Print Process
    print_process = find_kv("print process", "printing", "process")
    if not print_process:
        for proc in ("Gravure", "Flexographic", "Flexo", "Offset Litho", "Offset", "Digital", "Screen Print"):
            if proc.lower() in text.lower():
                print_process = proc
                break

    # Substrate / Material
    substrate = find_kv("substrate", "material", "board", "film", "stock", "gsm")

    # Dieline / Keyline ref
    dieline_ref = find_kv("dieline", "keyline", "die line", "die-line")

    # Mandatory / Regulatory copy snippets
    mandatory_copy = find_kv("ingredient", "fssai", "allergen", "nutrition", "regulatory", "legal", "claim", "disclaimer")
    if not mandatory_copy:
        # Collect lines mentioning common regulatory keywords
        hits = [
            ln.strip() for ln in text.splitlines()
            if any(w in ln.lower() for w in ("ingredient", "fssai", "allergen", "mfg", "expiry", "mrp", "batch", "nutrition", "store in"))
        ]
        mandatory_copy = " | ".join(hits[:8])

    return {
        "sku_code": find_kv("sku", "item code", "article"),
        "title": find_kv("product name", "product", "title", "artwork name", "project"),
        "client_name": find_kv("client", "brand", "company"),
        "packaging_type": packaging_type or "Folding Carton",
        "print_process": print_process or "Offset Litho",
        "substrate": substrate,
        "dimensions": dimensions,
        "dieline_ref": dieline_ref,
        "pantones": pantones,
        "barcode": barcode,
        "net_weight": net_weight,
        "mandatory_copy": mandatory_copy,
    }


@app.post("/api/briefs/parse")
async def parse_packaging_brief(file: UploadFile = File(...)):
    filename = file.filename or "brief"
    ext = Path(filename).suffix.lower()
    if ext not in (".docx", ".xlsx", ".xls", ".csv", ".pdf"):
        raise HTTPException(status_code=400, detail="Unsupported format. Please upload .docx, .xlsx, .csv, or .pdf.")

    data = await file.read()
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Brief file exceeds 25 MB limit.")

    lines = []
    kv_map = {}
    sku_rows = []

    try:
        if ext == ".docx":
            from docx import Document
            doc = Document(BytesIO(data))
            for p in doc.paragraphs:
                txt = p.text.strip()
                if txt:
                    lines.append(txt)
                    if ":" in txt:
                        k, v = txt.split(":", 1)
                        if len(k) < 40 and v.strip():
                            kv_map[k.strip()] = v.strip()
            for table in doc.tables:
                for row in table.rows:
                    cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                    if len(cells) >= 2 and cells[0]:
                        kv_map[cells[0]] = " | ".join([c for c in cells[1:] if c])
                    if any(cells):
                        lines.append(" | ".join(cells))

        elif ext in (".xlsx", ".xls"):
            import openpyxl
            wb = openpyxl.load_workbook(BytesIO(data), data_only=True)
            for sheet in wb.worksheets:
                rows = list(sheet.iter_rows(values_only=True))
                if not rows:
                    continue
                headers = [str(h or "").strip() for h in rows[0]]
                for r_idx, row in enumerate(rows):
                    vals = [str(v).strip() if v is not None else "" for v in row]
                    if not any(vals):
                        continue
                    lines.append(" | ".join(vals))
                    # Key-value sheet layout (2 columns)
                    if len(vals) >= 2 and vals[0] and r_idx > 0 and len(headers) <= 3:
                        kv_map[vals[0]] = vals[1]
                    # Multi-SKU table layout
                    if r_idx > 0 and len(headers) >= 3:
                        row_dict = {headers[i]: vals[i] for i in range(min(len(headers), len(vals))) if headers[i]}
                        if any(row_dict.values()):
                            sku_rows.append(row_dict)

        elif ext == ".csv":
            import csv
            text_csv = data.decode("utf-8-sig", errors="replace")
            reader = csv.reader(text_csv.splitlines())
            rows = list(reader)
            if rows:
                headers = [h.strip() for h in rows[0]]
                for r_idx, row in enumerate(rows):
                    vals = [v.strip() for v in row]
                    if any(vals):
                        lines.append(" | ".join(vals))
                    if r_idx > 0 and len(headers) >= 2:
                        row_dict = {headers[i]: vals[i] for i in range(min(len(headers), len(vals))) if headers[i]}
                        sku_rows.append(row_dict)

        elif ext == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(data))
            for page in reader.pages:
                ptxt = page.extract_text() or ""
                for ln in ptxt.splitlines():
                    if ln.strip():
                        lines.append(ln.strip())
                        if ":" in ln:
                            k, v = ln.split(":", 1)
                            if len(k) < 40 and v.strip():
                                kv_map[k.strip()] = v.strip()
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Could not parse {ext} file: {exc}")

    raw_text = "\n".join(lines)
    specs = _extract_packaging_fields(raw_text, kv_map)
    return {
        "filename": filename,
        "format": ext.lstrip("."),
        "specs": specs,
        "sku_count": len(sku_rows),
        "sku_rows": sku_rows[:25],
        "raw_preview": raw_text[:4000],
    }


# ==============================================================================
# BATCH 5B: Brief vs. Operator Artwork Diff Checker (QC)
# ==============================================================================
@app.post("/api/qc/compare-brief")
async def compare_brief_with_artwork(
    file: UploadFile = File(...),
    brief_notes: str = "",
):
    """Compare structured packaging brief specs against extracted PDF artwork text."""
    filename = file.filename or "artwork.pdf"
    ext = Path(filename).suffix.lower()
    if ext != ".pdf":
        raise HTTPException(status_code=400, detail="Please upload a PDF artwork file for brief comparison.")

    data = await file.read()
    if len(data) > 50 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="PDF file exceeds 50 MB limit.")

    # 1. Extract embedded text from operator's PDF
    extracted_lines = []
    try:
        from pypdf import PdfReader
        from io import BytesIO

        reader = PdfReader(BytesIO(data))
        for pg in reader.pages:
            txt = pg.extract_text() or ""
            for ln in txt.splitlines():
                if ln.strip():
                    extracted_lines.append(ln.strip())
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Could not read PDF text: {exc}")

    artwork_text = "\n".join(extracted_lines)
    artwork_low = artwork_text.lower()
    artwork_compact = re.sub(r"\s+", "", artwork_low)

    # 2. Parse structured brief tags from job notes: [Key:Value]
    expected_items = []
    for m in re.finditer(r"\[(Format|Substrate|Dieline|Pantones|Barcode|NetWt|MandatoryCopy):([^\]]+)\]", brief_notes or ""):
        label = m.group(1).strip()
        val = m.group(2).strip()
        if not val:
            continue
        if label == "Pantones":
            for p in [x.strip() for x in val.split(",") if x.strip()]:
                expected_items.append(("Pantone", p))
        elif label == "MandatoryCopy":
            for chunk in [x.strip() for x in re.split(r"[|;\n]+", val) if len(x.strip()) >= 4]:
                expected_items.append(("Mandatory Copy", chunk))
        else:
            expected_items.append((label, val))

    # Fallback if no structured tags exist: check any key-value lines
    if not expected_items and (brief_notes or "").strip():
        for part in re.split(r"[|\n]+", brief_notes):
            p = part.strip()
            if len(p) >= 4:
                expected_items.append(("Brief Item", p))

    matched = []
    missing = []
    mismatched = []

    for label, expected in expected_items:
        exp_low = expected.lower().strip()
        exp_compact = re.sub(r"\s+", "", exp_low)

        if label == "Barcode":
            digits_only = re.sub(r"\D+", "", expected)
            if digits_only and digits_only in re.sub(r"\D+", "", artwork_text):
                matched.append({"field": label, "expected": expected, "status": "match", "note": "Exact barcode digits found in artwork."})
            else:
                missing.append({"field": label, "expected": expected, "status": "missing", "note": "Barcode digits not detected as live text (verify outlined barcode visually)."})
        elif label == "NetWt":
            if exp_compact in artwork_compact:
                matched.append({"field": label, "expected": expected, "status": "match", "note": "Net weight matches brief."})
            else:
                # Check if a different weight unit exists in artwork
                alt = re.search(r"\b\d+(?:\.\d+)?\s*(?:g|gm|gms|kg|ml|l|ltr|oz)\b", artwork_text, re.IGNORECASE)
                if alt:
                    mismatched.append({
                        "field": label,
                        "expected": expected,
                        "found": alt.group(0),
                        "status": "mismatch",
                        "note": f"Brief expects '{expected}', artwork shows '{alt.group(0)}'.",
                    })
                else:
                    missing.append({"field": label, "expected": expected, "status": "missing", "note": "Net weight not detected in PDF text."})
        else:
            if exp_low in artwork_low or exp_compact in artwork_compact:
                matched.append({"field": label, "expected": expected, "status": "match", "note": "Found verbatim in artwork."})
            else:
                # Token overlap check for partial match / typo
                tokens = [t for t in re.split(r"\W+", exp_low) if len(t) >= 3]
                if tokens:
                    hits = sum(1 for t in tokens if t in artwork_low)
                    ratio = hits / len(tokens)
                    if ratio >= 0.5:
                        mismatched.append({
                            "field": label,
                            "expected": expected,
                            "found": f"{int(ratio * 100)}% word match",
                            "status": "mismatch",
                            "note": "Partial match — possible typo or wording difference.",
                        })
                    else:
                        missing.append({"field": label, "expected": expected, "status": "missing", "note": "Not detected in live PDF text (may be outlined or omitted)."})
                else:
                    missing.append({"field": label, "expected": expected, "status": "missing", "note": "Not detected in PDF text."})

    total = len(matched) + len(mismatched) + len(missing)
    match_score = round((len(matched) / total) * 100) if total else 100

    return {
        "filename": filename,
        "text_extracted": bool(artwork_text.strip()),
        "match_score": match_score,
        "total_checks": total,
        "matched": matched,
        "mismatched": mismatched,
        "missing": missing,
        "artwork_preview": artwork_text[:2500],
    }


# ==============================================================================
# OPERATIONS HEALTH: 24h / 6h SLA Alerts + Operator Ratings (0-100)
# ==============================================================================
@app.get("/api/analytics/operations-health")
def get_operations_health(db: Session = Depends(get_db)):
    """Compute proactive 24h/6h SLA alerts and weighted 0-100 operator ratings."""
    now = datetime.now(timezone.utc)
    jobs = db.query(models.Artwork).all()

    sla_alerts = []
    op_stats = {}

    def parse_dt(val):
        if not val:
            return None
        if isinstance(val, datetime):
            return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
        try:
            s = str(val).replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None

    terminal_statuses = {"completed", "approved", "delivered", "cancelled", "archived", "billed"}

    for j in jobs:
        d = _serialize_job(j) if callable(globals().get("_serialize_job")) else {}
        job_id = d.get("id") or getattr(j, "id", None)
        title = d.get("title") or getattr(j, "title", None) or f"Job #{job_id}"
        client_name = d.get("client_name") or d.get("clientName") or getattr(j, "client_name", "") or ""
        st = str(d.get("status") or getattr(j, "status", "") or "").lower().strip()
        op = str(d.get("assigned_to") or d.get("assignedTo") or getattr(j, "assigned_to", "") or "Unassigned").strip() or "Unassigned"
        due_dt = parse_dt(d.get("sla_due_date") or d.get("slaDueDate") or getattr(j, "sla_due_date", None))
        comp_dt = parse_dt(d.get("completed_at") or d.get("completedAt") or getattr(j, "completed_at", None))
        est_h = d.get("estimated_hours") or d.get("estimatedHours") or getattr(j, "estimated_hours", 0) or 0
        act_h = d.get("actual_hours") or d.get("actualHours") or getattr(j, "actual_hours", 0) or 0
        rework_cnt = d.get("rework_count") or d.get("reworkCount") or getattr(j, "rework_count", 0) or 0

        # 1. Proactive SLA Alerts (24h warn / 6h critical / overdue)
        raw_notes = str(d.get("notes") or getattr(j, "notes", "") or "")
        is_on_hold = "[ON_HOLD:" in raw_notes
        if st not in terminal_statuses and not is_on_hold and due_dt is not None:
            hrs_left = round((due_dt - now).total_seconds() / 3600.0, 1)
            if hrs_left <= 24.0:
                severity = "critical" if hrs_left <= 6.0 else "warn"
                sla_alerts.append({
                    "job_id": job_id,
                    "title": title,
                    "client_name": client_name,
                    "assigned_to": op,
                    "status": st,
                    "hours_remaining": hrs_left,
                    "severity": severity,
                    "sla_due_date": due_dt.isoformat(),
                })

        # 2. Operator Rating Aggregation (skip Unassigned)
        if op.lower() not in ("unassigned", "none", ""):
            stats = op_stats.setdefault(op, {
                "operator": op,
                "active_jobs": 0,
                "completed_jobs": 0,
                "first_pass_ok": 0,
                "on_time_ok": 0,
                "on_time_total": 0,
                "speed_ratios": [],
            })
            if st in terminal_statuses:
                stats["completed_jobs"] += 1
                if int(rework_cnt or 0) == 0:
                    stats["first_pass_ok"] += 1
                if due_dt is not None:
                    stats["on_time_total"] += 1
                    ref_dt = comp_dt or now
                    if ref_dt <= due_dt:
                        stats["on_time_ok"] += 1
                if float(est_h or 0) > 0 and float(act_h or 0) > 0:
                    stats["speed_ratios"].append(min(1.5, float(est_h) / float(act_h)))
            else:
                stats["active_jobs"] += 1

    sla_alerts.sort(key=lambda x: x["hours_remaining"])

    operator_ratings = []
    for op, st in op_stats.items():
        comp = st["completed_jobs"]
        if comp > 0:
            fp_rate = st["first_pass_ok"] / comp
            on_time_rate = (st["on_time_ok"] / st["on_time_total"]) if st["on_time_total"] > 0 else 1.0
            avg_speed = (sum(st["speed_ratios"]) / len(st["speed_ratios"])) if st["speed_ratios"] else 1.0
            rating = round((fp_rate * 45) + (min(1.0, avg_speed) * 30) + (on_time_rate * 25))
        else:
            fp_rate = None
            on_time_rate = None
            rating = None

        operator_ratings.append({
            "operator": op,
            "rating": rating,
            "active_jobs": st["active_jobs"],
            "completed_jobs": comp,
            "first_pass_pct": round(fp_rate * 100) if fp_rate is not None else None,
            "on_time_pct": round(on_time_rate * 100) if on_time_rate is not None else None,
        })

    operator_ratings.sort(key=lambda x: (x["rating"] is None, -(x["rating"] or 0)))

    return {
        "generated_at": now.isoformat(),
        "sla_alerts": sla_alerts,
        "critical_count": sum(1 for a in sla_alerts if a["severity"] == "critical"),
        "warning_count": sum(1 for a in sla_alerts if a["severity"] == "warn"),
        "operator_ratings": operator_ratings,
    }


# ==============================================================================
# PM-ONLY ON HOLD TOGGLE (External Blockers Only — Protects SLA & Ratings)
# ==============================================================================
@app.post(
    "/api/jobs/{job_id}/hold",
    dependencies=[Depends(require_roles("admin", "project_manager"))],
)
def toggle_job_hold(job_id: int, payload: dict, db: Session = Depends(get_db)):
    job = db.query(models.Artwork).filter(models.Artwork.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    hold = bool(payload.get("hold", False))
    reason = str(payload.get("reason") or "Waiting on Client Feedback").strip()
    existing_notes = str(job.notes or "")

    # Strip any prior [ON_HOLD: ...] tag
    cleaned_lines = [ln for ln in existing_notes.splitlines() if not ln.strip().startswith("[ON_HOLD:")]
    if hold:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        cleaned_lines.append(f"[ON_HOLD: {reason} | set {stamp}]")

    job.notes = "\n".join(ln for ln in cleaned_lines if ln.strip() or ln == "").strip()
    db.add(job)
    db.commit()
    db.refresh(job)
    return _serialize_job(job)
