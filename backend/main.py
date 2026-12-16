from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import services
from database import Base, SessionLocal, engine, get_db
from models import Event, Loan, Maintenance, Tool, User
from schemas import (
    Credential, DeviceSync, EventAck, EventIn, HeartbeatIn, MaintenanceIn, MaintenanceOut,
    SlotIn, ToolIn, ToolOut, ToolReplaceIn, UserIn, UserOut,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    services.migrate(engine)      # ajusta bancos criados em versões anteriores
    with SessionLocal() as db:
        services.seed(db)
    yield


app = FastAPI(title="API Armário Inteligente", version="1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.get("/", include_in_schema=False)
def dashboard():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health", tags=["Sistema"])
def health():
    return {"status": "ok", "message": "API do Armário Inteligente"}


# ======================================================== Dispositivo (ESP32)

@app.post("/api/events", response_model=EventAck, tags=["Dispositivo"])
def receive_event(data: EventIn, db: Session = Depends(get_db)):
    event, duplicate = services.process_event(db, data)
    return EventAck(ok=True, duplicate=duplicate, event_id=data.event_id)


@app.post("/api/device/heartbeat", tags=["Dispositivo"])
def heartbeat(data: HeartbeatIn, db: Session = Depends(get_db)):
    services.save_heartbeat(db, data)
    return {"ok": True}


@app.get("/api/device/sync", response_model=DeviceSync, tags=["Dispositivo"])
def device_sync(db: Session = Depends(get_db)):
    """Lista de credenciais autorizadas + últimos ids, para o ESP32 operar offline e não repetir ids."""
    users = db.query(User).filter(User.authorized.is_(True)).all()
    last_event, last_session = services.last_ids(db)
    return DeviceSync(
        credentials=[Credential(uid=u.uid, user_id=u.id) for u in users],
        last_event_id=last_event,
        last_session_id=last_session,
        disabled_positions=services.disabled_positions(db),
    )


# ======================================================== Dashboard

@app.get("/api/status", tags=["Dashboard"])
def status(db: Session = Depends(get_db)):
    return services.current_status(db)


@app.get("/api/events", tags=["Dashboard"])
def list_events(
    type: str | None = None,
    user_id: int | None = None,
    tool_id: int | None = None,
    limit: int = Query(200, le=2000),
    db: Session = Depends(get_db),
):
    q = db.query(Event)
    if type:
        q = q.filter(Event.type.in_(type.split(",")))
    if user_id:
        q = q.filter(Event.user_id == user_id)
    if tool_id:
        q = q.filter(Event.tool_id == tool_id)
    return [services.event_to_dict(e) for e in q.order_by(Event.occurred_at.desc()).limit(limit)]


@app.get("/api/occurrences", tags=["Dashboard"])
def occurrences(limit: int = 100, db: Session = Depends(get_db)):
    q = db.query(Event).filter(Event.type.in_(
        ["ACCESS_DENIED", "DOOR_TIMEOUT", "ACCESS_EXPIRED", "SLOT_DISABLED", "SLOT_ENABLED"]))
    return [services.event_to_dict(e) for e in q.order_by(Event.occurred_at.desc()).limit(limit)]


@app.get("/api/loans", tags=["Dashboard"])
def list_loans(
    user_id: int | None = None,
    tool_id: int | None = None,
    open: bool | None = None,
    limit: int = Query(200, le=2000),
    db: Session = Depends(get_db),
):
    q = db.query(Loan)
    if user_id:
        q = q.filter((Loan.borrower_id == user_id) | (Loan.returner_id == user_id))
    if tool_id:
        q = q.filter(Loan.tool_id == tool_id)
    if open is not None:
        q = q.filter(Loan.returned_at.is_(None) if open else Loan.returned_at.is_not(None))
    return [services.loan_to_dict(l) for l in q.order_by(Loan.borrowed_at.desc()).limit(limit)]


@app.get("/api/metrics", tags=["Dashboard"])
def get_metrics(db: Session = Depends(get_db)):
    return services.metrics(db)


@app.get("/api/maintenance", tags=["Manutenção"])
def get_maintenance(db: Session = Depends(get_db)):
    return services.maintenance_status(db)


@app.post("/api/maintenance/{tool_id}", response_model=MaintenanceOut, tags=["Manutenção"])
def confirm_maintenance(tool_id: int, data: MaintenanceIn, db: Session = Depends(get_db)):
    if db.get(Tool, tool_id) is None:
        raise HTTPException(404, "Ferramenta não encontrada")
    m = Maintenance(tool_id=tool_id, admin_name=data.admin_name, notes=data.notes)
    db.add(m)
    db.commit()
    db.refresh(m)
    return m


@app.get("/api/maintenance/{tool_id}/history", response_model=list[MaintenanceOut], tags=["Manutenção"])
def maintenance_history(tool_id: int, db: Session = Depends(get_db)):
    return db.query(Maintenance).filter_by(tool_id=tool_id).order_by(Maintenance.performed_at.desc()).all()


# ======================================================== Administração

@app.get("/api/users", response_model=list[UserOut], tags=["Administração"])
def list_users(db: Session = Depends(get_db)):
    return db.query(User).order_by(User.name).all()


@app.post("/api/users", response_model=UserOut, tags=["Administração"])
def create_user(data: UserIn, db: Session = Depends(get_db)):
    user = User(**data.model_dump())
    user.uid = services.normalize_uid(user.uid)
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "UID já cadastrado")
    db.refresh(user)
    return user


@app.put("/api/users/{user_id}", response_model=UserOut, tags=["Administração"])
def update_user(user_id: int, data: UserIn, db: Session = Depends(get_db)):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "Usuário não encontrado")
    for k, v in data.model_dump().items():
        setattr(user, k, v)
    user.uid = services.normalize_uid(user.uid)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "UID já cadastrado")
    db.refresh(user)
    return user


