/*
 * PI5 — Armário Inteligente de Ferramentas (firmware ESP32)
 *
 * Arduino IDE 2 + core "esp32 by Espressif" (placa: DOIT ESP32 DEVKIT V1)
 * Bibliotecas: MFRC522 (GithubCommunity), ESP32Servo (Kevin Harrington), ArduinoJson 7 (Benoit Blanchon)
 *
 * Organização:
 *   - Núcleo 1 (loop): leitura dos sensores (ultrassônicos + Hall), RFID, máquina de estados, trava, LEDs e buzzer.
 *                       NUNCA espera a rede.
 *   - Núcleo 0 (networkTask): Wi-Fi, envio da fila de eventos, heartbeat e sincronização de credenciais.
 *
 * Os eventos entram numa fila (FreeRTOS). Se a rede cair, ficam guardados (RAM) e são reenviados.
 * Cada evento tem um id único persistido na flash (NVS); a API ignora ids repetidos (idempotência).
 *
 * Presença por ultrassônico HC-SR04, um no teto de cada slot.
 * Slots podem ser desativados pelo dashboard (vem no /api/device/sync e fica salvo na NVS).
 * Buzzer: alerta de porta aberta e bipes de acesso.
 * Comandos no Serial Monitor (115200): c = calibrar com os slots VAZIOS | d = liga/desliga distâncias | s = status
 */
#include <Arduino.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <SPI.h>
#include <MFRC522.h>
#include <ESP32Servo.h>
#include <Preferences.h>
#include <ArduinoJson.h>

// ============================================================ CONFIGURAÇÃO
const char* WIFI_SSID     = "NOME_DA_REDE";
const char* WIFI_PASSWORD = "SENHA_DA_REDE";
const char* API_BASE      = "http://IP_DO_COMPUTADOR:8000";   // IP do PC que roda a API

// Sensores ultrassônicos HC-SR04 (presença das ferramentas), um no teto de cada slot.
// Ordem (olhando o armário de FRENTE): S1 cima esq. | S2 cima dir. | S3 baixo esq. | S4 baixo dir.
// VCC no 3V3 -> ECHO direto no pino. (Se algum for para 5 V, o ECHO dele precisa do divisor 1k + 2k.)
const int  US_TRIG_PINS[4] = {33, 32, 25, 26};
const int  US_ECHO_PINS[4] = {34, 35, 36, 39};       // 36 = VP, 39 = VN (pinos só de entrada)
const bool SENSOR_INSTALADO[4] = {true, true, true, true};  // false = posição sem sensor físico
const float BASE_PADRAO_CM      = 17.5;   // distância até o fundo com o slot VAZIO.
                                          // Vale até a 1ª calibração (comando 'c'), que fica salva na NVS.
const float MARGEM_PRESENTE_CM  = 1.5;    // ocupado: leitura mais de 1,5 cm abaixo da base
const float MARGEM_AUSENTE_CM   = 0.8;    // vazio: leitura a menos de 0,8 cm da base
const uint32_t US_TIMEOUT_US    = 6000;   // espera máx. pelo eco (~100 cm)
const float US_DIST_MIN_CM      = 2.0;    // abaixo disso a leitura não é confiável
const unsigned long US_INTERVALO_MS = 40; // um disparo a cada 40 ms, um sensor por vez (sem eco cruzado)
const int US_AMOSTRAS   = 5;              // presença decidida pela MEDIANA das últimas 5 leituras
const int US_FALHAS_MAX = 25;             // leituras sem eco seguidas (~4 s) -> sensor em falha (-1)

// Buzzer ativo: + no GPIO 4, - no GND. Apita no alerta de porta aberta e dá bipes de acesso.
const int  PIN_BUZZER  = 4;
const bool USAR_BUZZER = true;            // false = buzzer desligado no firmware

// LEDs de presença (um por posição). HIGH = aceso. Ligue GPIO -> resistor 220–330 Ω -> LED -> GND
const int LED_PINS[4] = {16, 17, 21, 13};
const int STATUS_LED  = 2;     // LED azul da placa: aceso = Wi-Fi ok, piscando = offline

// Porta (Hall KY-024, saída digital)
const int PIN_HALL = 27;
const int HALL_DOOR_OPEN_LEVEL = LOW;   // este KY-024 dá HIGH com o ímã perto (porta fechada)

