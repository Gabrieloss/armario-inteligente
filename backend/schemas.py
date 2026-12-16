from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

EventType = Literal[
    "ACCESS_GRANTED",   # RFID autorizado, trava liberada, sessão iniciada
    "ACCESS_DENIED",    # RFID não autorizado
    "ACCESS_EXPIRED",   # liberado, mas a porta não foi aberta a tempo -> retrancou
    "DOOR_OPENED",      # Hall detectou porta aberta
    "DOOR_CLOSED",      # Hall detectou porta fechada -> sessão encerrada
    "DOOR_TIMEOUT",     # porta aberta além do limite (ocorrência)
    "TOOL_REMOVED",     # presente -> ausente entre abertura e fechamento
    "TOOL_RETURNED",    # ausente -> presente entre abertura e fechamento
]
# Gerados pela PRÓPRIA API (não pelo ESP32) quando um slot é ativado/desativado no dashboard.
SLOT_EVENT_TYPES = ("SLOT_DISABLED", "SLOT_ENABLED")


# ---------- Dispositivo (ESP32) ----------

class EventIn(BaseModel):
    event_id: int = Field(..., ge=1, description="Contador único do ESP32 (idempotência)")
    type: EventType
    session_id: int | None = Field(None, ge=1)
    uid: str | None = Field(None, max_length=32)
    position: int | None = Field(None, ge=1, le=4)
    age_ms: int = Field(0, ge=0, description="Há quantos ms o evento ocorreu (tempo na fila do ESP32)")


class EventAck(BaseModel):
    ok: bool
    duplicate: bool
    event_id: int


class HeartbeatIn(BaseModel):
    state: str
    door_open: bool
    sensors: list[int] = Field(..., min_length=4, max_length=4)  # 1 presente, 0 ausente, -1 não conectado
    pending_events: int = 0
    rssi: int | None = None


class Credential(BaseModel):
    uid: str
    user_id: int


class DeviceSync(BaseModel):
    credentials: list[Credential]
    last_event_id: int
    last_session_id: int
    disabled_positions: list[int] = []   # slots desativados no dashboard -> ESP32 ignora


# ---------- Administração ----------

class UserIn(BaseModel):
    name: str = Field(..., min_length=1)
    uid: str = Field(..., min_length=4, max_length=32)
    authorized: bool = True
    is_admin: bool = False


class UserOut(UserIn):
    model_config = ConfigDict(from_attributes=True)
    id: int
    created_at: datetime | None


class ToolIn(BaseModel):
    name: str = Field(..., min_length=1)
    position: int = Field(..., ge=1, le=4)
    max_loans: int | None = Field(None, ge=1)
    max_minutes_out: int | None = Field(None, ge=1)
    active: bool = True


class ToolOut(ToolIn):
    model_config = ConfigDict(from_attributes=True)
    id: int
    position: int | None          # None = ferramenta substituída (fora do armário)
    replaced_at: datetime | None = None


class ToolReplaceIn(BaseModel):
    """Nova ferramenta que entra na posição de uma antiga."""
    name: str = Field(..., min_length=1)
    max_loans: int | None = Field(None, ge=1)
    max_minutes_out: int | None = Field(None, ge=1)


class SlotIn(BaseModel):
    """Ativar/desativar um slot pelo dashboard."""
    enabled: bool
    reason: str | None = Field(None, max_length=200)
    admin_name: str | None = Field(None, max_length=80)


class MaintenanceIn(BaseModel):
    admin_name: str | None = None
    notes: str | None = None


class MaintenanceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    tool_id: int
    performed_at: datetime
    admin_name: str | None
    notes: str | None
