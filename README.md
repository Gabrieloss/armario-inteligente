# Armário Inteligente de Ferramentas

Armário com IoT que controla o acesso por cartão RFID e registra sozinho quem retirou cada ferramenta, quando devolveu e quando ela precisa de manutenção.

Projeto Integrador V, Engenharia de Computação, UNIPAMPA (Campus Bagé), 2026/2.
Autor: João Gabriel Oliveira da Silva.

![Arquitetura do sistema](docs/diagramas/07_componentes.png)

## Como funciona

1. O usuário aproxima o cartão. O ESP32 confere na lista salva nele e destrava a porta, mesmo sem rede.
2. Quando a porta fecha, o ESP32 compara cada posição antes e depois e gera os eventos de retirada ou devolução.
3. Os eventos vão por Wi-Fi para a API, que grava no banco. O dashboard mostra o estado, o histórico, os indicadores e a manutenção.

## Estrutura

| Pasta | Conteúdo |
|---|---|
| `backend/` | API (FastAPI), banco SQLite, dashboard (`static/`) e simulador do ESP32 |
| `firmware/PI5_Armario_Inteligente/` | Firmware do ESP32 (Arduino IDE) |
| `firmware/teste_servo/` | Teste isolado do servo, para achar os ângulos da trava |
| `docs/diagramas/` | Diagramas em PNG; os editáveis ficam em `fontes/` |

## Rodar a API e o dashboard

Precisa do Python 3.10 ou mais novo.

```bash
cd backend
pip install -r requirements.txt
python -m uvicorn main:app --host 0.0.0.0 --port 8000
```

No Windows, depois de instalar as dependências, basta abrir `backend/iniciar_servidor.bat`, que também mostra o IP do computador.

- Dashboard: http://localhost:8000
- Documentação da API: http://localhost:8000/docs
- O banco `armario.db` é criado na primeira execução, com quatro ferramentas e um usuário de teste.
- No firewall do Windows, libere a porta 8000 para redes privadas.

### Testar sem hardware

Com a API rodando, em outro terminal:

```bash
cd backend
python simulador_esp32.py
```

Ele simula acesso negado, retirada, devolução por outro usuário, porta aberta demais, liberação expirada e reenvio de evento repetido.

## Gravar o firmware

1. No Arduino IDE 2, instale o pacote **esp32 by Espressif** e escolha a placa **DOIT ESP32 DEVKIT V1**.
2. Instale as bibliotecas **MFRC522**, **ESP32Servo** e **ArduinoJson 7**.
3. Em `PI5_Armario_Inteligente.ino`, preencha `WIFI_SSID`, `WIFI_PASSWORD` e `API_BASE` (IP do computador que roda a API).
4. Grave, abra o Monitor Serial em 115200 e, com as posições vazias, envie `c` para calibrar os sensores.

Outros comandos no Monitor Serial: `d` mostra as distâncias e `s` mostra o estado.

## Ligações

| Componente | Função | GPIO |
|---|---|---|
| RC522 (3,3 V) | Leitor RFID | SS 5, SCK 18, MISO 19, MOSI 23, RST 22 |
| KY-024 | Porta aberta ou fechada | 27 |
| HC-SR04 1 (cima, esquerda) | Presença | TRIG 33, ECHO 34 |
| HC-SR04 2 (cima, direita) | Presença | TRIG 32, ECHO 35 |
| HC-SR04 3 (baixo, esquerda) | Presença | TRIG 25, ECHO 36 |
| HC-SR04 4 (baixo, direita) | Presença | TRIG 26, ECHO 39 |
| SG90 | Trava | 14 |
| Buzzer ativo | Alerta sonoro | 4 |
| LEDs (opcionais) | Presença | 16, 17, 21, 13 |

Os HC-SR04 são alimentados com 3,3 V, para o ECHO não passar da tensão dos pinos do ESP32. O servo usa uma fonte de 5 V separada, com o GND ligado ao do ESP32.

## Eventos

O ESP32 envia cada evento para `POST /api/events`:

```json
{"event_id": 57, "type": "TOOL_REMOVED", "session_id": 12, "uid": "41133416", "position": 1, "age_ms": 840}
```

| Grupo | Tipos |
|---|---|
| Acesso | `ACCESS_GRANTED`, `ACCESS_DENIED`, `ACCESS_EXPIRED` |
| Porta | `DOOR_OPENED`, `DOOR_CLOSED`, `DOOR_TIMEOUT` |
| Ferramenta | `TOOL_REMOVED`, `TOOL_RETURNED` |

Um `event_id` repetido não é gravado de novo, e `age_ms` permite calcular o horário real de um evento que esperou na fila.

## Limitações

- A fila de eventos fica na RAM: se faltar energia antes do envio, ela se perde.
- O sensor detecta presença, e não qual ferramenta está na posição.
- O dashboard não tem login e foi feito para uso em rede local.