// Trava (servo SG90)
const int PIN_SERVO = 14;
const int SERVO_LOCKED_ANGLE   = 30;    // fechado (braço para a direita)
const int SERVO_UNLOCKED_ANGLE = 130;   // aberto (braço para baixo)

// RFID RC522 (SPI: SCK 18, MISO 19, MOSI 23)
const int RFID_SS_PIN  = 5;
const int RFID_RST_PIN = 22;

// Tempos
const unsigned long ACCESS_OPEN_TIMEOUT_MS = 30000;   // liberado e porta não aberta -> retranca
const unsigned long DOOR_TIMEOUT_MS        = 60000;   // porta aberta além disso -> alerta
const unsigned long HALL_DEBOUNCE_MS       = 50;
const unsigned long HEARTBEAT_MS           = 10000;
const unsigned long SYNC_MS                = 15000;   // cartões autorizados e slots desativados
const unsigned long WIFI_RETRY_MS          = 10000;
const unsigned long HTTP_RETRY_MS          = 3000;

// Credencial de reserva (usada só se nunca houve sincronização com a API)
const char* FALLBACK_UID     = "41133416";
const int   FALLBACK_USER_ID = 1;

// ============================================================ TIPOS E ESTADO
enum SystemState { LOCKED, ACCESS_GRANTED, DOOR_OPEN };
const char* STATE_NAMES[] = {"LOCKED", "ACCESS_GRANTED", "DOOR_OPEN"};

struct DeviceEvent {
  uint32_t id;
  char     type[16];
  uint32_t sessionId;     // 0 = sem sessão (ACCESS_DENIED)
  char     uid[21];
  int8_t   position;      // 1..4, ou -1
  uint32_t createdMs;     // millis() na criação -> calcula age_ms no envio
};

struct Credential { char uid[21]; int userId; };
const int MAX_CREDENTIALS = 30;

struct Debounced {
  int pin;
  bool stable;
  bool lastRaw;
  unsigned long changedAt;
  unsigned long delayMs;
};

MFRC522 rfid(RFID_SS_PIN, RFID_RST_PIN);
Servo lockServo;
Preferences prefs;
QueueHandle_t eventQueue;
SemaphoreHandle_t dataMutex;     // protege contadores e credenciais (usados pelos 2 núcleos)

volatile SystemState state = LOCKED;
volatile bool doorOpen = false;
volatile int8_t sensorSnapshot[4] = {-1, -1, -1, -1};   // para o heartbeat
volatile bool doorAlarm = false;
volatile bool slotAtivo[4] = {true, true, true, true};  // false = desativado no dashboard
unsigned long buzzerAte = 0;                             // bipe curto ligado até este millis()

uint32_t eventCounter = 0;
uint32_t sessionCounter = 0;
Credential credentials[MAX_CREDENTIALS];
int credentialCount = 0;

uint32_t currentSessionId = 0;
char currentUid[21] = "";
unsigned long accessGrantedAt = 0;
unsigned long doorOpenedAt = 0;
bool toolInitialState[4] = {false, false, false, false};
bool toolInitialValid[4] = {false, false, false, false};   // slot estava em uso e com leitura válida na abertura

Debounced hallInput;

// ---------- estado dos ultrassônicos
float usBuf[4][US_AMOSTRAS];        // últimas leituras válidas de cada sensor (buffer circular)
int   usN[4]      = {0, 0, 0, 0};   // quantas leituras válidas já há no buffer (máx. US_AMOSTRAS)
int   usPos[4]    = {0, 0, 0, 0};   // onde entra a próxima leitura no buffer
int   usFalhas[4] = {0, 0, 0, 0};   // leituras sem eco seguidas
bool  usValido[4] = {false, false, false, false};  // já tem mediana confiável?
bool  usPresente[4] = {false, false, false, false};
float usDistCm[4] = {-1, -1, -1, -1};  // última mediana (para o comando 'd')
float baseCm[4];                       // distância com o slot vazio (NVS ou BASE_PADRAO_CM)
int   usProximo = 0;                   // próximo sensor a disparar
unsigned long usUltimo = 0;            // millis() do último disparo
bool  usDebug = false;                 // comando 'd': imprime as distâncias

