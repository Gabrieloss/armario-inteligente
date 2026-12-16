"""Simula o ESP32 enviando eventos para a API — testa backend e dashboard sem hardware.

Uso:  python simulador_esp32.py            (API em http://127.0.0.1:8000)
      python simulador_esp32.py http://IP_DO_COMPUTADOR:8000
"""
import sys
import time

import requests

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"

sync = requests.get(f"{BASE}/api/device/sync").json()
event_id = sync["last_event_id"]
session_id = sync["last_session_id"]
sensors = [1, 1, 1, 1]

UID_A = "41133416"   # usuário de teste (criado automaticamente)
UID_B = "A1B2C3D4"   # segundo usuário (criado abaixo, se não existir)
UID_X = "DEADBEEF"   # cartão não cadastrado

if not any(c["uid"] == UID_B for c in sync["credentials"]):
    requests.post(f"{BASE}/api/users", json={"name": "Segundo usuário", "uid": UID_B})


def ev(type_, uid=None, position=None, session=True, age_ms=0):
    global event_id
    event_id += 1
    body = {"event_id": event_id, "type": type_, "uid": uid, "position": position,
            "session_id": session_id if session else None, "age_ms": age_ms}
    r = requests.post(f"{BASE}/api/events", json=body)
    print(f"{type_:15} pos={position} -> {r.status_code} {r.json()}")
    return body


def hb(state="LOCKED", door=False):
    requests.post(f"{BASE}/api/device/heartbeat",
                  json={"state": state, "door_open": door, "sensors": sensors, "pending_events": 0, "rssi": -55})


def session(uid):
    global session_id
    session_id += 1
    ev("ACCESS_GRANTED", uid)
    ev("DOOR_OPENED", uid)


hb()
print("\n1) Cartão não cadastrado")
ev("ACCESS_DENIED", UID_X, session=False)

print("\n2) Usuário A retira ferramentas 1 e 2")
session(UID_A)
sensors[0] = sensors[1] = 0
ev("TOOL_REMOVED", UID_A, 1)
ev("TOOL_REMOVED", UID_A, 2)
ev("DOOR_CLOSED", UID_A)
hb()

time.sleep(1)
print("\n3) Usuário B devolve a ferramenta 1 (devolução por outro usuário)")
session(UID_B)
sensors[0] = 1
ev("TOOL_RETURNED", UID_B, 1)
ev("DOOR_TIMEOUT", UID_B)
ev("DOOR_CLOSED", UID_B)

print("\n4) Liberado mas porta não aberta")
session_id += 1
ev("ACCESS_GRANTED", UID_A)
ev("ACCESS_EXPIRED", UID_A)

print("\n5) Reenvio do mesmo evento (deve vir duplicate=true)")
event_id -= 1
ev("ACCESS_EXPIRED", UID_A)
hb()

print("\nAbra", BASE, "no navegador.")
