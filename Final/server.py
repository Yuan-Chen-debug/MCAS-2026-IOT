"""期末專題：動物打卡機（樹莓派端）

流程：
  待機 → 超音波偵測到物體靠近（小於 NEAR_CM）→ LED 恆亮
  → 持續靠近 HOLD_SEC 秒 → 收集 VOTE_FRAMES 幀做 YOLO 辨識並投票
  → 成功：閃燈一次 + 嗶一聲，寫入 CSV
  → 失敗：LED 熄滅 + 嗶兩聲，寫入 CSV
  → 冷卻：等物體離開後回到待機

執行（在樹莓派的 Final 資料夾）：
  source venv/bin/activate
  python server.py
"""

import csv
import os
import statistics
import threading
import time
from datetime import datetime

import cv2
import numpy as np
from flask import Flask, jsonify, request
from ultralytics import YOLO

# ============================================================
# 設定
# ============================================================
LED_PIN = 11        # BOARD 編號（同 Lab10）
BUZZER_PIN = 12     # BOARD 編號（同 Lab10）
TRIG_PIN = 16       # BOARD 編號，超音波 Trig（請對照 Lab4 確認）
ECHO_PIN = 18       # BOARD 編號，超音波 Echo（請對照 Lab4 確認）

MODEL_PATH = "../Lab9/yolo26n.pt"   # 預訓練模型（COCO 80 類）
IMGSZ = 320
CONF = 0.25          # YOLO 單幀的最低信心（低一點，交給投票判斷）

NEAR_CM = 40         # 小於這個距離算「靠近」
LEAVE_CM = 60        # 打卡後要離開到這個距離以外才能再次打卡
HOLD_SEC = 3         # LED 恆亮幾秒後開始辨識
VOTE_FRAMES = 10     # 收集幾幀來投票
MIN_RATIO = 0.5      # 最高分動物至少要出現在一半的幀裡
MIN_AVG_CONF = 0.5   # 最高分動物的平均信心門檻
RECOG_TIMEOUT = 10   # 辨識狀態等不到畫面的上限（秒）

# 員工對照表：COCO 類別名稱 → 員工名稱
EMPLOYEES = {
    "dog": "Employee_A",
    "cat": "Employee_B",
    "horse": "Employee_C",
}

CSV_PATH = "attendance.csv"

# ============================================================
# GPIO 初始化（沒有 RPi.GPIO 時進入模擬模式）
# ============================================================
try:
    import RPi.GPIO as GPIO
    SIMULATE = False
except ImportError:
    GPIO = None
    SIMULATE = True

if not SIMULATE:
    GPIO.setwarnings(False)
    GPIO.setmode(GPIO.BOARD)
    GPIO.setup(LED_PIN, GPIO.OUT, initial=GPIO.LOW)
    GPIO.setup(BUZZER_PIN, GPIO.OUT, initial=GPIO.LOW)
    GPIO.setup(TRIG_PIN, GPIO.OUT, initial=GPIO.LOW)
    GPIO.setup(ECHO_PIN, GPIO.IN)
    buzzer_pwm = GPIO.PWM(BUZZER_PIN, 1000)


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def led(on):
    if not SIMULATE:
        GPIO.output(LED_PIN, GPIO.HIGH if on else GPIO.LOW)


def beep(times):
    for _ in range(times):
        if not SIMULATE:
            buzzer_pwm.start(50)
        time.sleep(0.2)
        if not SIMULATE:
            buzzer_pwm.stop()
        time.sleep(0.15)


def read_distance_once():
    """量一次距離（公分），量不到回傳 None。"""
    if SIMULATE:
        return None
    GPIO.output(TRIG_PIN, GPIO.HIGH)
    time.sleep(0.00001)
    GPIO.output(TRIG_PIN, GPIO.LOW)

    t0 = time.time()
    while GPIO.input(ECHO_PIN) == 0:
        if time.time() - t0 > 0.03:
            return None
    start = time.time()
    while GPIO.input(ECHO_PIN) == 1:
        if time.time() - start > 0.03:
            return None
    end = time.time()
    return (end - start) * 34300 / 2


def read_distance():
    """量 5 次取中位數，避免數值亂跳。"""
    values = []
    for _ in range(5):
        d = read_distance_once()
        if d is not None and 2 < d < 400:
            values.append(d)
        time.sleep(0.01)
    return round(statistics.median(values), 1) if values else None


# ============================================================
# 狀態機
# ============================================================
IDLE, APPROACH, RECOGNIZE, COOLDOWN = "IDLE", "APPROACH", "RECOGNIZE", "COOLDOWN"

state = {
    "state": IDLE,
    "distance": None,
    "approach_start": None,
    "recog_start": None,
    "votes": [],            # 每幀的 (類別名稱, 信心)，沒偵測到記 (None, 0)
    "last_result": None,
}
lock = threading.Lock()


def write_csv(row):
    new_file = not os.path.exists(CSV_PATH)
    with open(CSV_PATH, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["time", "result", "employee", "animal",
                        "avg_conf", "vote_ratio"])
        w.writerow(row)