// ============================================================ PERSISTÊNCIA (NVS)
uint32_t nextEventId() {
  xSemaphoreTake(dataMutex, portMAX_DELAY);
  uint32_t id = ++eventCounter;
  prefs.putUInt("evt", eventCounter);
  xSemaphoreGive(dataMutex);
  return id;
}

uint32_t nextSessionId() {
  xSemaphoreTake(dataMutex, portMAX_DELAY);
  uint32_t id = ++sessionCounter;
  prefs.putUInt("ses", sessionCounter);
  xSemaphoreGive(dataMutex);
  return id;
}

void saveCredentials() {   // formato: "UID:id;UID:id"
  String s;
  for (int i = 0; i < credentialCount; i++) {
    s += credentials[i].uid; s += ":"; s += credentials[i].userId; s += ";";
  }
  prefs.putString("creds", s);
}

void loadCredentials() {
  String s = prefs.getString("creds", "");
  credentialCount = 0;
  int start = 0;
  while (start < (int)s.length() && credentialCount < MAX_CREDENTIALS) {
    int sep = s.indexOf(';', start);
    if (sep < 0) break;
    String item = s.substring(start, sep);
    int colon = item.indexOf(':');
    if (colon > 0) {
      strlcpy(credentials[credentialCount].uid, item.substring(0, colon).c_str(), sizeof(credentials[0].uid));
      credentials[credentialCount].userId = item.substring(colon + 1).toInt();
      credentialCount++;
    }
    start = sep + 1;
  }
  if (credentialCount == 0) {
    strlcpy(credentials[0].uid, FALLBACK_UID, sizeof(credentials[0].uid));
    credentials[0].userId = FALLBACK_USER_ID;
    credentialCount = 1;
  }
  Serial.printf("[CRED] %d credencial(is) carregada(s) da flash\n", credentialCount);
}

// ---------- slots desativados. Formato na NVS: "1010" (1 = ativo), posição 1..4
void saveSlots() {
  char s[5];
  for (int i = 0; i < 4; i++) s[i] = slotAtivo[i] ? '1' : '0';
  s[4] = '\0';
  prefs.putString("slots", s);
}

void loadSlots() {
  String s = prefs.getString("slots", "1111");
  for (int i = 0; i < 4; i++) slotAtivo[i] = (i < (int)s.length()) ? s[i] != '0' : true;
  Serial.printf("[SLOTS] ativos: %d %d %d %d\n", slotAtivo[0], slotAtivo[1], slotAtivo[2], slotAtivo[3]);
}

bool slotEmUso(int i) { return SENSOR_INSTALADO[i] && slotAtivo[i]; }

bool isAuthorized(const char* uid) {
  bool ok = false;
  xSemaphoreTake(dataMutex, portMAX_DELAY);
  for (int i = 0; i < credentialCount; i++) {
    if (strcmp(credentials[i].uid, uid) == 0) { ok = true; break; }
  }
  xSemaphoreGive(dataMutex);
  return ok;
}

// ============================================================ ENTRADAS (debounce)
void initDebounced(Debounced& d, int pin, unsigned long delayMs) {
  d.pin = pin;
  d.delayMs = delayMs;
  d.lastRaw = digitalRead(pin);
  d.stable = d.lastRaw;
  d.changedAt = millis();
}

void updateDebounced(Debounced& d) {
  bool raw = digitalRead(d.pin);
  if (raw != d.lastRaw) { d.lastRaw = raw; d.changedAt = millis(); }
  if (millis() - d.changedAt >= d.delayMs) d.stable = d.lastRaw;
}

// ---------- ultrassônicos
// Uma medição no sensor i. Retorna cm, ou -1 se não houve eco / perto demais.
float usMedirUmaVez(int i) {
  digitalWrite(US_TRIG_PINS[i], LOW);
  delayMicroseconds(2);
  digitalWrite(US_TRIG_PINS[i], HIGH);        // pulso de 10 us dispara os 8 pulsos de 40 kHz
  delayMicroseconds(10);
  digitalWrite(US_TRIG_PINS[i], LOW);
  unsigned long us = pulseIn(US_ECHO_PINS[i], HIGH, US_TIMEOUT_US);   // duração do eco (ida e volta)
  if (us == 0) return -1.0;
  float cm = us * 0.0343f / 2.0f;              // som a 343 m/s; /2 porque é ida e volta
  return (cm < US_DIST_MIN_CM) ? -1.0 : cm;
}

