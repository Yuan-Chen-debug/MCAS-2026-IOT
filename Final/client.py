"""期末專題：動物打卡機（筆電端）

開啟筆電鏡頭，把畫面送到樹莓派，顯示狀態、距離與辨識結果。
執行：py client.py（按 q 結束）
"""

import cv2
import requests

PI_IP = "192.168.137.90"     # 改成樹莓派的 IP（hostname -I）
URL = f"http://{PI_IP}:5000/detect"

COLORS = {
    "IDLE": (200, 200, 200),
    "APPROACH": (0, 255, 255),
    "RECOGNIZE": (255, 128, 0),
    "COOLDOWN": (0, 255, 0),
}

cap = cv2.VideoCapture(0)
if not cap.isOpened():
    raise SystemExit("打不開鏡頭：請關掉 Teams、Meet 等使用鏡頭的程式")

while True:
    ok, frame = cap.read()
    if not ok:
        break

    _, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
    try:
        data = requests.post(URL, data=jpg.tobytes(), timeout=5).json()
    except requests.RequestException as e:
        data = {"state": "NO CONNECTION", "distance": None, "boxes": []}
        print("連不到樹莓派：", e)

    s = data.get("state")
    color = COLORS.get(s, (0, 0, 255))

    # 偵測框
    for b in data.get("boxes", []):
        x1, y1, x2, y2 = b["box"]
        cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 255, 0), 2)
        cv2.putText(frame, f"{b['name']} {b['conf']:.2f}", (x1, max(y1 - 8, 20)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 0), 2)

    # 狀態列
    dist = data.get("distance")
    dist_text = f"{dist} cm" if dist is not None else "-- cm"
    line1 = f"State: {s}   Distance: {dist_text}"
    if s == "APPROACH":
        line2 = f"Hold still... {data.get('remain')} s"
    elif s == "RECOGNIZE":
        line2 = f"Recognizing {data.get('frames')}/{data.get('vote_frames')}"
    elif s == "COOLDOWN" and data.get("result"):
        r = data["result"]
        if r["success"]:
            line2 = f"CHECK-IN OK: {r['employee']} ({r['animal']} {r['avg_conf']})"
        else:
            line2 = f"CHECK-IN FAILED: {r['reason']} ({r['animal']})"
            color = (0, 0, 255)
    else:
        line2 = "Bring the photo closer to the camera"

    cv2.rectangle(frame, (0, 0), (frame.shape[1], 70), (0, 0, 0), -1)
    cv2.putText(frame, line1, (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
    cv2.putText(frame, line2, (10, 58), cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)

    cv2.imshow("Final Project", frame)
    if cv2.waitKey(1) & 0xFF == ord("q"):
        break

cap.release()
cv2.destroyAllWindows()
