#include "esp_timer.h"

// ---------- settings (from the Part 1 task table) ----------
const bool  STRESS = false;                      // false = normal, true = stress
const int   RUN_MS = 3000;
const int   TRAIN_GAP_MS = 1000;
const int   STATUS_T = 100;    const float STATUS_C = STRESS ? 80 : 5;
const int   DIAG_T   = 200;    const float DIAG_C   = 40;
const int   TRAIN_AT_MS = 12;  const float TRAIN_C  = 1;
const float LINK_C = 0.5;      const float GATE_C   = 2;
const int   TX_US = 10000;                       // 10 ms transmission
const int   GATE_PIN = 4;      const int LIGHT_PIN = 5;

struct Rec { int32_t t; const char *ev; const char *task; uint16_t job; };
struct Msg { uint16_t id; char cls; int32_t eventUs; };   // cls: 'U' or 'R'

// ---------- busy loop ----------
volatile uint32_t sink = 0;
uint32_t loopsPerMs = 0;

void __attribute__((noinline)) spin(uint32_t n) {
  for (uint32_t i = 0; i < n; i++) sink = sink + i;
}
void calibrate() {
  const uint32_t N = 200000;
  int64_t t0 = esp_timer_get_time();
  spin(N);
  loopsPerMs = (uint64_t)N * 1000 / (esp_timer_get_time() - t0);
}
void burnMs(float ms) { spin((uint32_t)(ms * loopsPerMs)); }

// ---------- log ----------
Rec recs[500];
volatile int recCount = 0;
portMUX_TYPE mux = portMUX_INITIALIZER_UNLOCKED;
int64_t t0us;
TickType_t startTick;

int32_t nowUs() { return (int32_t)(esp_timer_get_time() - t0us); }

void logAt(int32_t t, const char *ev, const char *task, uint16_t job) {
  portENTER_CRITICAL(&mux);
  if (recCount < 500) { recs[recCount] = {t, ev, task, job}; recCount = recCount + 1; }
  portEXIT_CRITICAL(&mux);
}

// ---------- messages ----------
QueueHandle_t urgentQ, routineQ, rxQ;
SemaphoreHandle_t msgSem;      // counts waiting messages
SemaphoreHandle_t sendLock;    // makes "take an ID + join the queue" one step
uint16_t nextId = 0;

const char *msgName(char cls) { return cls == 'U' ? "URGENT" : "ROUTINE"; }

void sendMsg(char cls, int32_t eventUs, const char *task, uint16_t job) {
  xSemaphoreTake(sendLock, portMAX_DELAY);
  Msg m = {++nextId, cls, eventUs};
  bool ok = xQueueSend(cls == 'U' ? urgentQ : routineQ, &m, 0) == pdTRUE;
  xSemaphoreGive(sendLock);

  logAt(eventUs, "REL", msgName(cls), m.id);
  logAt(nowUs(), "FIN", task, job);              // sender's job is done here
  if (ok) xSemaphoreGive(msgSem);                // wakes the Link
  else    logAt(nowUs(), "DROP", msgName(cls), m.id);
}

// ---------- Link (P3) ----------
TaskHandle_t linkHandle;
esp_timer_handle_t txTimer;
void onTxDone(void *) { xTaskNotifyGive(linkHandle); }

// FIFO: send whichever waiting message has the lower ID
void pickNext(Msg *m) {
  Msg u, r;
  bool hasU = xQueuePeek(urgentQ, &u, 0) == pdTRUE;
  bool hasR = xQueuePeek(routineQ, &r, 0) == pdTRUE;
  if (hasU && (!hasR || u.id < r.id)) xQueueReceive(urgentQ, m, 0);
  else                                xQueueReceive(routineQ, m, 0);
}

void linkTask(void *) {
  Msg m;
  for (;;) {
    xSemaphoreTake(msgSem, portMAX_DELAY);       // Blocked until a message waits
    burnMs(LINK_C);
    pickNext(&m);
    logAt(nowUs(), "START", "LINK", m.id);
    esp_timer_start_once(txTimer, TX_US);
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);     // Blocked while transmitting
    logAt(nowUs(), "FIN", "LINK", m.id);
    xQueueSend(rxQ, &m, portMAX_DELAY);
  }
}

