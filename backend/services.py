"""Regras de negócio: processamento de eventos, empréstimos, indicadores e manutenção."""
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from models import AccessSession, DeviceStatus, Event, Loan, Maintenance, Slot, Tool, User, now
from schemas import EventIn, HeartbeatIn

DEVICE_ONLINE_SECONDS = 45      # sem heartbeat por mais que isso -> dispositivo offline
PROLONGED_LOAN_MINUTES = 120    # empréstimo aberto há mais que isso -> "prolongado"


def normalize_uid(uid: str | None) -> str | None:
    if uid is None:
        return None
    return uid.replace(" ", "").replace(":", "").upper()


# ---------------------------------------------------------------- migração do banco

def migrate(engine) -> None:
    """Atualiza um armario.db antigo sem perder dados (create_all só cria tabelas novas,
    não altera as existentes).
    tools.position passou a aceitar NULL (ferramenta substituída) e ganhou replaced_at.
    O SQLite não consegue tirar o NOT NULL de uma coluna com ALTER TABLE, então a tabela
    é recriada: cria tools_new -> copia as linhas -> apaga tools -> renomeia tools_new.
    Os ids são copiados iguais, então eventos/empréstimos continuam apontando certo."""
    with engine.begin() as conn:   # begin() = transação: ou faz tudo, ou nada
        cols = {row[1]: row for row in conn.exec_driver_sql("PRAGMA table_info(tools)")}
        # cada row: (cid, nome, tipo, notnull, default, pk)
        if "replaced_at" in cols and cols["position"][3] == 0:
            return   # já está na versão nova
        conn.exec_driver_sql("""
            CREATE TABLE tools_new (
                id INTEGER NOT NULL,
                name VARCHAR NOT NULL,
                position INTEGER,
                max_loans INTEGER,
                max_minutes_out INTEGER,
                active BOOLEAN NOT NULL,
                replaced_at DATETIME,
                PRIMARY KEY (id),
                UNIQUE (position)
            )""")
        conn.exec_driver_sql("""
            INSERT INTO tools_new (id, name, position, max_loans, max_minutes_out, active)
            SELECT id, name, position, max_loans, max_minutes_out, active FROM tools""")
        conn.exec_driver_sql("DROP TABLE tools")
        conn.exec_driver_sql("ALTER TABLE tools_new RENAME TO tools")


# ---------------------------------------------------------------- eventos

def process_event(db: Session, data: EventIn) -> tuple[Event, bool]:
    """Grava o evento e atualiza sessão/empréstimo. Retorna (evento, duplicado)."""
    existing = db.query(Event).filter_by(device_event_id=data.event_id).first()
    if existing:
        return existing, True  # reenvio do ESP32: já processado, apenas confirma

    occurred_at = now() - timedelta(milliseconds=data.age_ms)
    uid = normalize_uid(data.uid)

    session = None
    if data.session_id is not None:
        session = db.query(AccessSession).filter_by(device_session_id=data.session_id).first()

    user = db.query(User).filter_by(uid=uid).first() if uid else None
    if user is None and session is not None:
        user = session.user

    tool = None
    if data.position is not None:
        tool = db.query(Tool).filter_by(position=data.position).first()

    event = Event(
        device_event_id=data.event_id,
        type=data.type,
        device_session_id=data.session_id,
        uid=uid,
        user_id=user.id if user else None,
        tool_id=tool.id if tool else None,
        position=data.position,
        occurred_at=occurred_at,
    )
    db.add(event)

    if data.type == "ACCESS_GRANTED" and data.session_id is not None and session is None:
        db.add(AccessSession(
            device_session_id=data.session_id,
            user_id=user.id if user else None,
            uid=uid or "?",
            started_at=occurred_at,
        ))

    elif data.type in ("DOOR_CLOSED", "ACCESS_EXPIRED") and session is not None:
        session.ended_at = occurred_at
        session.status = "CLOSED" if data.type == "DOOR_CLOSED" else "EXPIRED"

    elif data.type == "TOOL_REMOVED" and tool is not None:
        open_loan = _open_loan(db, tool.id)
        if open_loan is None:
            db.add(Loan(
                tool_id=tool.id,
                borrower_id=user.id if user else None,
                borrowed_at=occurred_at,
                borrow_session_id=data.session_id,
            ))

    elif data.type == "TOOL_RETURNED" and tool is not None:
        open_loan = _open_loan(db, tool.id)
        if open_loan is not None:
            open_loan.returner_id = user.id if user else None
            open_loan.returned_at = occurred_at
            open_loan.return_session_id = data.session_id

    db.commit()
    db.refresh(event)
    return event, False


