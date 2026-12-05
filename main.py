from contextlib import asynccontextmanager
import base64
import csv
import hashlib
import io
import os
import re
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jose import JWTError, jwt
from passlib.context import CryptContext
from PIL import Image
from pydantic import BaseModel
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
import qrcode
from sqlalchemy import Column, Integer, String, inspect, text
from sqlalchemy.orm import Session

import models
from database import engine, get_db

ALLOWED_MATERIALS = (
    "Copper",
    "Aluminum",
    "Plastic",
    "Glass",
    "Lithium Batteries (Toxic)",
    "Chemical Residue (Toxic)",
)
TOXIC_MATERIALS = (
    "Lithium Batteries (Toxic)",
    "Chemical Residue (Toxic)",
)


class StaffPassword(models.Base):
    __tablename__ = "staff_passwords"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(255), unique=True, index=True)
    plain_password = Column(String(255))


def create_qr_base64(data_string: str) -> str:
    qr = qrcode.QRCode(version=1, box_size=4, border=1)
    qr.add_data(data_string)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buffered = io.BytesIO()
    img.save(buffered, format="PNG")
    return base64.b64encode(buffered.getvalue()).decode("utf-8")


def ensure_schema_migrations():
    """Safely add columns missing from legacy SQLite/SQL databases."""
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        if "pickup_tasks" in existing_tables:
            cols = {c["name"] for c in inspector.get_columns("pickup_tasks")}
            if "driver_name" not in cols:
                conn.execute(text("ALTER TABLE pickup_tasks ADD COLUMN driver_name VARCHAR(50) DEFAULT 'driver'"))
                conn.execute(text("UPDATE pickup_tasks SET driver_name = 'driver' WHERE driver_name IS NULL"))
        if "buyers" in existing_tables:
            cols = {c["name"] for c in inspector.get_columns("buyers")}
            if "username" not in cols:
                conn.execute(text("ALTER TABLE buyers ADD COLUMN username VARCHAR(50)"))
                conn.execute(text("UPDATE buyers SET username = 'buyer_' || id WHERE username IS NULL"))
                conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_buyers_username ON buyers (username)"))


def seed_users():
    db = next(get_db())
    try:
        defaults = [
            ("admin", "admin123", "admin"),
            ("worker", "worker123", "worker"),
            ("driver", "driver123", "driver"),
        ]
        for uname, pword, role in defaults:
            user = db.query(models.User).filter(models.User.username == uname).first()
            if not user:
                db.add(models.User(username=uname, hashed_password=get_password_hash(pword), role=role))
                db.add(StaffPassword(username=uname, plain_password=pword))
                db.commit()
            else:
                pw_record = db.query(StaffPassword).filter(StaffPassword.username == uname).first()
                if not pw_record:
                    db.add(StaffPassword(username=uname, plain_password=pword))
                    db.commit()
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    models.Base.metadata.create_all(bind=engine)
    ensure_schema_migrations()
    seed_users()
    yield


app = FastAPI(title="E-Waste ERP - Complete System", lifespan=lifespan)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")

if not os.path.exists(STATIC_DIR):
    try:
        os.makedirs(STATIC_DIR, exist_ok=True)
    except Exception:
        pass

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=TEMPLATES_DIR)

SECRET_KEY = os.getenv("SECRET_KEY", "6cea38ce952c917911398eff9a947e7203eb3cd3285e9bfde08f2916f0c89751")
ALGORITHM = "HS256"
TOKEN_EXPIRE_HOURS = 24
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
security = HTTPBearer()


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security), db: Session = Depends(get_db)) -> models.User:
    token = credentials.credentials
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: Optional[str] = payload.get("sub")
        if username is None:
            raise HTTPException(status_code=401, detail="Invalid authentication token")
    except JWTError:
        raise HTTPException(status_code=401, detail="Could not validate authentication credentials")

    user = db.query(models.User).filter(models.User.username == username).first()
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    return user


def require_roles(*allowed_roles: str):
    def _role_checker(current_user: models.User = Depends(get_current_user)) -> models.User:
        if current_user.role not in allowed_roles:
            raise HTTPException(status_code=403, detail="Access denied for your role.")
        return current_user

    return _role_checker


def _static_path(filename: str) -> str:
    return os.path.join(STATIC_DIR, filename)


def _safe_csv_cell(val: str) -> str:
    s = str(val) if val is not None else ""
    if s.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + s
    return s


def _compute_material_stock(db: Session, material_type: Optional[str] = None):
    mat_q = db.query(models.ExtractedMaterial)
    sales_q = db.query(models.SalesOrder)
    if material_type:
        mat_q = mat_q.filter(models.ExtractedMaterial.material_type == material_type)
        sales_q = sales_q.filter(models.SalesOrder.material_type == material_type)

    materials = mat_q.all()
    sales = sales_q.all()
    inv = {m: 0.0 for m in ALLOWED_MATERIALS}
    for m in materials:
        if m.material_type in inv:
            inv[m.material_type] += float(m.yield_weight_kg or 0.0)
    for s in sales:
        if s.status == "APPROVED" or s.status.startswith(("DISPOSED:", "PENDING_DISP|", "EN_ROUTE_DISP|")):
            if s.material_type in inv:
                inv[s.material_type] -= float(s.quantity_sold_kg or 0.0)
    for k in inv:
        inv[k] = round(max(0.0, inv[k]), 4)
    return inv


class LoginRequest(BaseModel):
    username: str
    password: str


class UserCreate(BaseModel):
    username: str
    password: str
    role: str


class ClientCreate(BaseModel):
    client_type: str
    name: str
    gst_number: Optional[str] = ""
    address: str


class PickupTaskCreate(BaseModel):
    client_id: int
    expected_weight_kg: float
    pickup_date: date
    driver_name: str


class InboundWasteCreate(BaseModel):
    task_id: int
    actual_arrived_weight: float
    discrepancy_note: Optional[str] = None


class DriverStatusUpdate(BaseModel):
    task_id: int
    new_status: str


class JobCardCreate(BaseModel):
    batch_id: int
    worker_name: str
    instructions: str


class ExtractedMaterialCreate(BaseModel):
    job_id: int
    material_type: str
    yield_weight_kg: float


class PublicBuyerCreate(BaseModel):
    username: str
    password: str
    company_name: str
    license_number: str
    contact_email: str


class SalesOrderCreate(BaseModel):
    buyer_id: Optional[int] = None
    material_type: str
    quantity_sold_kg: float
    total_price: float