// ---------- GateCtrl (P5) ----------
void gateTask(void *) {
  Msg m;
  for (;;) {
    xQueueReceive(rxQ, &m, portMAX_DELAY);
    logAt(nowUs(), "START", "GATE", m.id);
    burnMs(GATE_C);
    if (m.cls == 'U') { digitalWrite(GATE_PIN, HIGH); digitalWrite(LIGHT_PIN, HIGH); }
    int32_t t = nowUs();
    logAt(t, "FIN", "GATE", m.id);
    logAt(t, "FIN", msgName(m.cls), m.id);       // end-to-end completion
  }
}

// ---------- TrainSensor (P4) ----------
TaskHandle_t trainHandle;
volatile int32_t trainEventUs;
esp_timer_handle_t trainTimer;
int trainCount = 0;

void startTrainTimer() {                         // aims for 12, 1012, 2012 ms
  int64_t at = t0us + (int64_t)(TRAIN_AT_MS + trainCount * TRAIN_GAP_MS) * 1000;
  esp_timer_start_once(trainTimer, at - esp_timer_get_time());
}
void onTrain(void *) {
  trainEventUs = nowUs();
  xTaskNotifyGive(trainHandle);
  if (++trainCount < RUN_MS / TRAIN_GAP_MS) startTrainTimer();
}

void trainTask(void *) {
  for (uint16_t job = 1; ; job++) {
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    logAt(trainEventUs, "REL", "TRAIN", job);
    logAt(nowUs(), "START", "TRAIN", job);
    burnMs(TRAIN_C);
    sendMsg('U', trainEventUs, "TRAIN", job);
  }
}

// ---------- StatusReporter (P2) and Diagnostics (P1) ----------
void runPeriodic(const char *name, int periodMs, float cMs, bool sends) {
  TickType_t wake = startTick - pdMS_TO_TICKS(periodMs);
  for (int job = 1; job <= RUN_MS / periodMs; job++) {
    vTaskDelayUntil(&wake, pdMS_TO_TICKS(periodMs));
    logAt((job - 1) * periodMs * 1000, "REL", name, job);
    logAt(nowUs(), "START", name, job);
    burnMs(cMs);
    if (sends) sendMsg('R', nowUs(), name, job);
    else       logAt(nowUs(), "FIN", name, job);
  }
  vTaskDelete(NULL);
}
void statusTask(void *) { runPeriodic("STATUS", STATUS_T, STATUS_C, true); }
void diagTask(void *)   { runPeriodic("DIAG", DIAG_T, DIAG_C, false); }

// ---------- setup ----------
void makeTimer(esp_timer_handle_t *h, void (*cb)(void *), const char *name) {
  esp_timer_create_args_t args = {};
  args.callback = cb;
  args.name = name;
  esp_timer_create(&args, h);
}

void setup() {
  Serial.begin(115200);
  delay(1000);
  pinMode(GATE_PIN, OUTPUT);
  pinMode(LIGHT_PIN, OUTPUT);
  calibrate();

  urgentQ  = xQueueCreate(4, sizeof(Msg));
  routineQ = xQueueCreate(8, sizeof(Msg));
  rxQ      = xQueueCreate(1, sizeof(Msg));
  msgSem   = xSemaphoreCreateCounting(12, 0);
  sendLock = xSemaphoreCreateMutex();

  makeTimer(&trainTimer, onTrain, "train");
  makeTimer(&txTimer, onTxDone, "tx");

  vTaskDelay(1);
  startTick = xTaskGetTickCount() + 50;
  t0us = esp_timer_get_time() + 50000;

  xTaskCreate(gateTask,   "GATE",   4096, NULL, 5, NULL);
  xTaskCreate(trainTask,  "TRAIN",  4096, NULL, 4, &trainHandle);
  xTaskCreate(linkTask,   "LINK",   4096, NULL, 3, &linkHandle);
  xTaskCreate(statusTask, "STATUS", 4096, NULL, 2, NULL);
  xTaskCreate(diagTask,   "DIAG",   4096, NULL, 1, NULL);
  startTrainTimer();

  vTaskDelay(pdMS_TO_TICKS(RUN_MS + 500));

  Serial.printf("# %s, STATUS_C=%.0f ms, run=%d ms, FIFO, lost=%d\n",
                STRESS ? "STRESS" : "NORMAL", STATUS_C, RUN_MS, recCount >= 500);
  Serial.println("time_us,event,task,job");
  for (int i = 0; i < recCount; i++)
    Serial.printf("%ld,%s,%s,%u\n", (long)recs[i].t, recs[i].ev, recs[i].task, recs[i].job);
  Serial.println("DONE");
}

void loop() { vTaskDelete(NULL); }