def decide(votes):
    """多幀投票：信心加總最高的類別當結果。"""
    total = len(votes)
    score, count = {}, {}
    for name, conf in votes:
        if name is None:
            continue
        score[name] = score.get(name, 0) + conf
        count[name] = count.get(name, 0) + 1

    if not score:
        return {"success": False, "animal": None, "employee": None,
                "avg_conf": 0, "ratio": 0, "reason": "no object"}

    best = max(score, key=score.get)
    avg_conf = round(score[best] / count[best], 2)
    ratio = round(count[best] / total, 2)

    if best not in EMPLOYEES:
        reason = "not an employee"
    elif ratio < MIN_RATIO:
        reason = "unstable"
    elif avg_conf < MIN_AVG_CONF:
        reason = "low confidence"
    else:
        reason = "ok"

    return {"success": reason == "ok", "animal": best,
            "employee": EMPLOYEES.get(best), "avg_conf": avg_conf,
            "ratio": ratio, "reason": reason}


def finish(result):
    """打卡結果：寫 CSV、控制 LED 與蜂鳴器，進入冷卻。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    write_csv([now, "success" if result["success"] else "fail",
               result["employee"] or "", result["animal"] or "",
               result["avg_conf"], result["ratio"]])
    log(f"打卡結果：{result}")

    state["last_result"] = result
    state["state"] = COOLDOWN

    def action():
        if result["success"]:
            led(False); time.sleep(0.3)
            led(True); time.sleep(0.3)      # 閃燈一次
            led(False)
            beep(1)
        else:
            led(False)
            beep(2)
    threading.Thread(target=action, daemon=True).start()


def sensor_loop():
    """背景執行：讀距離並更新狀態（辨識結果由 /detect 決定）。"""
    while True:
        d = read_distance()
        with lock:
            state["distance"] = d
            s = state["state"]
            near = d is not None and d < NEAR_CM

            if s == IDLE and near:
                state["state"] = APPROACH
                state["approach_start"] = time.time()
                led(True)
                log(f"偵測到靠近：{d} cm，LED 恆亮")

            elif s == APPROACH:
                if not near:
                    state["state"] = IDLE
                    led(False)
                    log("物體離開，重新計時")
                elif time.time() - state["approach_start"] >= HOLD_SEC:
                    state["state"] = RECOGNIZE
                    state["recog_start"] = time.time()
                    state["votes"] = []
                    log("開始辨識")

            elif s == RECOGNIZE:
                if time.time() - state["recog_start"] > RECOG_TIMEOUT:
                    log("辨識逾時（沒有收到畫面）")
                    finish(decide(state["votes"]) if state["votes"] else
                           {"success": False, "animal": None,
                            "employee": None, "avg_conf": 0, "ratio": 0,
                            "reason": "timeout"})

            elif s == COOLDOWN:
                if d is None or d > LEAVE_CM:
                    state["state"] = IDLE
                    log("回到待機")
        time.sleep(0.1)


# ============================================================
# Flask
# ============================================================
if not os.path.exists(MODEL_PATH):
    MODEL_PATH = "yolo26n.pt"
model = YOLO(MODEL_PATH)
app = Flask(__name__)


@app.route("/")
def index():
    return "Final project server is running"


@app.route("/detect", methods=["POST"])
def detect():
    img = cv2.imdecode(np.frombuffer(request.data, np.uint8), cv2.IMREAD_COLOR)
    boxes = []

    with lock:
        s = state["state"]

    if s == RECOGNIZE and img is not None:
        r = model.predict(img, imgsz=IMGSZ, conf=CONF, verbose=False)[0]
        best_name, best_conf = None, 0.0
        for xyxy, conf, cls in zip(r.boxes.xyxy.tolist(),
                                   r.boxes.conf.tolist(),
                                   r.boxes.cls.tolist()):
            name = model.names[int(cls)]
            boxes.append({"name": name, "conf": round(conf, 2),
                          "box": [int(v) for v in xyxy]})
            if conf > best_conf:                # 主物體 = 信心最高的框
                best_name, best_conf = name, conf

        with lock:
            if state["state"] == RECOGNIZE:
                state["votes"].append((best_name, best_conf))
                log(f"第 {len(state['votes'])} 幀：{best_name} {best_conf:.2f}")
                if len(state["votes"]) >= VOTE_FRAMES:
                    finish(decide(state["votes"]))

    with lock:
        remain = 0
        if state["state"] == APPROACH:
            remain = max(0, HOLD_SEC - (time.time() - state["approach_start"]))
        return jsonify({
            "state": state["state"],
            "distance": state["distance"],
            "remain": round(remain, 1),
            "frames": len(state["votes"]),
            "vote_frames": VOTE_FRAMES,
            "boxes": boxes,
            "result": state["last_result"] if state["state"] == COOLDOWN else None,
        })


if __name__ == "__main__":
    log(f"模式：{'模擬（無 GPIO）' if SIMULATE else '實體 GPIO'}，模型：{MODEL_PATH}")
    threading.Thread(target=sensor_loop, daemon=True).start()
    try:
        app.run(host="0.0.0.0", port=5000, threaded=True)
    finally:
        if not SIMULATE:
            led(False)
            buzzer_pwm.stop()
            GPIO.cleanup()