class DisposalManifestCreate(BaseModel):
    material_type: str
    quantity_kg: float
    facility_name: str
    driver_name: str
    disposal_cost: float


class DriverDisposalUpdate(BaseModel):
    task_id: int
    action: str


class ComplianceCertificateCreate(BaseModel):
    client_id: int
    batch_id: int


@app.post("/api/login")
def login_user(req: LoginRequest, db: Session = Depends(get_db)):
    identifier = req.username.strip()
    user = db.query(models.User).filter(models.User.username == identifier).first()
    if not user and "@" in identifier:
        buyer_by_email = db.query(models.Buyer).filter(models.Buyer.contact_email == identifier).first()
        if buyer_by_email and buyer_by_email.username:
            user = db.query(models.User).filter(models.User.username == buyer_by_email.username).first()

    if not user or not verify_password(req.password, user.hashed_password):
        raise HTTPException(status_code=401, detail="Invalid Credentials")

    exp = datetime.now(timezone.utc) + timedelta(hours=TOKEN_EXPIRE_HOURS)
    token = jwt.encode({"sub": user.username, "role": user.role, "exp": exp}, SECRET_KEY, algorithm=ALGORITHM)
    buyer_id = None
    if user.role == "buyer":
        buyer_record = db.query(models.Buyer).filter(models.Buyer.username == user.username).first()
        if buyer_record:
            buyer_id = buyer_record.id
    return {"access_token": token, "role": user.role, "username": user.username, "buyer_id": buyer_id}


@app.post("/api/register-employee")
def register_employee(
    req: UserCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin")),
):
    uname = req.username.strip()
    if not uname or len(req.password) < 4:
        raise HTTPException(status_code=400, detail="Username is required and password must be at least 4 characters.")
    if req.role not in ("worker", "driver", "admin"):
        raise HTTPException(status_code=400, detail="Invalid staff role specified.")
    existing = db.query(models.User).filter(models.User.username == uname).first()
    if existing:
        raise HTTPException(status_code=400, detail="Username already exists!")
    db.add(models.User(username=uname, hashed_password=get_password_hash(req.password), role=req.role))
    db.add(StaffPassword(username=uname, plain_password=req.password))
    db.commit()
    return {"message": "Account created successfully!"}


@app.get("/api/users/")
def get_users(
    role: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin")),
):
    query = db.query(models.User)
    if role:
        query = query.filter(models.User.role == role)
    users = query.all()
    pw_map = {p.username: p.plain_password for p in db.query(StaffPassword).all()}
    return {
        "data": [
            {
                "id": u.id,
                "username": u.username,
                "role": u.role,
                "password": pw_map.get(u.username, "******"),
            }
            for u in users
        ]
    }


@app.post("/clients/")
def create_client(
    client: ClientCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin")),
):
    if not client.name.strip() or not client.address.strip():
        raise HTTPException(status_code=400, detail="Client name and address are required.")
    db.add(
        models.Client(
            client_type=client.client_type.strip(),
            name=client.name.strip(),
            gst_number=(client.gst_number or "").strip(),
            address=client.address.strip(),
        )
    )
    db.commit()
    return {"message": "Client created"}


@app.get("/api/clients/")
def get_all_clients(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "driver")),
):
    return {"data": db.query(models.Client).all()}


@app.post("/pickups/")
def create_pickup(
    pickup: PickupTaskCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin")),
):
    if pickup.expected_weight_kg <= 0:
        raise HTTPException(status_code=400, detail="Expected weight must be greater than 0.")
    if pickup.pickup_date < date.today():
        raise HTTPException(status_code=400, detail="Cannot schedule a truck dispatch in the past!")
    client = db.query(models.Client).filter(models.Client.id == pickup.client_id).first()
    if not client:
        raise HTTPException(status_code=404, detail="Selected client not found.")
    driver = (
        db.query(models.User)
        .filter(models.User.username == pickup.driver_name, models.User.role == "driver")
        .first()
    )
    if not driver:
        raise HTTPException(status_code=400, detail="Selected driver does not exist.")

    db.add(
        models.PickupTask(
            client_id=pickup.client_id,
            expected_weight_kg=pickup.expected_weight_kg,
            pickup_date=pickup.pickup_date.isoformat(),
            driver_name=pickup.driver_name,
        )
    )
    db.commit()
    return {"message": "Pickup Task Assigned"}


@app.get("/api/pickups/")
def get_all_pickups(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "driver")),
):
    query = db.query(models.PickupTask)
    if current_user.role == "driver":
        query = query.filter(models.PickupTask.driver_name == current_user.username)
    pickups = query.all()
    clients_by_id = {c.id: c for c in db.query(models.Client).all()}
    res = []
    for p in pickups:
        waste = db.query(models.InboundWaste).filter(models.InboundWaste.task_id == p.id).first()
        actual_w = waste.actual_arrived_weight if waste else None
        client = clients_by_id.get(p.client_id)
        res.append(
            {
                "id": p.id,
                "client_id": p.client_id,
                "client_name": client.name if client else f"Client #{p.client_id}",
                "client_address": client.address if client else "",
                "driver_name": p.driver_name,
                "pickup_date": p.pickup_date,
                "expected_weight_kg": p.expected_weight_kg,
                "status": p.status,
                "actual_arrived_weight": actual_w,
            }
        )
    return {"data": res}


