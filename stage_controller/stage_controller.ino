// Microscope stage controller: 3 stepper motors on Pololu A4988 (MD09B) drivers.
//   X = pan left/right, Y = pan forward/back, Z = focus
//
// Pins (same layout as the common "CNC shield", so one can be swapped in later):
//   X: STEP D2, DIR D5      Y: STEP D3, DIR D6      Z: STEP D4, DIR D7
//   ENABLE of all three drivers -> D8 (LOW = motors powered)
//
// Serial, 115200 baud, one command per line. Replies "ok" or "err ...".
//   X 400        move X by +400 steps (relative; also Y / Z)
//   J X 1        jog X forward (-1 back, 0 stop). Lasts 300 ms; resend to keep going,
//                so motors stop by themselves if the PC app crashes or the cable drops.
//   S            stop all axes (smooth deceleration)
//   E 1 / E 0    enable / disable drivers (disabled = knobs can be turned by hand, motors stay cool)
//   F X 800      max speed of an axis in steps/s
//   A X 3000     acceleration of an axis in steps/s^2
//   H            call the current position 0,0,0
//   ?            status: "POS x y z MOV xyz EN e VREF mv"  (MOV is 1 per axis if it is moving)
//
// VREF: voltage on A0 in millivolts. Touch a wire from A0 to a driver's current-limit
// screw to read its setting (meaningless while nothing is connected to A0).

#include <Arduino.h>

const uint8_t EN_PIN = 8;
const uint8_t VREF_PIN = A0;
const unsigned long JOG_TIMEOUT_MS = 300;
const long JOG_FAR = 100000000L;  // "keep going" target distance while jogging

struct Axis {
  char name;
  uint8_t stepPin, dirPin;
  float vmax, accel;
  long pos, target;
  float v;                 // current speed, steps/s (0 = stopped)
  int8_t dir;              // direction of the current motion
  unsigned long lastStep;  // micros() of the last step
  unsigned long interval;  // micros until the next step
  bool jogging;
  unsigned long jogUntil;  // millis()
};

// Speeds assume 1/16 microstepping (MS1, MS2, MS3 tied to 5V): 3200 steps per turn
// for a normal 200-step motor. Focus moves slower for finer control.
Axis axes[3] = {
  {'X', 2, 5, 1600, 4000},
  {'Y', 3, 6, 1600, 4000},
  {'Z', 4, 7, 800, 2000},
};

bool enabled = true;
int vrefMv = 0;
char line[32];
uint8_t lineLen = 0;

Axis *findAxis(char c) {
  c = toupper(c);
  for (auto &a : axes)
    if (a.name == c) return &a;
  return nullptr;
}

float minSpeed(const Axis &a) { return max(sqrt(2.0 * a.accel), 20.0); }
long stopDistance(const Axis &a) { return (long)ceil(a.v * a.v / (2.0 * a.accel)); }

// Come to a smooth stop in the current direction.
void stopAxis(Axis &a) {
  a.jogging = false;
  if (a.v > 0) a.target = a.pos + a.dir * stopDistance(a);
  else a.target = a.pos;
}

void stepAxis(Axis &a, unsigned long now) {
  if (a.v == 0) {
    if (a.pos == a.target || !enabled) return;
    a.dir = a.target > a.pos ? 1 : -1;
    digitalWrite(a.dirPin, a.dir > 0 ? HIGH : LOW);
    delayMicroseconds(2);  // A4988 wants DIR set a little before STEP
    a.v = minSpeed(a);
    a.interval = 0;
    a.lastStep = now;
  }
  if (now - a.lastStep < a.interval) return;

  digitalWrite(a.stepPin, HIGH);
  delayMicroseconds(2);
  digitalWrite(a.stepPin, LOW);
  a.pos += a.dir;
  a.lastStep = now;

  // Plan the next step: speed up, cruise, or slow down so we stop on the target.
  long ahead = (a.target - a.pos) * a.dir;  // <0 means the target is behind us
  float vmin = minSpeed(a);
  bool slowDown = ahead <= 0 || ahead <= stopDistance(a) || a.v > a.vmax;
  if (slowDown) {
    float v2 = a.v * a.v - 2.0 * a.accel;
    a.v = v2 > vmin * vmin ? sqrt(v2) : vmin;
    if (a.v <= vmin && ahead <= 0) {  // arrived, or slow enough to turn around
      a.v = 0;
      return;
    }
  } else if (a.v < a.vmax) {
    a.v = min((float)sqrt(a.v * a.v + 2.0 * a.accel), a.vmax);
  }
  a.interval = (unsigned long)(1e6 / a.v);
}