float mediana(float* v, int n) {               // ordena uma cópia (n <= 7) e pega o meio
  float a[7];
  for (int k = 0; k < n; k++) a[k] = v[k];
  for (int x = 1; x < n; x++) {
    float t = a[x]; int y = x - 1;
    while (y >= 0 && a[y] > t) { a[y + 1] = a[y]; y--; }
    a[y + 1] = t;
  }
  return a[n / 2];
}

void usZerar(int i) {                          // slot fora de uso: apaga o histórico de leituras
  usN[i] = 0; usPos[i] = 0; usFalhas[i] = 0; usValido[i] = false; usDistCm[i] = -1;
}

// Chamada a cada volta do loop: dispara UM sensor a cada US_INTERVALO_MS (não trava o RFID/Hall).
void usTick() {
  for (int i = 0; i < 4; i++) if (!slotEmUso(i)) { usZerar(i); sensorSnapshot[i] = -1; }
  if (millis() - usUltimo < US_INTERVALO_MS) return;

  int i = -1;                                  // próximo sensor em uso, em rodízio
  for (int k = 0; k < 4; k++) {
    int c = (usProximo + k) % 4;
    if (slotEmUso(c)) { i = c; break; }
  }
  if (i < 0) return;                           // nenhum slot em uso
  usProximo = (i + 1) % 4;
  usUltimo = millis();

  float d = usMedirUmaVez(i);
  if (d < 0) {
    if (++usFalhas[i] >= US_FALHAS_MAX) usValido[i] = false;   // muito tempo sem eco: falha
  } else {
    usFalhas[i] = 0;
    usBuf[i][usPos[i]] = d;
    usPos[i] = (usPos[i] + 1) % US_AMOSTRAS;
    if (usN[i] < US_AMOSTRAS) usN[i]++;
    if (usN[i] >= 3) {
      float m = mediana(usBuf[i], usN[i]);
      usDistCm[i] = m;
      if (!usValido[i]) {                      // 1ª decisão: limiar no meio das duas margens
        usPresente[i] = m < baseCm[i] - (MARGEM_PRESENTE_CM + MARGEM_AUSENTE_CM) / 2;
        usValido[i] = true;
      } else if (m < baseCm[i] - MARGEM_PRESENTE_CM) usPresente[i] = true;    // histerese
      else if (m > baseCm[i] - MARGEM_AUSENTE_CM)  usPresente[i] = false;
    }
  }
  sensorSnapshot[i] = usValido[i] ? (usPresente[i] ? 1 : 0) : -1;   // 1 presente, 0 ausente, -1 falha/fora de uso
}

// Comando 'c': mede o fundo de cada slot VAZIO e salva como base na NVS.
void calibrarUltrassonicos() {
  Serial.println("[CALIB] Slots devem estar VAZIOS...");
  for (int i = 0; i < 4; i++) {
    if (!SENSOR_INSTALADO[i]) continue;
    float v[7]; int n = 0;
    for (int k = 0; k < 7; k++) { float d = usMedirUmaVez(i); if (d > 0) v[n++] = d; delay(30); }
    if (n >= 4) {
      baseCm[i] = mediana(v, n);
      char key[4]; snprintf(key, sizeof(key), "b%d", i);
      xSemaphoreTake(dataMutex, portMAX_DELAY);
      prefs.putFloat(key, baseCm[i]);
      xSemaphoreGive(dataMutex);
      usZerar(i);
      Serial.printf("[CALIB] S%d base = %.1f cm (salvo)\n", i + 1, baseCm[i]);
    } else {
      Serial.printf("[CALIB] S%d sem leitura -> mantida base %.1f cm\n", i + 1, baseCm[i]);
    }
  }
}