@app.post("/api/driver/update-status")
def driver_update_status(
    req: DriverStatusUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "driver")),
):
    task = db.query(models.PickupTask).filter(models.PickupTask.id == req.task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Pickup task not found.")
    if current_user.role == "driver" and task.driver_name != current_user.username:
        raise HTTPException(status_code=403, detail="You are not assigned to this pickup task.")
    if req.new_status not in ("ASSIGNED", "EN ROUTE"):
        raise HTTPException(status_code=400, detail="Invalid driver route status.")
    if task.status == "DELIVERED":
        raise HTTPException(status_code=400, detail="Delivered tasks cannot change route status.")

    task.status = req.new_status
    db.commit()
    return {"status": "success"}


@app.post("/inbound-waste/")
def log_inbound_waste(
    waste: InboundWasteCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "driver")),
):
    if waste.actual_arrived_weight <= 0:
        raise HTTPException(status_code=400, detail="Actual arrived weight must be greater than 0.")
    db_task = db.query(models.PickupTask).filter(models.PickupTask.id == waste.task_id).first()
    if not db_task:
        raise HTTPException(status_code=404, detail="Pickup route not found.")
    if current_user.role == "driver" and db_task.driver_name != current_user.username:
        raise HTTPException(status_code=403, detail="You are not assigned to this pickup route.")

    existing_waste = db.query(models.InboundWaste).filter(models.InboundWaste.task_id == waste.task_id).first()
    if existing_waste:
        jobs = db.query(models.JobCard).filter(models.JobCard.batch_id == existing_waste.batch_id).all()
        job_ids = [j.id for j in jobs]
        extracted = (
            sum(m.yield_weight_kg for m in db.query(models.ExtractedMaterial).filter(models.ExtractedMaterial.job_id.in_(job_ids)).all())
            if job_ids
            else 0.0
        )
        if waste.actual_arrived_weight + 1e-6 < extracted:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot set weight below already extracted total ({extracted:.2f}kg).",
            )
        existing_waste.actual_arrived_weight = waste.actual_arrived_weight
        if waste.discrepancy_note is not None:
            existing_waste.discrepancy_note = waste.discrepancy_note
        db_task.status = "DELIVERED"
        db.commit()
        return {"message": "Waste weight corrected successfully!"}

    db.add(
        models.InboundWaste(
            task_id=waste.task_id,
            actual_arrived_weight=waste.actual_arrived_weight,
            discrepancy_note=waste.discrepancy_note,
        )
    )
    db_task.status = "DELIVERED"
    db.commit()
    return {"message": "Waste logged and marked Delivered!"}


@app.get("/api/inventory/")
def get_inventory(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin")),
):
    result = []
    for w in db.query(models.InboundWaste).all():
        client_id = None
        client_name = "Unknown Client"
        task = db.query(models.PickupTask).filter(models.PickupTask.id == w.task_id).first()
        if task:
            client = db.query(models.Client).filter(models.Client.id == task.client_id).first()
            if client:
                client_id = client.id
                client_name = client.name

        jobs = db.query(models.JobCard).filter(models.JobCard.batch_id == w.batch_id).all()
        job_ids = [j.id for j in jobs]
        extracted_materials = (
            db.query(models.ExtractedMaterial).filter(models.ExtractedMaterial.job_id.in_(job_ids)).all()
            if job_ids
            else []
        )

        extracted_sum = sum(m.yield_weight_kg for m in extracted_materials)
        remaining_weight = max(0.0, w.actual_arrived_weight - extracted_sum)

        qr_text = (
            f"E-WASTE SYSTEM RECORD\n"
            f"Batch ID: #{w.batch_id}\n"
            f"Source Client: {client_name}\n"
            f"Arrived Weight: {w.actual_arrived_weight} kg"
        )
        qr_base64 = create_qr_base64(qr_text)

        result.append(
            {
                "batch_id": w.batch_id,
                "task_id": w.task_id,
                "client_id": client_id,
                "client_name": client_name,
                "actual_arrived_weight": w.actual_arrived_weight,
                "remaining_weight": remaining_weight,
                "status": w.status,
                "qr_code": qr_base64,
            }
        )
    return {"data": result}


@app.post("/api/inventory/{batch_id}/close")
def close_batch(
    batch_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin")),
):
    db_waste = db.query(models.InboundWaste).filter(models.InboundWaste.batch_id == batch_id).first()
    if not db_waste:
        raise HTTPException(status_code=404, detail="Inventory batch not found.")
    open_jobs = (
        db.query(models.JobCard)
        .filter(models.JobCard.batch_id == batch_id, models.JobCard.status == "IN_PROGRESS")
        .count()
    )
    if open_jobs > 0:
        raise HTTPException(status_code=400, detail="Finish all active worker jobs on this batch before closing it.")
    db_waste.status = "COMPLETED"
    db.commit()
    return {"message": "Batch marked as fully dismantled!"}


@app.post("/job-cards/")
def create_job_card(
    job: JobCardCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin")),
):
    if not job.instructions.strip():
        raise HTTPException(status_code=400, detail="Job instructions are required.")
    db_waste = db.query(models.InboundWaste).filter(models.InboundWaste.batch_id == job.batch_id).first()
    if not db_waste:
        raise HTTPException(status_code=404, detail="Selected inventory batch not found.")
    if db_waste.status == "COMPLETED":
        raise HTTPException(status_code=400, detail="Cannot assign a job to a completed batch.")
    worker = (
        db.query(models.User)
        .filter(models.User.username == job.worker_name, models.User.role == "worker")
        .first()
    )
    if not worker:
        raise HTTPException(status_code=400, detail="Selected worker does not exist.")

    db.add(models.JobCard(batch_id=job.batch_id, worker_name=job.worker_name, instructions=job.instructions.strip()))
    db_waste.status = "BEING_DISMANTLED"
    db.commit()
    return {"message": "Job Card assigned"}


@app.get("/api/jobs/")
def get_job_cards(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "worker")),
):
    query = db.query(models.JobCard)
    if current_user.role == "worker":
        query = query.filter(models.JobCard.worker_name == current_user.username)
    jobs = query.all()
    res = []
    for j in jobs:
        client_name = "Unknown Client"
        initial_weight = 0.0
        waste = db.query(models.InboundWaste).filter(models.InboundWaste.batch_id == j.batch_id).first()
        if waste:
            initial_weight = waste.actual_arrived_weight
            task = db.query(models.PickupTask).filter(models.PickupTask.id == waste.task_id).first()
            if task:
                client = db.query(models.Client).filter(models.Client.id == task.client_id).first()
                if client:
                    client_name = client.name

        all_jobs_for_batch = db.query(models.JobCard).filter(models.JobCard.batch_id == j.batch_id).all()
        job_ids = [jb.id for jb in all_jobs_for_batch]
        exts = (
            db.query(models.ExtractedMaterial).filter(models.ExtractedMaterial.job_id.in_(job_ids)).all()
            if job_ids
            else []
        )
        total_extracted = sum(e.yield_weight_kg for e in exts)
        remaining = max(0.0, initial_weight - total_extracted)

        res.append(
            {
                "id": j.id,
                "batch_id": j.batch_id,
                "client_name": client_name,
                "batch_initial_weight": initial_weight,
                "batch_remaining_weight": remaining,
                "worker_name": j.worker_name,
                "instructions": j.instructions,
                "status": j.status,
            }
        )
    return {"data": res}


@app.post("/api/jobs/{job_id}/close")
def close_job_card(
    job_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "worker")),
):
    db_job = db.query(models.JobCard).filter(models.JobCard.id == job_id).first()
    if not db_job:
        raise HTTPException(status_code=404, detail="Job card not found.")
    if current_user.role == "worker" and db_job.worker_name != current_user.username:
        raise HTTPException(status_code=403, detail="You are not assigned to this job.")
    db_job.status = "COMPLETED"
    db.commit()
    return {"message": "Your assignment is marked complete!"}