def _open_loan(db: Session, tool_id: int) -> Loan | None:
    return (db.query(Loan)
            .filter(Loan.tool_id == tool_id, Loan.returned_at.is_(None))
            .order_by(Loan.borrowed_at.desc())
            .first())


def save_heartbeat(db: Session, data: HeartbeatIn) -> None:
    status = db.get(DeviceStatus, 1) or DeviceStatus(id=1)
    status.last_seen = now()
    status.state = data.state
    status.door_open = data.door_open
    status.sensors = ",".join(str(s) for s in data.sensors)
    status.pending_events = data.pending_events
    status.rssi = data.rssi
    db.merge(status)
    db.commit()


def disabled_positions(db: Session) -> list[int]:
    """Posições desativadas, enviadas ao ESP32 no /api/device/sync."""
    return [s.position for s in db.query(Slot).filter(Slot.enabled.is_(False)).order_by(Slot.position)]


def set_slot(db: Session, position: int, enabled: bool, reason: str | None, admin: str | None) -> Slot:
    """Ativa/desativa um slot e grava um evento SLOT_DISABLED/SLOT_ENABLED (aparece em Ocorrências).
    Esses eventos nascem na API, não no ESP32. Como events.device_event_id é obrigatório e único,
    eles usam ids NEGATIVOS (-1, -2, ...): não colidem com os do ESP32 (positivos) e não
    atrapalham o last_event_id do sync (que usa o MAIOR id)."""
    slot = db.get(Slot, position) or Slot(position=position)
    changed = slot.enabled is None or bool(slot.enabled) != enabled
    slot.enabled = enabled
    slot.reason = (reason or None) if not enabled else None
    slot.updated_by = admin or None
    slot.updated_at = now()
    db.merge(slot)
    if changed:
        min_id = db.query(func.min(Event.device_event_id)).scalar() or 0
        tool = db.query(Tool).filter_by(position=position, active=True).first()
        db.add(Event(
            device_event_id=min(min_id, 0) - 1,
            type="SLOT_ENABLED" if enabled else "SLOT_DISABLED",
            tool_id=tool.id if tool else None,
            position=position,
            uid=None,
            occurred_at=now(),
        ))
    db.commit()
    return db.get(Slot, position)


def slots_list(db: Session) -> list[dict]:
    return [{"position": s.position, "enabled": s.enabled, "reason": s.reason,
             "updated_by": s.updated_by, "updated_at": s.updated_at}
            for s in db.query(Slot).order_by(Slot.position)]


def last_ids(db: Session) -> tuple[int, int]:
    last_event = db.query(func.max(Event.device_event_id)).scalar() or 0
    last_session = db.query(func.max(AccessSession.device_session_id)).scalar() or 0
    return last_event, last_session


# ---------------------------------------------------------------- consultas

def _minutes(start: datetime, end: datetime | None) -> float:
    return max(((end or now()) - start).total_seconds() / 60, 0.0)


def device_info(db: Session) -> dict:
    status = db.get(DeviceStatus, 1)
    if status is None or status.last_seen is None:
        return {"online": False, "last_seen": None, "state": None, "door_open": None,
                "sensors": [-1, -1, -1, -1], "pending_events": None, "rssi": None}
    online = (now() - status.last_seen).total_seconds() <= DEVICE_ONLINE_SECONDS
    return {
        "online": online,
        "last_seen": status.last_seen,
        "state": status.state,
        "door_open": status.door_open,
        "sensors": [int(s) for s in status.sensors.split(",")] if status.sensors else [-1] * 4,
        "pending_events": status.pending_events,
        "rssi": status.rssi,
    }


