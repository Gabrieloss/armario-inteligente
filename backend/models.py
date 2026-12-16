from datetime import datetime

from sqlalchemy import (
    Boolean, Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import relationship

from database import Base


def now():
    # Hora local do computador servidor (America/Sao_Paulo na demonstração)
    return datetime.now()


class User(Base):
    """Usuário com credencial RFID."""
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    uid = Column(String, unique=True, nullable=False)   # UID do cartão em HEX, sem espaços. Ex.: "41133416"
    authorized = Column(Boolean, default=True, nullable=False)
    is_admin = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime, default=now)


class Tool(Base):
    """Ferramenta fixa em uma das 4 posições do armário."""
    __tablename__ = "tools"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    position = Column(Integer, unique=True, nullable=True)   # 1..4 (= índice do sensor IR + 1).
    # NULL = ferramenta que saiu do armário (foi substituída). O histórico dela continua ligado ao id.
    # UNIQUE no SQLite aceita vários NULL, então várias ferramentas antigas podem ficar sem posição.
    max_loans = Column(Integer, nullable=True)                # limite de empréstimos até manutenção (None = desativado)
    max_minutes_out = Column(Integer, nullable=True)          # limite de minutos fora até manutenção (None = desativado)
    active = Column(Boolean, default=True, nullable=False)   # False = substituída (fora do armário)
    replaced_at = Column(DateTime, nullable=True)            # quando foi substituída


class AccessSession(Base):
    """Sessão de acesso: do RFID autorizado até o fechamento da porta (ou expiração)."""
    __tablename__ = "sessions"

    id = Column(Integer, primary_key=True)
    device_session_id = Column(Integer, unique=True, nullable=False)  # id gerado pelo ESP32 (persistente na NVS)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    uid = Column(String, nullable=False)
    started_at = Column(DateTime, nullable=False)
    ended_at = Column(DateTime, nullable=True)
    status = Column(String, default="OPEN", nullable=False)  # OPEN, CLOSED, EXPIRED

    user = relationship("User")


class Event(Base):
    """Evento bruto recebido do ESP32 (log imutável)."""
    __tablename__ = "events"

    id = Column(Integer, primary_key=True)
    device_event_id = Column(Integer, unique=True, nullable=False)  # contador do ESP32 -> evita duplicar em reenvio
    type = Column(String, nullable=False)
    device_session_id = Column(Integer, nullable=True)   # None em ACCESS_DENIED
    uid = Column(String, nullable=True)                  # credencial apresentada
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    tool_id = Column(Integer, ForeignKey("tools.id"), nullable=True)
    position = Column(Integer, nullable=True)
    occurred_at = Column(DateTime, nullable=False)       # quando aconteceu (corrigido pelo atraso da fila)
    received_at = Column(DateTime, default=now, nullable=False)

    user = relationship("User")
    tool = relationship("Tool")


class Loan(Base):
    """Empréstimo: retirada e devolução, com responsáveis possivelmente diferentes."""
    __tablename__ = "loans"

    id = Column(Integer, primary_key=True)
    tool_id = Column(Integer, ForeignKey("tools.id"), nullable=False)
    borrower_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    borrowed_at = Column(DateTime, nullable=False)
    borrow_session_id = Column(Integer, nullable=True)
    returner_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    returned_at = Column(DateTime, nullable=True)
    return_session_id = Column(Integer, nullable=True)

    tool = relationship("Tool")
    borrower = relationship("User", foreign_keys=[borrower_id])
    returner = relationship("User", foreign_keys=[returner_id])


class Maintenance(Base):
    """Manutenção confirmada. A data inicia um novo ciclo de contagem (histórico preservado)."""
    __tablename__ = "maintenances"

    id = Column(Integer, primary_key=True)
    tool_id = Column(Integer, ForeignKey("tools.id"), nullable=False)
    performed_at = Column(DateTime, default=now, nullable=False)
    admin_name = Column(String, nullable=True)
    notes = Column(Text, nullable=True)

    tool = relationship("Tool")


class Slot(Base):
    """Posição física do armário (1..4) e se ela está ATIVA.
    Desativar um slot (sensor queimado, manutenção) faz o ESP32 parar de ler aquela posição
    e de gerar eventos dela. Fica separado de tools: desativar o slot não mexe na ferramenta."""
    __tablename__ = "slots"

    position = Column(Integer, primary_key=True)                # 1..4
    enabled = Column(Boolean, default=True, nullable=False)     # False = desativado
    reason = Column(String, nullable=True)                      # motivo informado ao desativar
    updated_by = Column(String, nullable=True)                  # quem ativou/desativou
    updated_at = Column(DateTime, nullable=True)


class DeviceStatus(Base):
    """Último heartbeat do ESP32 (linha única, id = 1)."""
    __tablename__ = "device_status"
    __table_args__ = (UniqueConstraint("id"),)

    id = Column(Integer, primary_key=True)
    last_seen = Column(DateTime, nullable=True)
    state = Column(String, nullable=True)          # LOCKED, ACCESS_GRANTED, DOOR_OPEN
    door_open = Column(Boolean, nullable=True)
    sensors = Column(String, nullable=True)        # ex.: "1,0,-1,-1" (1 presente, 0 ausente, -1 não conectado)
    pending_events = Column(Integer, nullable=True)
    rssi = Column(Integer, nullable=True)