@app.post("/extracted-materials/")
def log_extracted_material(
    material: ExtractedMaterialCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "worker")),
):
    if material.material_type not in ALLOWED_MATERIALS:
        raise HTTPException(status_code=400, detail="Unsupported material type selected.")
    if material.yield_weight_kg <= 0:
        raise HTTPException(status_code=400, detail="Extracted weight must be greater than 0.")

    job = db.query(models.JobCard).filter(models.JobCard.id == material.job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job card not found.")
    if current_user.role == "worker" and job.worker_name != current_user.username:
        raise HTTPException(status_code=403, detail="You are not assigned to this job.")
    if job.status != "IN_PROGRESS":
        raise HTTPException(status_code=400, detail="Cannot log extractions for a completed job.")

    waste = db.query(models.InboundWaste).filter(models.InboundWaste.batch_id == job.batch_id).first()
    if not waste:
        raise HTTPException(status_code=404, detail="Parent inventory batch not found.")
    if waste.status == "COMPLETED":
        raise HTTPException(status_code=400, detail="Batch is already marked completed.")

    all_jobs = db.query(models.JobCard).filter(models.JobCard.batch_id == job.batch_id).all()
    job_ids = [j.id for j in all_jobs]
    exts = (
        db.query(models.ExtractedMaterial).filter(models.ExtractedMaterial.job_id.in_(job_ids)).all()
        if job_ids
        else []
    )

    total_extracted = sum(e.yield_weight_kg for e in exts)
    remaining = max(0.0, waste.actual_arrived_weight - total_extracted)

    if material.yield_weight_kg > remaining + 1e-6:
        raise HTTPException(
            status_code=400,
            detail=f"Exceeds Limits! Only {remaining:.2f}kg of physical waste remains in this batch.",
        )

    db.add(
        models.ExtractedMaterial(
            job_id=material.job_id,
            material_type=material.material_type,
            yield_weight_kg=material.yield_weight_kg,
        )
    )
    db.commit()
    return {"message": "Material logged successfully"}


@app.get("/api/extractions/")
def get_all_extractions(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "worker")),
):
    extractions = db.query(models.ExtractedMaterial).order_by(models.ExtractedMaterial.id.desc()).all()
    res = []
    for ext in extractions:
        job = db.query(models.JobCard).filter(models.JobCard.id == ext.job_id).first()
        if not job:
            continue
        if current_user.role == "worker" and job.worker_name != current_user.username:
            continue

        client_name = "Unknown Client"
        waste = db.query(models.InboundWaste).filter(models.InboundWaste.batch_id == job.batch_id).first()
        if waste:
            task = db.query(models.PickupTask).filter(models.PickupTask.id == waste.task_id).first()
            if task:
                client = db.query(models.Client).filter(models.Client.id == task.client_id).first()
                if client:
                    client_name = client.name
        res.append(
            {
                "id": ext.id,
                "worker_name": job.worker_name,
                "batch_id": job.batch_id,
                "client_name": client_name,
                "material_type": ext.material_type,
                "yield_weight_kg": ext.yield_weight_kg,
            }
        )
    return {"data": res}


@app.post("/api/register-public-buyer")
def register_public_buyer(req: PublicBuyerCreate, db: Session = Depends(get_db)):
    uname = req.username.strip()
    email = req.contact_email.strip()
    if not uname or not req.company_name.strip() or not req.license_number.strip():
        raise HTTPException(status_code=400, detail="All corporate registration fields are required.")
    if len(req.password) < 4:
        raise HTTPException(status_code=400, detail="Password must be at least 4 characters.")
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if db.query(models.User).filter(models.User.username == uname).first():
        raise HTTPException(status_code=400, detail="Username taken")
    if db.query(models.Buyer).filter(models.Buyer.contact_email == email).first():
        raise HTTPException(status_code=400, detail="Email address is already registered.")

    db.add(models.User(username=uname, hashed_password=get_password_hash(req.password), role="buyer"))
    db.add(
        models.Buyer(
            username=uname,
            company_name=req.company_name.strip(),
            license_number=req.license_number.strip(),
            contact_email=email,
        )
    )
    db.commit()
    return {"message": "Buyer registered successfully!"}


@app.get("/api/live-inventory")
def get_live_inventory(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "buyer")),
):
    inv = _compute_material_stock(db)
    items = []
    for k, v in inv.items():
        if current_user.role == "buyer" and k in TOXIC_MATERIALS:
            continue
        items.append({"material": k, "available_kg": v})
    return {"data": items}


@app.post("/sales-order/")
def create_sales_order(
    order: SalesOrderCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "buyer")),
):
    if order.material_type not in ALLOWED_MATERIALS:
        raise HTTPException(status_code=400, detail="Invalid material selected.")
    if order.material_type in TOXIC_MATERIALS:
        raise HTTPException(status_code=400, detail="Hazardous materials cannot be purchased on the marketplace.")
    if order.quantity_sold_kg <= 0:
        raise HTTPException(status_code=400, detail="Requested quantity must be greater than 0.")
    if order.total_price <= 0:
        raise HTTPException(status_code=400, detail="Price offer must be greater than 0.")

    if current_user.role == "buyer":
        buyer = db.query(models.Buyer).filter(models.Buyer.username == current_user.username).first()
        if not buyer:
            raise HTTPException(status_code=404, detail="Buyer profile not found.")
        buyer_id = buyer.id
    else:
        if not order.buyer_id:
            raise HTTPException(status_code=400, detail="Buyer ID is required.")
        buyer = db.query(models.Buyer).filter(models.Buyer.id == order.buyer_id).first()
        if not buyer:
            raise HTTPException(status_code=404, detail="Buyer not found.")
        buyer_id = buyer.id

    available = _compute_material_stock(db, order.material_type)[order.material_type]
    if order.quantity_sold_kg > available + 1e-6:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient Market Stock! Only {available:.2f}kg available for purchase.",
        )

    db.add(
        models.SalesOrder(
            buyer_id=buyer_id,
            material_type=order.material_type,
            quantity_sold_kg=order.quantity_sold_kg,
            total_price=order.total_price,
            status="PENDING",
        )
    )
    db.commit()
    return {"message": "Order Submitted"}