void checkSerial() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == 'c' || c == 'C') {
      if (state == LOCKED) calibrarUltrassonicos();
      else Serial.println("[CALIB] So com o armario trancado.");
    } else if (c == 'd' || c == 'D') {
      usDebug = !usDebug;
    } else if (c == 's' || c == 'S') {
      Serial.printf("[STATUS] estado=%s porta=%s\n", STATE_NAMES[state], doorOpen ? "aberta" : "fechada");
      for (int i = 0; i < 4; i++)
        Serial.printf("  S%d: %s base=%.1f dist=%.1f -> %d\n", i + 1,
                      !SENSOR_INSTALADO[i] ? "sem sensor" : slotAtivo[i] ? "ativo" : "DESATIVADO",
                      baseCm[i], usDistCm[i], (int)sensorSnapshot[i]);
    }
  }
  static unsigned long last = 0;
  if (usDebug && millis() - last >= 500) {
    last = millis();
    Serial.printf("[US] S1=%.1f(%d) S2=%.1f(%d) S3=%.1f(%d) S4=%.1f(%d)\n",
                  usDistCm[0], (int)sensorSnapshot[0], usDistCm[1], (int)sensorSnapshot[1],
                  usDistCm[2], (int)sensorSnapshot[2], usDistCm[3], (int)sensorSnapshot[3]);
  }
}

void updateInputs() {
  updateDebounced(hallInput);
  doorOpen = (hallInput.stable == HALL_DOOR_OPEN_LEVEL);
  usTick();
}

bool isToolPresent(int i) { return sensorSnapshot[i] == 1; }

// ============================================================ SAÍDAS
void lockDoor()   { lockServo.write(SERVO_LOCKED_ANGLE);   Serial.println("[TRAVA] TRANCADA"); }
void unlockDoor() { lockServo.write(SERVO_UNLOCKED_ANGLE); Serial.println("[TRAVA] DESTRANCADA"); }

void beep(unsigned long ms) { buzzerAte = millis() + ms; }

void updateLeds() {
  bool blinkOn = (millis() / 250) % 2;
  for (int i = 0; i < 4; i++) {
    bool on;
    if (doorAlarm) on = blinkOn;                       // alerta de porta aberta: todos piscam
    else on = slotEmUso(i) && isToolPresent(i);        // normal: aceso = ferramenta presente
    digitalWrite(LED_PINS[i], on ? HIGH : LOW);
  }
  if (USAR_BUZZER) {                                     // alerta: apita junto com o pisca; ou bipe curto
    bool buzz = (doorAlarm && blinkOn) || millis() < buzzerAte;
    digitalWrite(PIN_BUZZER, buzz ? HIGH : LOW);
  }
  bool wifiOk = WiFi.status() == WL_CONNECTED;
  digitalWrite(STATUS_LED, wifiOk ? HIGH : ((millis() / 500) % 2));
}

// ============================================================ EVENTOS
void generateEvent(const char* type, int position) {
  DeviceEvent ev;
  ev.id = nextEventId();
  strlcpy(ev.type, type, sizeof(ev.type));
  ev.sessionId = currentSessionId;
  strlcpy(ev.uid, currentUid, sizeof(ev.uid));
  ev.position = position;
  ev.createdMs = millis();

  Serial.printf("[EVENTO] #%lu %s sessao=%lu uid=%s pos=%d\n",
                (unsigned long)ev.id, ev.type, (unsigned long)ev.sessionId, ev.uid, ev.position);

  if (xQueueSend(eventQueue, &ev, 0) != pdTRUE) {
    Serial.println("[EVENTO] Fila cheia! Evento descartado.");
  }
}

// ============================================================ MÁQUINA DE ESTADOS
void startSession(const char* uid) {
  currentSessionId = nextSessionId();
  strlcpy(currentUid, uid, sizeof(currentUid));
  accessGrantedAt = millis();
  unlockDoor();
  generateEvent("ACCESS_GRANTED", -1);
  state = ACCESS_GRANTED;
  Serial.printf("[SESSAO] %lu iniciada\n", (unsigned long)currentSessionId);
}

void finishSession() {
  lockDoor();
  doorAlarm = false;
  Serial.printf("[SESSAO] %lu encerrada\n", (unsigned long)currentSessionId);
  currentSessionId = 0;
  currentUid[0] = '\0';
  state = LOCKED;
}