def current_status(db: Session) -> dict:
    device = device_info(db)
    maint = {m["tool_id"]: m for m in maintenance_status(db)}
    slots = {s.position: s for s in db.query(Slot).all()}
    tools = []
    for tool in db.query(Tool).filter(Tool.active.is_(True)).order_by(Tool.position).all():
        loan = _open_loan(db, tool.id)
        # Ferramenta que nunca entrou nem saiu do armário numa sessão não é considerada
        # "dentro": fica AGUARDANDO até a primeira guarda (TOOL_RETURNED) ser registrada.
        has_moves = (db.query(Event.id)
                     .filter(Event.tool_id == tool.id, Event.type.in_(["TOOL_REMOVED", "TOOL_RETURNED"]))
                     .first() is not None)
        tools.append({
            "id": tool.id,
            "name": tool.name,
            "position": tool.position,
            "status": "RETIRADA" if loan else "DISPONIVEL" if has_moves else "AGUARDANDO",
            "borrower": loan.borrower.name if loan and loan.borrower else None,
            "since": loan.borrowed_at if loan else None,
            "sensor": device["sensors"][tool.position - 1] if device["online"] else None,
            "needs_maintenance": maint.get(tool.id, {}).get("needs_maintenance", False),
            # slot desativado: o ESP32 não lê essa posição
            "slot_enabled": slots[tool.position].enabled if tool.position in slots else True,
            "slot_reason": slots[tool.position].reason if tool.position in slots else None,
        })
    return {"device": device, "tools": tools}


def loan_to_dict(loan: Loan) -> dict:
    return {
        "id": loan.id,
        "tool_id": loan.tool_id,
        "tool": loan.tool.name if loan.tool else None,
        "tool_replaced": bool(loan.tool and not loan.tool.active),   # ferramenta já saiu do armário
        "borrower": loan.borrower.name if loan.borrower else None,
        "borrowed_at": loan.borrowed_at,
        "returner": loan.returner.name if loan.returner else None,
        "returned_at": loan.returned_at,
        "minutes": round(_minutes(loan.borrowed_at, loan.returned_at), 1),
        "open": loan.returned_at is None,
    }


def event_to_dict(ev: Event) -> dict:
    return {
        "id": ev.id,
        "device_event_id": ev.device_event_id,
        "type": ev.type,
        "session_id": ev.device_session_id,
        "uid": ev.uid,
        "user": ev.user.name if ev.user else None,
        "user_id": ev.user_id,
        "tool": ev.tool.name if ev.tool else None,
        "tool_replaced": bool(ev.tool and not ev.tool.active),
        "tool_id": ev.tool_id,
        "position": ev.position,
        "occurred_at": ev.occurred_at,
        "received_at": ev.received_at,
    }