@app.post("/api/approve-order/{order_id}")
def approve_order(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin")),
):
    order = db.query(models.SalesOrder).filter(models.SalesOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Sales order not found.")
    if order.status != "PENDING":
        raise HTTPException(status_code=400, detail="Order already processed!")

    available = _compute_material_stock(db, order.material_type).get(order.material_type, 0.0)
    if order.quantity_sold_kg > available + 1e-6:
        raise HTTPException(status_code=400, detail=f"Approval Blocked! Only {available:.2f}kg left in stock.")

    order.status = "APPROVED"
    db.commit()
    return {"message": "Order Approved"}


@app.post("/api/reject-order/{order_id}")
def reject_order(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin")),
):
    order = db.query(models.SalesOrder).filter(models.SalesOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Sales order not found.")
    if order.status != "PENDING":
        raise HTTPException(status_code=400, detail="Only pending orders can be rejected.")
    order.status = "REJECTED"
    db.commit()
    return {"message": "Order Rejected"}


@app.post("/api/disposal-manifest/")
def create_disposal_manifest(
    req: DisposalManifestCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin")),
):
    if req.material_type not in TOXIC_MATERIALS:
        raise HTTPException(status_code=400, detail="Only hazardous materials can be dispatched via disposal manifest.")
    if req.quantity_kg <= 0:
        raise HTTPException(status_code=400, detail="Disposal weight must be greater than 0.")
    if req.disposal_cost < 0:
        raise HTTPException(status_code=400, detail="Disposal cost cannot be negative.")
    if not req.facility_name.strip():
        raise HTTPException(status_code=400, detail="Disposal facility name is required.")
    driver = (
        db.query(models.User)
        .filter(models.User.username == req.driver_name, models.User.role == "driver")
        .first()
    )
    if not driver:
        raise HTTPException(status_code=400, detail="Selected driver does not exist.")

    available_stock = _compute_material_stock(db, req.material_type)[req.material_type]
    if req.quantity_kg > available_stock + 1e-6:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient Stock! Only {available_stock:.2f}kg available for safe disposal.",
        )

    sales = db.query(models.SalesOrder).all()
    total_revenue = sum(s.total_price for s in sales if s.status == "APPROVED")
    total_costs = sum(s.total_price for s in sales if "DISP" in s.status)
    available_funds = total_revenue - total_costs

    if req.disposal_cost > available_funds + 1e-6:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient Agency Funds! You only have Rs. {available_funds:.2f} in Approved Revenue to pay.",
        )

    db.add(
        models.SalesOrder(
            buyer_id=0,
            material_type=req.material_type,
            quantity_sold_kg=req.quantity_kg,
            total_price=req.disposal_cost,
            status=f"PENDING_DISP|{req.driver_name}|{req.facility_name.strip()}",
        )
    )
    db.commit()
    return {"message": "Disposal logged and assigned to driver!"}


@app.post("/api/driver/disposal-update")
def driver_disposal_update(
    req: DriverDisposalUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "driver")),
):
    task = db.query(models.SalesOrder).filter(models.SalesOrder.id == req.task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Disposal task not found.")
    if "|" not in task.status:
        raise HTTPException(status_code=400, detail="Disposal task already completed or invalid.")

    parts = task.status.split("|", 2)
    state, driver, facility = parts[0], parts[1], parts[2]
    if current_user.role == "driver" and driver != current_user.username:
        raise HTTPException(status_code=403, detail="You are not assigned to this disposal task.")

    if req.action == "START":
        if state != "PENDING_DISP":
            raise HTTPException(status_code=400, detail="Route has already started.")
        task.status = f"EN_ROUTE_DISP|{driver}|{facility}"
    elif req.action == "DELIVER":
        if state != "EN_ROUTE_DISP":
            raise HTTPException(status_code=400, detail="Route must be started before confirming dropoff.")
        task.status = f"DISPOSED:{facility} (By: {driver})"
    else:
        raise HTTPException(status_code=400, detail="Invalid disposal action.")

    db.commit()
    return {"status": "success"}


@app.get("/api/driver/disposals/")
def get_driver_disposals(
    driver_name: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "driver")),
):
    target_driver = current_user.username if current_user.role == "driver" else (driver_name or "")
    tasks = (
        db.query(models.SalesOrder)
        .filter(
            models.SalesOrder.status.like(f"%|{target_driver}|%")
            | models.SalesOrder.status.like(f"%By: {target_driver})%")
        )
        .all()
    )
    res = []
    for t in tasks:
        if "|" in t.status:
            parts = t.status.split("|", 2)
            status_val = parts[0]
            facility = parts[2] if len(parts) > 2 else "Unknown"
        else:
            status_val = "DISPOSED"
            facility = t.status.split(":", 1)[1].split(" (")[0] if ":" in t.status else "Unknown"
        res.append(
            {
                "id": t.id,
                "material_type": t.material_type,
                "weight": t.quantity_sold_kg,
                "facility": facility,
                "status": status_val,
            }
        )
    return {"data": res}


@app.get("/api/sales/")
def get_sales(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "buyer")),
):
    query = db.query(models.SalesOrder)
    if current_user.role == "buyer":
        buyer = db.query(models.Buyer).filter(models.Buyer.username == current_user.username).first()
        if not buyer:
            return {"data": []}
        query = query.filter(models.SalesOrder.buyer_id == buyer.id)

    sales = query.all()
    buyers_by_id = {b.id: b for b in db.query(models.Buyer).all()}
    data = []
    for s in sales:
        buyer = buyers_by_id.get(s.buyer_id) if s.buyer_id > 0 else None
        status_str = s.status
        buyer_name = buyer.company_name if buyer else "Unknown"

        if s.status.startswith("DISPOSED:"):
            status_str = "SAFE DISPOSAL COMPLETED"
            buyer_name = s.status.split(":", 1)[1]
        elif s.status.startswith("PENDING_DISP|"):
            status_str = "PENDING DISPOSAL TRUCK"
            parts = s.status.split("|", 2)
            buyer_name = f"{parts[2]} (Driver: {parts[1]})"
        elif s.status.startswith("EN_ROUTE_DISP|"):
            status_str = "TOXIC WASTE EN ROUTE"
            parts = s.status.split("|", 2)
            buyer_name = f"{parts[2]} (Driver: {parts[1]})"

        data.append(
            {
                "id": s.id,
                "buyer_id": s.buyer_id,
                "buyer_name": buyer_name,
                "material_type": s.material_type,
                "quantity_sold_kg": s.quantity_sold_kg,
                "total_price": s.total_price,
                "status": status_str,
            }
        )
    return {"data": data}