void setEnabled(bool on) {
  if (!on)
    for (auto &a : axes) {  // drop power immediately; forget unfinished moves
      a.v = 0;
      a.target = a.pos;
      a.jogging = false;
    }
  enabled = on;
  digitalWrite(EN_PIN, on ? LOW : HIGH);
}

// Read A0, but only while nothing moves: analogRead takes ~0.1 ms and would make steps uneven.
void sampleVref() {
  for (auto &a : axes)
    if (a.v > 0 || a.pos != a.target) return;
  long sum = 0;
  for (uint8_t i = 0; i < 8; i++) sum += analogRead(VREF_PIN);
  vrefMv = (int)(sum * 5000L / (8 * 1023L));  // 5 V reference = the Nano's USB supply
}

void printStatus() {
  sampleVref();
  Serial.print(F("POS"));
  for (auto &a : axes) {
    Serial.print(' ');
    Serial.print(a.pos);
  }
  Serial.print(F(" MOV "));
  for (auto &a : axes) Serial.print((a.v > 0 || a.pos != a.target) ? '1' : '0');
  Serial.print(F(" EN "));
  Serial.print(enabled ? 1 : 0);
  Serial.print(F(" VREF "));
  Serial.println(vrefMv);
}

void handleCommand(char *cmd) {
  while (*cmd == ' ') cmd++;
  if (!*cmd) return;
  char c = toupper(cmd[0]);
  char *arg = cmd + 1;
  while (*arg == ' ') arg++;

  if (c == '?') { printStatus(); return; }
  if (c == 'S') { for (auto &a : axes) stopAxis(a); Serial.println(F("ok")); return; }
  if (c == 'H') {
    for (auto &a : axes) { a.target -= a.pos; a.pos = 0; }
    Serial.println(F("ok"));
    return;
  }
  if (c == 'E') { setEnabled(atoi(arg) != 0); Serial.println(F("ok")); return; }

  Axis *a = findAxis(c);
  if (a) {  // "X 400": relative move
    if (!enabled) { Serial.println(F("err disabled")); return; }
    a->jogging = false;
    a->target += atol(arg);
    Serial.println(F("ok"));
    return;
  }

  if (c == 'J' || c == 'F' || c == 'A') {  // these take "<axis> <number>"
    a = findAxis(*arg);
    if (!a) { Serial.println(F("err axis")); return; }
    long n = atol(arg + 1);
    if (c == 'J') {
      if (!enabled) { Serial.println(F("err disabled")); return; }
      if (n == 0) stopAxis(*a);
      else {
        a->jogging = true;
        a->jogUntil = millis() + JOG_TIMEOUT_MS;
        a->target = a->pos + (n > 0 ? JOG_FAR : -JOG_FAR);
      }
    } else if (n > 0) {
      if (c == 'F') a->vmax = n;
      else a->accel = n;
    } else {
      Serial.println(F("err value"));
      return;
    }
    Serial.println(F("ok"));
    return;
  }
  Serial.println(F("err unknown"));
}

void setup() {
  pinMode(EN_PIN, OUTPUT);
  for (auto &a : axes) {
    pinMode(a.stepPin, OUTPUT);
    pinMode(a.dirPin, OUTPUT);
  }
  setEnabled(true);
  Serial.begin(115200);
  Serial.println(F("READY stage_controller 2"));
}

void loop() {
  while (Serial.available()) {
    char ch = Serial.read();
    if (ch == '\n' || ch == '\r') {
      line[lineLen] = 0;
      handleCommand(line);
      lineLen = 0;
    } else if (lineLen < sizeof(line) - 1) {
      line[lineLen++] = ch;
    }
  }

  unsigned long nowMs = millis();
  for (auto &a : axes)
    if (a.jogging && (long)(nowMs - a.jogUntil) > 0) stopAxis(a);

  unsigned long now = micros();
  for (auto &a : axes) stepAxis(a, now);
}
