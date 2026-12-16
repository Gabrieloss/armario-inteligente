// Teste do servo SG90 (PI5). Sinal no GPIO 14, VCC no 5 V, GND comum com o ESP32.
// Serial Monitor 115200: digite um ângulo (0 a 180) e Enter para mover.
// Começa PARADO em 90 graus. Só mexe quando você digita um ângulo.
#include <ESP32Servo.h>

const int PIN_SERVO = 14;
Servo servo;
bool automatico = false;          // true = alterna 0/90 sozinho; false = só move quando você digita
unsigned long ultimo = 0;
int angulo = 0;

void setup() {
  Serial.begin(115200);
  servo.setPeriodHertz(50);       // servo padrão: 50 Hz
  servo.attach(PIN_SERVO, 500, 2400);
  servo.write(90);                // começa em 90 graus e fica parado
  Serial.println("\n[SERVO] Parado em 90. Digite um angulo (0-180) e Enter.");
}

void loop() {
  if (Serial.available()) {
    int a = Serial.parseInt();               // lê o número digitado
    while (Serial.available()) Serial.read(); // descarta o Enter
    a = constrain(a, 0, 180);
    automatico = false;
    servo.write(a);
    Serial.printf("[SERVO] -> %d graus\n", a);
  }
  if (automatico && millis() - ultimo >= 2000) {
    ultimo = millis();
    angulo = (angulo == 0) ? 90 : 0;
    servo.write(angulo);
    Serial.printf("[SERVO] auto -> %d graus\n", angulo);
  }
}