@app.post("/compliance-certificates/")
def generate_certificate(
    cert: ComplianceCertificateCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin")),
):
    db_client = db.query(models.Client).filter(models.Client.id == cert.client_id).first()
    if not db_client:
        raise HTTPException(status_code=404, detail="Invalid Client Selected.")

    waste = db.query(models.InboundWaste).filter(models.InboundWaste.batch_id == cert.batch_id).first()
    if not waste:
        raise HTTPException(status_code=404, detail="Selected batch not found.")
    if waste.status != "COMPLETED":
        raise HTTPException(status_code=400, detail="Certificate can only be issued for a COMPLETED batch.")

    task = db.query(models.PickupTask).filter(models.PickupTask.id == waste.task_id).first()
    if task and task.client_id != cert.client_id:
        raise HTTPException(status_code=400, detail="Selected batch does not belong to the selected client.")

    jobs = db.query(models.JobCard).filter(models.JobCard.batch_id == cert.batch_id).all()
    workers = sorted({j.worker_name for j in jobs if j.worker_name})
    worker_name_str = ", ".join(workers) if workers else "Authorised Staff"

    secure_hash = hashlib.sha256(f"{cert.client_id}-{cert.batch_id}-{datetime.now(timezone.utc).isoformat()}".encode()).hexdigest()
    db.add(models.ComplianceCertificate(client_id=cert.client_id, batch_id=cert.batch_id, certificate_hash=secure_hash))
    db.commit()
    return {"hash": secure_hash, "client_name": db_client.name, "worker_name": worker_name_str}