@app.get("/api/tools", response_model=list[ToolOut], tags=["Administração"])
def list_tools(all: bool = False, db: Session = Depends(get_db)):
    """Padrão: só as ferramentas que estão no armário. ?all=true inclui as substituídas (filtros do histórico)."""
    q = db.query(Tool)
    if not all:
        q = q.filter(Tool.active.is_(True))
    return q.order_by(Tool.active.desc(), Tool.position, Tool.replaced_at.desc()).all()


@app.post("/api/tools/{tool_id}/replace", response_model=ToolOut, tags=["Administração"])
def replace_tool(tool_id: int, data: ToolReplaceIn, db: Session = Depends(get_db)):
    """Troca a ferramenta de uma posição por outra, preservando o histórico da antiga."""
    tool = db.get(Tool, tool_id)
    if tool is None or not tool.active:
        raise HTTPException(404, "Ferramenta não encontrada no armário")
    if services._open_loan(db, tool.id) is not None:
        raise HTTPException(409, "Essa ferramenta está emprestada. Registre a devolução antes de trocar.")
    return services.replace_tool(db, tool, data.name, data.max_loans, data.max_minutes_out)


@app.get("/api/unknown-cards", tags=["Administração"])
def unknown_cards(since: datetime | None = None, db: Session = Depends(get_db)):
    """Cartões negados que ainda não estão cadastrados. server_time serve de marco para o modo cadastro."""
    return {"server_time": services.now(), "cards": services.unknown_cards(db, since)}


@app.get("/api/slots", tags=["Administração"])
def list_slots(db: Session = Depends(get_db)):
    """Estado (ativo/desativado) das 4 posições."""
    return services.slots_list(db)


@app.patch("/api/slots/{position}", tags=["Administração"])
def update_slot(position: int, data: SlotIn, db: Session = Depends(get_db)):
    """Ativa ou desativa um slot. O ESP32 recebe a mudança no próximo sync (até 15 s)."""
    if not 1 <= position <= 4:
        raise HTTPException(404, "Slot inexistente (use 1 a 4)")
    services.set_slot(db, position, data.enabled, data.reason, data.admin_name)
    return services.slots_list(db)


@app.put("/api/tools/{tool_id}", response_model=ToolOut, tags=["Administração"])
def update_tool(tool_id: int, data: ToolIn, db: Session = Depends(get_db)):
    tool = db.get(Tool, tool_id)
    if tool is None or not tool.active:
        raise HTTPException(404, "Ferramenta não encontrada no armário")
    for k, v in data.model_dump().items():
        setattr(tool, k, v)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Posição já ocupada por outra ferramenta")
    db.refresh(tool)
    return tool


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