void saveInitialToolStates() {
  for (int i = 0; i < 4; i++) {
    // só compara no fechamento os slots em uso e com leitura válida AGORA
    toolInitialValid[i] = slotEmUso(i) && sensorSnapshot[i] != -1;
    if (!toolInitialValid[i]) { Serial.printf("  Ferramenta %d: fora de uso/sem leitura\n", i + 1); continue; }
    toolInitialState[i] = isToolPresent(i);
    Serial.printf("  Ferramenta %d: %s\n", i + 1, toolInitialState[i] ? "PRESENTE" : "AUSENTE");
  }
}

void compareToolStates() {
  for (int i = 0; i < 4; i++) {
    // slot desativado no meio da sessão, ou sensor em falha no início/fim -> não gera evento
    if (!toolInitialValid[i] || !slotEmUso(i) || sensorSnapshot[i] == -1) continue;
    bool finalState = isToolPresent(i);
    if (toolInitialState[i] && !finalState) generateEvent("TOOL_REMOVED", i + 1);
    else if (!toolInitialState[i] && finalState) generateEvent("TOOL_RETURNED", i + 1);
    // sem mudança líquida (inclusive retirar e recolocar) -> nenhum evento
  }
}

// ---------- saúde do leitor RFID
bool rfidOk() {
  byte v = rfid.PCD_ReadRegister(rfid.VersionReg);
  return v != 0x00 && v != 0xFF;
}

void initRFIDQuiet() {
  rfid.PCD_Init();
  rfid.PCD_SetAntennaGain(rfid.RxGain_max);
}

void initRFID() {
  initRFIDQuiet();
  byte v = rfid.PCD_ReadRegister(rfid.VersionReg);
  Serial.printf("[RFID] RC522 versao 0x%02X %s\n", v, (v == 0x00 || v == 0xFF) ? "-> SEM COMUNICACAO" : "OK");
}

// O RC522 pode parar de detectar cartões mesmo respondendo o VersionReg.
// Com o armário trancado, o leitor é reiniciado a cada 5 s de qualquer jeito (~50 ms).
void checkRFIDHealth() {
  static unsigned long last = 0;
  if (millis() - last < 5000) return;
  last = millis();
  if (!rfidOk()) {
    Serial.println("[RFID] Leitor sem resposta. Reiniciando...");
    initRFID();
  } else if (state == LOCKED) {
    initRFIDQuiet();              // reinício preventivo silencioso
  }
}

void checkRFID() {
  if (!rfid.PICC_IsNewCardPresent() || !rfid.PICC_ReadCardSerial()) return;

  char uid[21] = "";
  for (byte i = 0; i < rfid.uid.size && i < 10; i++) {
    char hex[3];
    snprintf(hex, sizeof(hex), "%02X", rfid.uid.uidByte[i]);
    strlcat(uid, hex, sizeof(uid));
  }
  Serial.printf("[RFID] UID: %s\n", uid);

  if (state != LOCKED) {
    Serial.println("[RFID] Sessao ativa. Leitura ignorada.");
  } else if (isAuthorized(uid)) {
    Serial.println("[RFID] Acesso autorizado.");
    beep(120);
    startSession(uid);
  } else {
    Serial.println("[RFID] Acesso negado.");
    beep(600);
    currentSessionId = 0;
    strlcpy(currentUid, uid, sizeof(currentUid));
    generateEvent("ACCESS_DENIED", -1);
    currentUid[0] = '\0';
  }

  rfid.PICC_HaltA();
  rfid.PCD_StopCrypto1();
}

void runStateMachine() {
  switch (state) {
    case LOCKED:
      break;

    case ACCESS_GRANTED:
      if (doorOpen) {
        Serial.println("[PORTA] Aberta.");
        saveInitialToolStates();
        doorOpenedAt = millis();
        generateEvent("DOOR_OPENED", -1);
        state = DOOR_OPEN;
      } else if (millis() - accessGrantedAt >= ACCESS_OPEN_TIMEOUT_MS) {
        Serial.println("[ACESSO] Tempo para abrir a porta expirou.");
        generateEvent("ACCESS_EXPIRED", -1);
        finishSession();
      }
      break;

    case DOOR_OPEN:
      if (!doorOpen) {
        Serial.println("[PORTA] Fechada.");
        compareToolStates();
        generateEvent("DOOR_CLOSED", -1);
        finishSession();
      } else if (!doorAlarm && millis() - doorOpenedAt >= DOOR_TIMEOUT_MS) {
        Serial.println("[ALERTA] Porta aberta alem do limite.");
        doorAlarm = true;
        generateEvent("DOOR_TIMEOUT", -1);
      }
      break;
  }
}