@app.get("/api/export/sales")
def export_sales_csv(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin")),
):
    sales_records = db.query(models.SalesOrder).all()
    buyers_by_id = {b.id: b for b in db.query(models.Buyer).all()}

    output = StringIO()
    writer = csv.writer(output)

    writer.writerow(["========================================================================================"])
    writer.writerow(["E-WASTE MASTER ERP - OFFICIAL GOVERNMENT SALES & DISPOSAL AUDIT REPORT"])
    writer.writerow(["Generated On:", datetime.now().strftime("%d %B %Y, %H:%M:%S")])
    writer.writerow(["Facility Location:", "123 Eco-Factory Industrial Area, Bengaluru, Karnataka, India"])
    writer.writerow(["========================================================================================"])
    writer.writerow([])

    writer.writerow(["Record ID", "Partner / Facility", "Material Tracked", "Weight Processed", "Financial Value (INR)", "Status", "Audit Timestamp"])

    total_revenue = 0.0
    total_costs = 0.0
    total_weight = 0.0

    for s in sales_records:
        if "DISP" in s.status or "TOXIC" in s.status or "DISPOSED" in s.status:
            val_str = f"- Rs. {s.total_price:,.2f} (Agency Cost)"
            total_costs += s.total_price
            partner = s.status.split(":", 1)[1] if ":" in s.status else s.status.replace("|", " - ")
        else:
            val_str = f"Rs. {s.total_price:,.2f}"
            if s.status == "APPROVED":
                total_revenue += s.total_price
            buyer = buyers_by_id.get(s.buyer_id)
            partner = f"{buyer.company_name} (PRTNR-{s.buyer_id:04d})" if buyer else f"PRTNR-{s.buyer_id:04d}"

        total_weight += s.quantity_sold_kg

        writer.writerow(
            [
                f"AUDIT-REC-{s.id:04d}",
                _safe_csv_cell(partner),
                _safe_csv_cell(s.material_type),
                f"{s.quantity_sold_kg:.2f} kg",
                val_str,
                _safe_csv_cell(s.status.replace("_", " ")),
                datetime.now().strftime("%Y-%m-%d"),
            ]
        )

    writer.writerow([])
    writer.writerow(["========================================================================================"])
    writer.writerow(["END OF AUDIT REPORT SUMMARY"])
    writer.writerow(["Total Material Processed:", f"{total_weight:,.2f} kg"])
    writer.writerow(["Total Approved Revenue:", f"Rs. {total_revenue:,.2f}"])
    writer.writerow(["Total Safe Disposal Costs:", f"Rs. {total_costs:,.2f}"])
    writer.writerow(["Net Environmental Profit:", f"Rs. {(total_revenue - total_costs):,.2f}"])
    writer.writerow(["========================================================================================"])

    csv_bytes = output.getvalue().encode("utf-8-sig")

    return StreamingResponse(
        iter([csv_bytes]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=EWaste_Full_Audit_Report.csv"},
    )


@app.get("/api/export/certificate")
def download_certificate_pdf(
    batch_id: int,
    client_id: int,
    hash_val: str = "",
    client_name: str = "",
    worker_name: str = "",
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin")),
):
    client = db.query(models.Client).filter(models.Client.id == client_id).first()
    if not client:
        raise HTTPException(status_code=404, detail="Client not found.")

    waste = db.query(models.InboundWaste).filter(models.InboundWaste.batch_id == batch_id).first()
    if not waste:
        raise HTTPException(status_code=404, detail="Batch not found.")

    cert_record = (
        db.query(models.ComplianceCertificate)
        .filter(
            models.ComplianceCertificate.batch_id == batch_id,
            models.ComplianceCertificate.client_id == client_id,
        )
        .order_by(models.ComplianceCertificate.id.desc())
        .first()
    )
    resolved_hash = cert_record.certificate_hash if cert_record else hash_val
    resolved_client_name = client.name or client_name or "Valued Partner"
    client_address = client.address if client.address else "Address details not provided"
    weight = float(waste.actual_arrived_weight or 0.0)

    jobs = db.query(models.JobCard).filter(models.JobCard.batch_id == batch_id).all()
    workers = sorted({j.worker_name for j in jobs if j.worker_name})
    resolved_worker_name = ", ".join(workers) if workers else (worker_name or "Authorised Staff")

    job_ids = [j.id for j in jobs]
    extracted_mats = (
        db.query(models.ExtractedMaterial).filter(models.ExtractedMaterial.job_id.in_(job_ids)).all()
        if job_ids
        else []
    )
    mat_list = sorted({m.material_type for m in extracted_mats if m.material_type})
    materials_str = ", ".join(mat_list) if mat_list else "Mixed E-Electronics, Cables"
    if len(materials_str) > 70:
        materials_str = materials_str[:67] + "..."

    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=landscape(letter))
    width, height = landscape(letter)

    primary_green = "#0B5B3E"
    light_green = "#4CAF50"

    p.setFillColor(HexColor(primary_green))
    path = p.beginPath()
    path.moveTo(0, height)
    path.lineTo(480, height)
    path.lineTo(410, height - 110)
    path.lineTo(0, height - 110)
    path.close()
    p.drawPath(path, stroke=0, fill=1)

    p.setFillColor(HexColor("#ffffff"))
    p.setFont("Helvetica-Bold", 18)
    p.drawString(20, height - 40, "E-Waste Master ERP Solutions")
    p.setFont("Helvetica", 10)
    p.drawString(20, height - 65, "123 Eco-Factory Industrial Area, Bengaluru, Karnataka - 560067")
    p.drawString(20, height - 85, "Environmental Protection & Safe Recycling Logistics")

    logo_path = _static_path("logo.png")
    if os.path.exists(logo_path):
        try:
            p.drawImage(logo_path, width - 200, height - 90, width=160, height=60, preserveAspectRatio=True, mask="auto")
        except Exception:
            pass

    p.setFillColor(HexColor(primary_green))
    p.setFont("Helvetica-Bold", 26)
    p.drawCentredString(width / 2, height - 160, "RECYCLING CERTIFICATE")
    p.setStrokeColor(HexColor(primary_green))
    p.setLineWidth(2)
    p.line(width / 2 - 180, height - 168, width / 2 + 180, height - 168)

    p.setFillColor(HexColor(primary_green))
    p.setFont("Helvetica-Bold", 12)
    p.drawString(50, height - 210, "THIS IS TO CERTIFY THAT -")

    p.setFillColor(HexColor("#000000"))
    p.setFont("Helvetica-Bold", 20)
    p.drawCentredString(width / 2 + 20, height - 210, resolved_client_name)

    p.setStrokeColor(HexColor(light_green))
    p.setDash(2, 2)
    p.line(50, height - 220, width - 50, height - 220)

    p.setFillColor(HexColor(primary_green))
    p.setFont("Helvetica-Bold", 12)
    p.drawString(50, height - 270, "LOCATED AT -")
    p.setFillColor(HexColor("#000000"))
    p.setFont("Helvetica", 14)
    p.drawCentredString(width / 2 + 20, height - 270, client_address)
    p.line(50, height - 280, width - 50, height - 280)

    p.setFillColor(HexColor(primary_green))
    p.setFont("Helvetica-Bold", 12)
    p.drawString(50, height - 330, "E-WASTE PROCESSED -")
    p.setFillColor(HexColor("#000000"))
    p.setFont("Helvetica-Bold", 12)
    p.drawString(220, height - 330, f"(Weight - {weight:.2f} Kgs).")

    p.setFillColor(HexColor(primary_green))
    p.drawString(480, height - 330, "COMPLETION DATE -")
    p.setFillColor(HexColor("#000000"))
    p.drawString(620, height - 330, datetime.now().strftime("%d-%m-%Y"))
    p.line(50, height - 340, width - 50, height - 340)

    p.setFillColor(HexColor(primary_green))
    p.setFont("Helvetica-Bold", 12)
    p.drawString(50, height - 390, "PROCESSED MATERIALS -")
    p.setFillColor(HexColor("#000000"))
    p.setFont("Helvetica", 12)
    p.drawString(220, height - 390, materials_str)
    p.line(50, height - 400, width - 50, height - 400)

    p.setFillColor(HexColor(primary_green))
    p.setFont("Helvetica-Bold", 12)
    p.drawString(50, height - 450, "PROCESSING SUPERVISED BY -")
    p.setFillColor(HexColor("#000000"))
    p.setFont("Helvetica-Bold", 12)
    p.drawString(250, height - 450, resolved_worker_name)
    p.line(50, height - 460, width - 50, height - 460)

    p.setDash()

    sig_path = _static_path("3920190247829.png")
    if os.path.exists(sig_path):
        try:
            sig = Image.open(sig_path).convert("RGBA")
            bg = Image.new("RGB", sig.size, (255, 255, 255))
            bg.paste(sig, (0, 0), sig)
            p.drawImage(ImageReader(bg), 50, 90, width=120, height=60, preserveAspectRatio=True)
        except Exception:
            pass

    p.setStrokeColor(HexColor(light_green))
    p.setLineWidth(1)
    p.line(50, 85, 250, 85)

    p.setFillColor(HexColor(primary_green))
    p.setFont("Helvetica-Bold", 12)
    p.drawString(50, 70, "Manager Signature")

    p.setFillColor(HexColor("#000000"))
    p.setFont("Helvetica-Bold", 10)
    p.drawString(50, 55, "[ Secure Cryptographic Signature ]")
    p.setFont("Courier", 8)
    p.drawString(50, 43, resolved_hash[:32])
    p.drawString(50, 33, resolved_hash[32:])

    seal_path = _static_path("seal.png")
    if os.path.exists(seal_path):
        try:
            seal_img = Image.open(seal_path).convert("RGBA")
            seal_bg = Image.new("RGB", seal_img.size, (255, 255, 255))
            seal_bg.paste(seal_img, (0, 0), seal_img)
            p.drawImage(ImageReader(seal_bg), 620, 50, width=110, height=110, preserveAspectRatio=True)
        except Exception:
            pass

    p.setFillColor(HexColor("#000000"))
    p.setFont("Helvetica-Bold", 12)
    p.drawCentredString(480, 110, datetime.now().strftime("%d - %b - %Y"))
    p.setStrokeColor(HexColor(light_green))
    p.line(410, 100, 550, 100)
    p.setFillColor(HexColor(primary_green))
    p.drawCentredString(480, 85, "Date of Issue")

    p.setFillColor(HexColor("#8BC34A"))
    path1 = p.beginPath()
    path1.moveTo(width - 120, 0)
    path1.lineTo(width, 180)
    path1.lineTo(width, 0)
    path1.close()
    p.drawPath(path1, stroke=0, fill=1)

    p.setFillColor(HexColor(primary_green))
    path2 = p.beginPath()
    path2.moveTo(width - 60, 0)
    path2.lineTo(width, 90)
    path2.lineTo(width, 0)
    path2.close()
    p.drawPath(path2, stroke=0, fill=1)

    p.showPage()
    p.save()
    buffer.seek(0)
    return StreamingResponse(
        buffer,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=Compliance_Certificate_Batch_{batch_id}.pdf"},
    )