def metrics(db: Session) -> dict:
    loans = db.query(Loan).all()
    # ferramentas substituídas aparecem com a marca, para não somar com a nova de mesmo nome
    tools = {t.id: t.name if t.active else f"{t.name} (substituída)" for t in db.query(Tool).all()}
    users = {u.id: u.name for u in db.query(User).all()}

    per_tool = defaultdict(int)
    per_user = defaultdict(int)
    minutes_out = defaultdict(float)
    durations = defaultdict(list)
    per_day = defaultdict(int)
    prolonged = []

    for loan in loans:
        tool_name = tools.get(loan.tool_id, f"#{loan.tool_id}")
        per_tool[tool_name] += 1
        per_user[users.get(loan.borrower_id, "Desconhecido")] += 1
        mins = _minutes(loan.borrowed_at, loan.returned_at)
        minutes_out[tool_name] += mins
        if loan.returned_at is not None:
            durations[tool_name].append(mins)
        elif mins >= PROLONGED_LOAN_MINUTES:
            prolonged.append(loan_to_dict(loan))
        per_day[loan.borrowed_at.date().isoformat()] += 1

    closed = [m for lst in durations.values() for m in lst]
    today = now().date()
    last7 = [(today - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]

    def count(t):
        return db.query(Event).filter(Event.type == t).count()

    return {
        "totals": {
            "loans": len(loans),
            "open_loans": sum(1 for l in loans if l.returned_at is None),
            "avg_minutes": round(sum(closed) / len(closed), 1) if closed else None,
            "access_denied": count("ACCESS_DENIED"),
            "door_timeouts": count("DOOR_TIMEOUT"),
            "sessions": db.query(AccessSession).count(),
        },
        "loans_per_tool": dict(per_tool),
        "loans_per_user": dict(per_user),
        "minutes_out_per_tool": {k: round(v, 1) for k, v in minutes_out.items()},
        "avg_minutes_per_tool": {k: round(sum(v) / len(v), 1) for k, v in durations.items() if v},
        "loans_last_7_days": {d: per_day.get(d, 0) for d in last7},
        "prolonged_loans": prolonged,
        "prolonged_threshold_minutes": PROLONGED_LOAN_MINUTES,
    }


def maintenance_status(db: Session) -> list[dict]:
    result = []
    for tool in db.query(Tool).filter(Tool.active.is_(True)).order_by(Tool.position).all():
        last = (db.query(Maintenance).filter_by(tool_id=tool.id)
                .order_by(Maintenance.performed_at.desc()).first())
        cycle_start = last.performed_at if last else datetime.min

        loans = db.query(Loan).filter(Loan.tool_id == tool.id).all()
        loans_in_cycle = [l for l in loans if l.borrowed_at >= cycle_start]
        minutes = 0.0
        for l in loans:
            end = l.returned_at or now()
            if end <= cycle_start:
                continue
            minutes += _minutes(max(l.borrowed_at, cycle_start), end)

        by_loans = tool.max_loans is not None and len(loans_in_cycle) >= tool.max_loans
        by_time = tool.max_minutes_out is not None and minutes >= tool.max_minutes_out
        result.append({
            "tool_id": tool.id,
            "tool": tool.name,
            "position": tool.position,
            "cycle_start": last.performed_at if last else None,
            "loans_in_cycle": len(loans_in_cycle),
            "minutes_in_cycle": round(minutes, 1),
            "max_loans": tool.max_loans,
            "max_minutes_out": tool.max_minutes_out,
            "needs_maintenance": by_loans or by_time,
            "reason": ", ".join(r for r, ok in
                                (("limite de empréstimos", by_loans), ("limite de tempo fora", by_time)) if ok) or None,
        })
    return result


# ---------------------------------------------------------------- administração

def replace_tool(db: Session, tool: Tool, name: str, max_loans, max_minutes_out) -> Tool:
    """Troca física da ferramenta de uma posição.
    A antiga NÃO é apagada nem renomeada: fica inativa e sem posição, e todo o histórico
    (eventos, empréstimos, manutenções) continua com o nome dela. A nova ganha outro id
    e começa com histórico zerado."""
    position = tool.position
    tool.active = False
    tool.position = None          # libera a posição (UNIQUE)
    tool.replaced_at = now()
    db.flush()                    # manda o UPDATE antes do INSERT, senão a posição ainda estaria ocupada
    new_tool = Tool(name=name, position=position, max_loans=max_loans,
                    max_minutes_out=max_minutes_out, active=True)
    db.add(new_tool)
    db.commit()
    db.refresh(new_tool)
    return new_tool


def unknown_cards(db: Session, since: datetime | None = None) -> list[dict]:
    """Cartões que tentaram acesso (ACCESS_DENIED) e não estão cadastrados em users.
    Usado no cadastro: aproxima o cartão novo no leitor e ele aparece aqui."""
    known = {u.uid for u in db.query(User.uid).all()}
    q = (db.query(Event.uid, func.count(Event.id), func.max(Event.occurred_at))
         .filter(Event.type == "ACCESS_DENIED", Event.uid.is_not(None)))
    if since is not None:
        q = q.filter(Event.received_at >= since)
    rows = q.group_by(Event.uid).order_by(func.max(Event.occurred_at).desc()).all()
    return [{"uid": uid, "attempts": n, "last_seen": last}
            for uid, n, last in rows if uid not in known]


def seed(db: Session) -> None:
    """Cria dados iniciais na primeira execução."""
    if db.query(Tool).count() == 0:
        for p in range(1, 5):
            db.add(Tool(name=f"Ferramenta {p}", position=p, max_loans=10, max_minutes_out=600))
    if db.query(Slot).count() == 0:          # 4 slots, todos ativos
        for p in range(1, 5):
            db.add(Slot(position=p, enabled=True))
    if db.query(User).count() == 0:
        db.add(User(name="Usuário teste", uid="41133416", authorized=True, is_admin=True))
    db.commit()
