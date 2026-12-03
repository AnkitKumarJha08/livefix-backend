import os
import re
import time
import shutil
import hashlib
import hmac
from typing import List, Optional
from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Form, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy.orm import Session
from jose import jwt

from database import SessionLocal, init_db, UserDB, IssueDB

SECRET_KEY = "livefix-super-secret-key"
ALGORITHM = "HS256"

EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
PHONE_REGEX = re.compile(r"^\d{10}$")

def hash_password(password: str) -> str:
    salt = os.urandom(16).hex()
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        100_000
    ).hex()
    return f"{salt}${digest}"

def verify_password(plain_password: str, stored_hash: str) -> bool:
    try:
        salt, digest = stored_hash.split("$", 1)
        check = hashlib.pbkdf2_hmac(
            "sha256",
            plain_password.encode("utf-8"),
            salt.encode("utf-8"),
            100_000
        ).hex()
        return hmac.compare_digest(check, digest)
    except Exception:
        return False

app = FastAPI(title="LiveFix Multi-Role Civic API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

os.makedirs("uploads", exist_ok=True)
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")

init_db()

def seed_admin():
    db = SessionLocal()
    try:
        admin_email = "admin@livefix.app"
        if not db.query(UserDB).filter(UserDB.email == admin_email).first():
            admin_user = UserDB(
                name="Municipal Admin",
                email=admin_email,
                phone="9999999999",
                password_hash=hash_password("admin123"),
                role="admin"
            )
            db.add(admin_user)
            db.commit()
    finally:
        db.close()

seed_admin()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: dict):
        for connection in self.active_connections:
            try:
                await connection.send_json(message)
            except Exception:
                pass

manager = ConnectionManager()

class RegisterSchema(BaseModel):
    name: str
    email: str
    phone: str
    password: str
    role: str = "citizen"

class LoginSchema(BaseModel):
    email: str
    password: str
    role: Optional[str] = None

@app.post("/api/auth/register")
def register(payload: RegisterSchema, db: Session = Depends(get_db)):
    requested_role = payload.role.lower().strip()
    if requested_role == "admin":
        raise HTTPException(status_code=403, detail="Admin self-registration is disabled.")
    if requested_role not in ["citizen", "worker"]:
        raise HTTPException(status_code=400, detail="Invalid role selected.")

    clean_email = payload.email.lower().strip()
    clean_phone = payload.phone.strip()

    if not EMAIL_REGEX.match(clean_email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if not PHONE_REGEX.match(clean_phone):
        raise HTTPException(status_code=400, detail="Mobile number must be exactly 10 digits.")

    existing = db.query(UserDB).filter(UserDB.email == clean_email).first()
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")

    user = UserDB(
        name=payload.name.strip(),
        email=clean_email,
        phone=clean_phone,
        password_hash=hash_password(payload.password),
        role=requested_role
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = jwt.encode({"sub": user.email, "role": user.role}, SECRET_KEY, algorithm=ALGORITHM)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user_name": user.name,
        "email": user.email,
        "phone": user.phone,
        "role": user.role
    }

@app.post("/api/auth/login")
def login(payload: LoginSchema, db: Session = Depends(get_db)):
    user = db.query(UserDB).filter(UserDB.email == payload.email.lower().strip()).first()
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    if payload.role and user.role != payload.role.lower().strip():
        raise HTTPException(
            status_code=403,
            detail=f"This account is registered as '{user.role}', not '{payload.role}'."
        )

    token = jwt.encode({"sub": user.email, "role": user.role}, SECRET_KEY, algorithm=ALGORITHM)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user_name": user.name,
        "email": user.email,
        "phone": user.phone,
        "role": user.role
    }

@app.get("/api/workers")
def get_workers(db: Session = Depends(get_db)):
    workers = db.query(UserDB).filter(UserDB.role == "worker").all()
    return [{"id": w.id, "name": w.name, "email": w.email, "phone": w.phone} for w in workers]

@app.get("/api/issues")
def get_issues(db: Session = Depends(get_db)):
    return db.query(IssueDB).order_by(IssueDB.id.desc()).all()

@app.post("/api/issues")
async def create_issue(
    title: str = Form(...),
    category: str = Form(...),
    description: str = Form(""),
    latitude: float = Form(...),
    longitude: float = Form(...),
    citizen_email: str = Form("citizen@livefix.app"),
    photo: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db)
):
    image_url = None
    if photo and photo.filename:
        safe_name = f"{int(time.time() * 1000)}_{photo.filename}"
        file_path = os.path.join("uploads", safe_name)
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(photo.file, buffer)
        image_url = f"/uploads/{safe_name}"

    issue = IssueDB(
        title=title,
        category=category,
        description=description,
        latitude=latitude,
        longitude=longitude,
        image_url=image_url,
        citizen_email=citizen_email,
        status="PENDING"
    )
    db.add(issue)
    db.commit()
    db.refresh(issue)

    await manager.broadcast({"event": "NEW_ISSUE", "id": issue.id})
    return issue

@app.patch("/api/issues/{issue_id}")
async def update_issue(
    issue_id: int,
    status: str,
    worker_name: Optional[str] = None,
    worker_email: Optional[str] = None,
    work_notes: Optional[str] = None,
    db: Session = Depends(get_db)
):
    issue = db.query(IssueDB).filter(IssueDB.id == issue_id).first()
    if not issue:
        raise HTTPException(status_code=404, detail="Issue not found")
    issue.status = status
    if worker_name is not None:
        issue.worker_name = worker_name
    if worker_email is not None:
        issue.worker_email = worker_email
    if work_notes is not None:
        issue.work_notes = work_notes
    db.commit()
    db.refresh(issue)

    await manager.broadcast({"event": "STATUS_UPDATED", "id": issue.id, "status": issue.status})
    return issue

@app.post("/api/issues/{issue_id}/work-update")
async def worker_update_with_photo(
    issue_id: int,
    status: str = Form(...),
    work_notes: str = Form(""),
    proof_photo: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db)
):
    issue = db.query(IssueDB).filter(IssueDB.id == issue_id).first()
    if not issue:
        raise HTTPException(status_code=404, detail="Issue not found")

    issue.status = status
    if work_notes:
        issue.work_notes = work_notes

    if proof_photo and proof_photo.filename:
        safe_name = f"resolved_{int(time.time() * 1000)}_{proof_photo.filename}"
        file_path = os.path.join("uploads", safe_name)
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(proof_photo.file, buffer)
        issue.resolved_image_url = f"/uploads/{safe_name}"

    db.commit()
    db.refresh(issue)
    await manager.broadcast({"event": "WORK_UPDATED", "id": issue.id, "status": issue.status})
    return issue

@app.websocket("/ws/updates")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)