@app.get("/api/export/invoice/{order_id}")
def download_invoice(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_roles("admin", "buyer")),
):
    order = db.query(models.SalesOrder).filter(models.SalesOrder.id == order_id).first()
    if not order or order.buyer_id == 0:
        raise HTTPException(status_code=404, detail="Invoice not found or invalid.")
    buyer = db.query(models.Buyer).filter(models.Buyer.id == order.buyer_id).first()

    if current_user.role == "buyer":
        if not buyer or buyer.username != current_user.username:
            raise HTTPException(status_code=403, detail="Access denied for this invoice.")

    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter

    primary_green = "#3E7341"
    p.setFillColor(HexColor(primary_green))
    p.rect(0, height - 40, width, 40, fill=1, stroke=0)

    p.setFillColor(HexColor("#333333"))
    p.setFont("Helvetica", 36)
    p.drawString(50, height - 100, "TAX INVOICE")

    logo_path = _static_path("logo.png")
    if os.path.exists(logo_path):
        try:
            p.drawImage(logo_path, width - 200, height - 110, width=150, height=45, preserveAspectRatio=True, mask="auto")
        except Exception:
            pass

    p.setFont("Helvetica-Bold", 10)
    p.setFillColor(HexColor("#7f8c8d"))
    p.drawString(50, height - 150, "BILL TO")
    p.drawString(220, height - 150, "SHIP TO")
    p.drawString(410, height - 150, "INVOICE #")
    p.drawString(410, height - 165, "INVOICE DATE")
    p.drawString(410, height - 180, "GOV LICENSE")

    p.setFillColor(HexColor("#000000"))
    p.setFont("Helvetica", 10)
    company_name = buyer.company_name if buyer else "Marketplace Partner"
    license_no = buyer.license_number if buyer else "N/A"

    p.drawString(50, height - 165, company_name)
    p.drawString(50, height - 180, "Corporate Headquarters")
    p.drawString(220, height - 165, company_name)
    p.drawString(220, height - 180, "Receiving Facility")

    p.drawString(500, height - 150, f"INV-{order.id:04d}")
    p.drawString(500, height - 165, datetime.now().strftime("%d/%m/%Y"))
    p.drawString(500, height - 180, license_no)

    p.setStrokeColor(HexColor("#cccccc"))
    p.line(50, height - 210, width - 50, height - 210)

    p.setFont("Helvetica", 16)
    p.drawCentredString(width / 2, height - 240, "E-Waste Master ERP Solutions")
    p.setFont("Helvetica", 10)
    p.drawCentredString(width / 2, height - 255, "123 Eco-Factory Industrial Area")
    p.drawCentredString(width / 2, height - 270, "Bengaluru, Karnataka, India")

    p.line(50, height - 290, width - 50, height - 290)

    p.setFillColor(HexColor(primary_green))
    p.rect(50, height - 330, width - 100, 25, fill=1, stroke=0)
    p.setFillColor(HexColor("#ffffff"))
    p.setFont("Helvetica-Bold", 10)
    p.drawString(60, height - 322, "DESCRIPTION")
    p.drawString(305, height - 322, "UNIT PRICE")
    p.drawString(405, height - 322, "QTY (KG)")
    p.drawString(485, height - 322, "AMOUNT")

    rate = order.total_price / order.quantity_sold_kg if order.quantity_sold_kg > 0 else 0

    p.setFillColor(HexColor("#f9f9f9"))
    p.rect(50, height - 355, width - 100, 25, fill=1, stroke=0)

    p.setFillColor(HexColor("#000000"))
    p.setFont("Helvetica", 10)
    p.drawString(60, height - 347, order.material_type)
    p.drawString(305, height - 347, f"Rs. {rate:,.2f}")
    p.drawString(405, height - 347, f"{order.quantity_sold_kg:.2f}")
    p.drawString(485, height - 347, f"Rs. {order.total_price:,.2f}")

    gst = order.total_price * 0.18
    grand_total = order.total_price + gst

    p.setFont("Helvetica", 10)
    p.setFillColor(HexColor("#7f8c8d"))
    p.drawString(355, height - 400, "SUBTOTAL")
    p.drawString(355, height - 415, "GST (18%)")

    p.setFillColor(HexColor("#000000"))
    p.drawString(485, height - 400, f"Rs. {order.total_price:,.2f}")
    p.drawString(485, height - 415, f"Rs. {gst:,.2f}")

    p.line(355, height - 430, width - 50, height - 430)

    p.setFont("Helvetica", 12)
    p.setFillColor(HexColor("#7f8c8d"))
    p.drawString(355, height - 455, "TAX INVOICE TOTAL")
    p.setFont("Helvetica-Bold", 12)
    p.setFillColor(HexColor("#000000"))
    p.drawString(485, height - 455, f"Rs. {grand_total:,.2f}")

    sig_path = _static_path("3920190247829.png")
    if os.path.exists(sig_path):
        try:
            sig = Image.open(sig_path).convert("RGBA")
            bg = Image.new("RGB", sig.size, (255, 255, 255))
            bg.paste(sig, (0, 0), sig)
            p.drawImage(ImageReader(bg), 400, height - 540, width=150, height=75, preserveAspectRatio=True)
        except Exception:
            pass

    seal_path = _static_path("seal.png")
    if os.path.exists(seal_path):
        try:
            seal_img = Image.open(seal_path).convert("RGBA")
            seal_bg = Image.new("RGB", seal_img.size, (255, 255, 255))
            seal_bg.paste(seal_img, (0, 0), seal_img)
            p.drawImage(ImageReader(seal_bg), 430, height - 640, width=90, height=90, preserveAspectRatio=True)
        except Exception:
            pass

    p.setFont("Helvetica-Bold", 10)
    p.setFillColor(HexColor("#7f8c8d"))
    p.drawString(50, 100, "TERMS & CONDITIONS")
    p.setFillColor(HexColor("#000000"))
    p.drawString(50, 85, "Payment is due within 15 days")
    p.setFont("Helvetica", 10)
    p.drawString(50, 60, "Please make checks/transfers payable to: E-Waste Master ERP Solutions")

    p.setFillColor(HexColor(primary_green))
    p.rect(0, 0, width, 25, fill=1, stroke=0)

    p.showPage()
    p.save()
    buffer.seek(0)
    return StreamingResponse(
        buffer,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=Invoice_INV-{order.id:04d}.pdf"},
    )


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    logo_path = _static_path("logo.png")
    if os.path.exists(logo_path):
        return FileResponse(logo_path, media_type="image/png")
    return Response(status_code=204)


@app.get("/")
def redirect_to_dashboard():
    return RedirectResponse(url="/dashboard")


@app.get("/dashboard", response_class=HTMLResponse)
async def serve_ui(request: Request):
    return templates.TemplateResponse(request=request, name="index.html")