// ============================================================ REDE (núcleo 0)
bool postJson(const String& path, const String& body) {
  HTTPClient http;
  http.setConnectTimeout(2000);
  http.setTimeout(3000);
  http.begin(String(API_BASE) + path);
  http.addHeader("Content-Type", "application/json");
  int code = http.POST(body);
  http.end();
  if (code < 200 || code >= 300) {
    Serial.printf("[API] POST %s falhou: %d %s\n", path.c_str(), code,
                  code < 0 ? HTTPClient::errorToString(code).c_str() : "");
    return false;
  }
  return true;
}

bool sendEvent(const DeviceEvent& ev) {
  JsonDocument doc;
  doc["event_id"] = ev.id;
  doc["type"] = ev.type;
  if (ev.sessionId > 0) doc["session_id"] = ev.sessionId; else doc["session_id"] = nullptr;
  if (ev.uid[0]) doc["uid"] = ev.uid; else doc["uid"] = nullptr;
  if (ev.position > 0) doc["position"] = ev.position; else doc["position"] = nullptr;
  doc["age_ms"] = (uint32_t)(millis() - ev.createdMs);
  String body;
  serializeJson(doc, body);
  bool ok = postJson("/api/events", body);
  if (ok) Serial.printf("[API] Evento #%lu confirmado\n", (unsigned long)ev.id);
  return ok;
}

void sendHeartbeat() {
  JsonDocument doc;
  doc["state"] = STATE_NAMES[state];
  doc["door_open"] = (bool)doorOpen;
  JsonArray s = doc["sensors"].to<JsonArray>();
  for (int i = 0; i < 4; i++) s.add((int)sensorSnapshot[i]);
  doc["pending_events"] = (int)uxQueueMessagesWaiting(eventQueue);
  doc["rssi"] = WiFi.RSSI();
  String body;
  serializeJson(doc, body);
  postJson("/api/device/heartbeat", body);
}

bool syncWithApi() {
  HTTPClient http;
  http.setConnectTimeout(2000);
  http.setTimeout(3000);
  http.begin(String(API_BASE) + "/api/device/sync");
  int code = http.GET();
  if (code != 200) { http.end(); Serial.printf("[SYNC] Falhou: %d\n", code); return false; }
  String payload = http.getString();
  http.end();

  JsonDocument doc;
  if (deserializeJson(doc, payload)) { Serial.println("[SYNC] JSON invalido"); return false; }

  xSemaphoreTake(dataMutex, portMAX_DELAY);
  credentialCount = 0;
  for (JsonObject c : doc["credentials"].as<JsonArray>()) {
    if (credentialCount >= MAX_CREDENTIALS) break;
    strlcpy(credentials[credentialCount].uid, c["uid"] | "", sizeof(credentials[0].uid));
    credentials[credentialCount].userId = c["user_id"] | 0;
    credentialCount++;
  }
  saveCredentials();
  // Se a flash foi apagada, evita reutilizar ids que a API já conhece
  uint32_t lastEvt = doc["last_event_id"] | 0;
  uint32_t lastSes = doc["last_session_id"] | 0;
  if (lastEvt > eventCounter)   { eventCounter = lastEvt;   prefs.putUInt("evt", eventCounter); }
  if (lastSes > sessionCounter) { sessionCounter = lastSes; prefs.putUInt("ses", sessionCounter); }
  int count = credentialCount;
  xSemaphoreGive(dataMutex);

  // slots desativados no dashboard
  bool novo[4] = {true, true, true, true};
  for (JsonVariant v : doc["disabled_positions"].as<JsonArray>()) {
    int pos = v.as<int>();
    if (pos >= 1 && pos <= 4) novo[pos - 1] = false;
  }
  bool mudou = false;
  for (int i = 0; i < 4; i++) if (novo[i] != slotAtivo[i]) { slotAtivo[i] = novo[i]; mudou = true; }
  if (mudou) {
    xSemaphoreTake(dataMutex, portMAX_DELAY);   // a NVS também é usada pelo núcleo 1 (ids de evento)
    saveSlots();
    xSemaphoreGive(dataMutex);
    Serial.printf("[SLOTS] atualizado: %d %d %d %d\n", slotAtivo[0], slotAtivo[1], slotAtivo[2], slotAtivo[3]);
  }

  Serial.printf("[SYNC] %d credencial(is) autorizada(s)\n", count);
  return true;
}

void networkTask(void*) {
  unsigned long lastWifiTry = 0, lastHeartbeat = 0, lastSync = 0, lastFail = 0;
  bool synced = false;
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  lastWifiTry = millis();

  for (;;) {
    if (WiFi.status() != WL_CONNECTED) {
      if (millis() - lastWifiTry >= WIFI_RETRY_MS) {
        Serial.println("[WI-FI] Reconectando...");
        WiFi.disconnect();
        WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
        lastWifiTry = millis();
      }
      synced = false;
      vTaskDelay(pdMS_TO_TICKS(200));
      continue;
    }

    if (!synced || millis() - lastSync >= SYNC_MS) {
      if (!synced) Serial.printf("[WI-FI] Conectado. IP: %s\n", WiFi.localIP().toString().c_str());
      synced = syncWithApi();
      lastSync = millis();
    }

    DeviceEvent ev;
    if (millis() - lastFail >= HTTP_RETRY_MS && xQueuePeek(eventQueue, &ev, 0) == pdTRUE) {
      if (sendEvent(ev)) xQueueReceive(eventQueue, &ev, 0);   // só remove da fila após confirmação
      else lastFail = millis();
    }

    if (millis() - lastHeartbeat >= HEARTBEAT_MS) {
      sendHeartbeat();
      lastHeartbeat = millis();
    }

    vTaskDelay(pdMS_TO_TICKS(50));
  }
}

// ============================================================ SETUP / LOOP
void setup() {
  Serial.begin(115200);
  delay(500);

  dataMutex = xSemaphoreCreateMutex();
  eventQueue = xQueueCreate(32, sizeof(DeviceEvent));

  prefs.begin("armario", false);
  eventCounter = prefs.getUInt("evt", 0);
  sessionCounter = prefs.getUInt("ses", 0);
  loadCredentials();
  loadSlots();
  for (int i = 0; i < 4; i++) {
    char key[4]; snprintf(key, sizeof(key), "b%d", i);
    baseCm[i] = prefs.getFloat(key, BASE_PADRAO_CM);
  }
  Serial.printf("[US] bases: %.1f %.1f %.1f %.1f cm\n", baseCm[0], baseCm[1], baseCm[2], baseCm[3]);
  Serial.printf("[NVS] ultimo evento=%lu ultima sessao=%lu\n",
                (unsigned long)eventCounter, (unsigned long)sessionCounter);

  for (int i = 0; i < 4; i++) {
    pinMode(US_TRIG_PINS[i], OUTPUT);
    digitalWrite(US_TRIG_PINS[i], LOW);
    pinMode(US_ECHO_PINS[i], INPUT);          // 34-39 não têm pull-up interno
    pinMode(LED_PINS[i], OUTPUT);
  }
  if (USAR_BUZZER) { pinMode(PIN_BUZZER, OUTPUT); digitalWrite(PIN_BUZZER, LOW); }
  pinMode(STATUS_LED, OUTPUT);
  pinMode(PIN_HALL, INPUT_PULLUP);
  initDebounced(hallInput, PIN_HALL, HALL_DEBOUNCE_MS);

  SPI.begin(18, 19, 23, RFID_SS_PIN);
  initRFID();                       // RFID antes do servo: o pico de corrente do servo pode derrubar o RC522

  lockServo.setPeriodHertz(50);
  lockServo.attach(PIN_SERVO, 500, 2400);
  lockDoor();
  delay(300);
  if (!rfidOk()) initRFID();        // servo derrubou a tensão? reinicia o leitor

  xTaskCreatePinnedToCore(networkTask, "network", 8192, nullptr, 1, nullptr, 0);
  Serial.println("[SISTEMA] Pronto.");
}

void loop() {
  checkSerial();
  updateInputs();
  checkRFIDHealth();
  checkRFID();
  runStateMachine();
  updateLeds();
  delay(10);
}