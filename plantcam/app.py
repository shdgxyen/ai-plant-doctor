"""植物识别相机：手机打开 http://树莓派地址/ → 预览、拍照或上传 → 交给 Kimi 识别植物和判断健康；
同时通过 USB 连接自动浇水的 Uno，显示环境数据、远程浇水，并把环境数据一起交给 Kimi。
/experiment 是对照实验页：同一张照片"带环境数据"和"只看照片"各分析几次，盲评打分后比较。"""
import csv
import io
import json
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from flask import Flask, Response, abort, jsonify, request, send_from_directory

import kimi
from camera import Camera
from uno_link import UnoLink

BASE = Path(__file__).resolve().parent
PHOTOS = BASE / "photos"
ENV_FILE = BASE / ".env"
NAME_RE = re.compile(r"^\d{8}-\d{6}(-\d+)?$")
PREVIEW_WIDTH = 640
PREVIEW_FPS = 12
UPLOAD_MAX_SIDE = 2048


def load_config():
    """每次调用都重新读 .env，改了 Key 或模型不用重启服务。"""
    cfg = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                cfg[key.strip()] = value.strip().strip("\"'")
    return cfg


cfg = load_config()
camera = Camera(
    device=cfg.get("CAMERA_DEVICE", "auto"),
    width=int(cfg.get("CAMERA_WIDTH", 1280)),
    height=int(cfg.get("CAMERA_HEIGHT", 720)),
    fps=int(cfg.get("CAMERA_FPS", 15)),
    idle_timeout=int(cfg.get("CAMERA_IDLE_SECONDS", 10)),
)
PREVIEW_SECONDS = int(cfg.get("PREVIEW_SECONDS", 60))  # 预览最多开这么久，防止手机一直开着页面让摄像头常亮
uno = UnoLink(BASE / "data", port=cfg.get("UNO_PORT") or None)
MAX_WATER_SECONDS = 15  # 和 Uno 固件里的 MAX_PUMP_MS 一致
app = Flask(__name__, static_folder=str(BASE / "static"), static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 30 * 1024 * 1024
PHOTOS.mkdir(exist_ok=True)

save_lock = threading.Lock()
jobs = {}  # 照片名 -> 正在进行或失败的分析 {"error": str | None}
jobs_lock = threading.Lock()


def photo_path(name):
    path = PHOTOS / f"{name}.jpg"
    if not NAME_RE.match(name) or not path.exists():
        abort(404)
    return path


def save_photo(img):
    """保存原图和缩略图，返回照片名（不含扩展名）。"""
    h, w = img.shape[:2]
    thumb = cv2.resize(img, (320, round(h * 320 / w)), interpolation=cv2.INTER_AREA)
    with save_lock:
        name = base = datetime.now().strftime("%Y%m%d-%H%M%S")
        i = 1
        while (PHOTOS / f"{name}.jpg").exists():
            i += 1
            name = f"{base}-{i}"
        cv2.imwrite(str(PHOTOS / f"{name}.thumb.jpg"), thumb, [cv2.IMWRITE_JPEG_QUALITY, 80])
        cv2.imwrite(str(PHOTOS / f"{name}.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 92])
    return name


def photo_info(name):
    result_file = PHOTOS / f"{name}.json"
    with jobs_lock:
        job = jobs.get(name)
    return {
        "name": name,
        "url": f"/photos/{name}.jpg",
        "thumb": f"/photos/{name}.thumb.jpg",
        "taken": datetime.strptime(name[:15], "%Y%m%d-%H%M%S").strftime("%m-%d %H:%M:%S"),
        "analysis": json.loads(result_file.read_text(encoding="utf-8")) if result_file.exists() else None,
        "analyzing": bool(job) and job["error"] is None,
        "analysis_error": job["error"] if job else None,
        "has_sensors": (PHOTOS / f"{name}.sensors.txt").exists(),
    }


def run_analysis(name, prompt):
    config = load_config()
    started = time.monotonic()
    sensor_file = PHOTOS / f"{name}.sensors.txt"
    context = sensor_file.read_text(encoding="utf-8") if sensor_file.exists() else None
    try:
        text, usage = kimi.analyze(str(PHOTOS / f"{name}.jpg"), prompt, config, context)
    except Exception as e:  # 任何失败都要反馈给网页，不能让任务卡在"分析中"
        with jobs_lock:
            jobs[name] = {"error": str(e)}
        return
    result = {
        "text": text,
        "model": config.get("MOONSHOT_MODEL", "kimi-k3"),
        "prompt": prompt or None,
        "sensors": context,
        "time": datetime.now().isoformat(timespec="seconds"),
        "seconds": round(time.monotonic() - started, 1),
        "usage": usage,
    }
    if (PHOTOS / f"{name}.jpg").exists():  # 分析期间照片可能被删了
        (PHOTOS / f"{name}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    with jobs_lock:
        jobs.pop(name, None)


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html", max_age=0)


@app.get("/stream.mjpg")
def stream():
    def frames():
        frame_id = 0
        deadline = time.monotonic() + PREVIEW_SECONDS
        while time.monotonic() < deadline:
            try:
                frame_id, frame = camera.get_frame(frame_id)
            except RuntimeError:
                return
            h, w = frame.shape[:2]
            small = cv2.resize(frame, (PREVIEW_WIDTH, round(h * PREVIEW_WIDTH / w)), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 70])
            if ok:
                yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + buf.tobytes() + b"\r\n"
            time.sleep(1 / PREVIEW_FPS)

    return Response(frames(), mimetype="multipart/x-mixed-replace; boundary=frame",
                    headers={"Cache-Control": "no-store"})


@app.post("/api/capture")
def capture():
    try:
        img = camera.photo()
    except RuntimeError as e:
        return jsonify(error=str(e)), 503
    name = save_photo(img)
    summary = uno.summary_for_ai()  # 记下拍照那一刻的环境数据，之后重新分析也用这一份
    if summary:
        (PHOTOS / f"{name}.sensors.txt").write_text(summary, encoding="utf-8")
    return jsonify(photo_info(name))


@app.post("/api/upload")
def upload():
    file = request.files.get("file")
    if not file:
        return jsonify(error="没有收到图片"), 400
    img = cv2.imdecode(np.frombuffer(file.read(), np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return jsonify(error="无法识别的图片格式，请用 JPG 或 PNG"), 400
    h, w = img.shape[:2]
    scale = UPLOAD_MAX_SIDE / max(h, w)
    if scale < 1:
        img = cv2.resize(img, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
    return jsonify(photo_info(save_photo(img)))


@app.get("/api/photos")
def list_photos():
    names = sorted((p.stem for p in PHOTOS.glob("*.jpg") if NAME_RE.match(p.stem)), reverse=True)
    return jsonify([photo_info(n) for n in names])


@app.get("/api/photos/<name>")
def get_photo(name):
    photo_path(name)
    return jsonify(photo_info(name))


@app.post("/api/photos/<name>/analyze")
def analyze(name):
    photo_path(name)
    prompt = ((request.get_json(silent=True) or {}).get("prompt") or "").strip()
    with jobs_lock:
        if name not in jobs or jobs[name]["error"] is not None:
            jobs[name] = {"error": None}
            threading.Thread(target=run_analysis, args=(name, prompt), daemon=True).start()
    return jsonify(photo_info(name))


@app.delete("/api/photos/<name>")
def delete_photo(name):
    photo_path(name)
    for suffix in (".jpg", ".thumb.jpg", ".json", ".sensors.txt", ".exp.json"):
        (PHOTOS / f"{name}{suffix}").unlink(missing_ok=True)
    with jobs_lock:
        if name in jobs and jobs[name]["error"] is not None:
            jobs.pop(name)
    return jsonify(ok=True)


@app.get("/photos/<path:filename>")
def photo_file(filename):
    return send_from_directory(PHOTOS, filename, max_age=86400)


@app.get("/api/status")
def status():
    config = load_config()
    return jsonify(
        api_key=bool(config.get("MOONSHOT_API_KEY")),
        model=config.get("MOONSHOT_MODEL", "kimi-k3"),
        camera_error=camera.status_error(),
        camera_active=camera.active,
        preview_seconds=PREVIEW_SECONDS,
        default_prompt=kimi.DEFAULT_PROMPT,
        pump_enabled=pump_enabled(),
        max_water_seconds=MAX_WATER_SECONDS,
    )


# ---------------- 对照实验 ----------------
# 同一张照片分析 EXP_ROUNDS×2 次：一半带拍照时的环境数据，一半只看照片；网页按打乱的顺序给出回答，
# 盲评打分后再揭晓哪条属于哪一组。结果存在 photos/<照片名>.exp.json
EXP_ROUNDS = 3
EXP_PARALLEL = 2  # 同时向 Kimi 发几个请求
exp_lock = threading.Lock()
exp_running = set()


def exp_file(name):
    return PHOTOS / f"{name}.exp.json"


def load_exp(name):
    path = exp_file(name)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def save_exp(name, exp):
    if (PHOTOS / f"{name}.jpg").exists():  # 实验期间照片可能被删了
        exp_file(name).write_text(json.dumps(exp, ensure_ascii=False, indent=2), encoding="utf-8")


def exp_info(name):
    with exp_lock:
        exp = load_exp(name)
    if exp is None:
        return None
    return {**photo_info(name), **exp, "running": name in exp_running}


def run_experiment(name):
    config = load_config()
    with exp_lock:
        exp = load_exp(name)
    todo = [r for r in exp["runs"] if r.get("text") is None]

    def one(run):
        started = time.monotonic()
        try:
            text, _ = kimi.analyze(str(PHOTOS / f"{name}.jpg"), "", config,
                                   exp["sensors"] if run["with_data"] else None)
            update = {"text": text, "seconds": round(time.monotonic() - started, 1), "error": None}
        except Exception as e:
            update = {"error": str(e)}
        with exp_lock:
            cur = load_exp(name)
            if cur is None:
                return
            for r in cur["runs"]:
                if r["id"] == run["id"]:
                    r.update(update)
            save_exp(name, cur)

    try:
        with ThreadPoolExecutor(EXP_PARALLEL) as pool:
            list(pool.map(one, todo))
    finally:
        with exp_lock:
            exp_running.discard(name)


@app.get("/experiment")
def experiment_page():
    return send_from_directory(app.static_folder, "experiment.html", max_age=0)


@app.post("/api/photos/<name>/experiment")
def start_experiment(name):
    """新建实验，或把出错的那几次重新跑一遍。"""
    photo_path(name)
    body = request.get_json(silent=True) or {}
    scenario = str(body.get("scenario") or "").strip()[:60]
    truth = str(body.get("truth") or "").strip()[:200]
    sensor_file = PHOTOS / f"{name}.sensors.txt"
    if not sensor_file.exists():
        return jsonify(error="这张照片拍摄时没有环境数据（Uno 不在线），请用装置重新拍一张"), 400
    with exp_lock:
        if name in exp_running:
            return jsonify(error="这张照片的实验正在进行"), 409
        exp = load_exp(name)
        if exp is None:
            if not scenario or not truth:
                return jsonify(error="请填写实验情况和标准答案"), 400
            runs = [{"id": f"r{i + 1}", "with_data": i < EXP_ROUNDS, "text": None} for i in range(EXP_ROUNDS * 2)]
            # 网页按这个顺序显示，看不出组别；前一半不能全是同一组，否则打分的人容易猜出来
            while True:
                order = random.sample([r["id"] for r in runs], len(runs))
                if len({r["with_data"] for r in runs if r["id"] in order[:EXP_ROUNDS]}) == 2:
                    break
            exp = {
                "scenario": scenario,
                "truth": truth,
                "sensors": sensor_file.read_text(encoding="utf-8"),
                "created": datetime.now().isoformat(timespec="seconds"),
                "runs": runs,
                "order": order,
            }
        else:
            exp["scenario"] = scenario or exp["scenario"]
            exp["truth"] = truth or exp["truth"]
            for r in exp["runs"]:
                if r.get("error"):
                    r.update(text=None, error=None)
        save_exp(name, exp)
        exp_running.add(name)
    threading.Thread(target=run_experiment, args=(name,), daemon=True).start()
    return jsonify(exp_info(name))


@app.get("/api/experiments")
def list_experiments():
    names = sorted((p.name[:-len(".exp.json")] for p in PHOTOS.glob("*.exp.json")), reverse=True)
    return jsonify([info for info in map(exp_info, names) if info])


@app.post("/api/experiments/<name>/score")
def score_experiment(name):
    """给一次回答打分：说对主要问题 0/1，建议具体 0～2，错误建议 0/1（扣分）；没选的项传 null。"""
    photo_path(name)
    body = request.get_json(silent=True) or {}
    limits = {"hit": 1, "useful": 2, "wrong": 1}
    score = {}
    for key, top in limits.items():
        value = body.get(key)
        if value is not None and (not isinstance(value, int) or not 0 <= value <= top):
            return jsonify(error="分数不对"), 400
        score[key] = value
    with exp_lock:
        exp = load_exp(name)
        run = next((r for r in (exp or {}).get("runs", []) if r["id"] == body.get("run")), None)
        if run is None:
            abort(404)
        run["score"] = score
        save_exp(name, exp)
    return jsonify(exp_info(name))


@app.delete("/api/experiments/<name>")
def delete_experiment(name):
    photo_path(name)
    with exp_lock:
        if name in exp_running:
            return jsonify(error="实验正在进行，等它结束再删"), 409
        exp_file(name).unlink(missing_ok=True)
    return jsonify(ok=True)


@app.get("/api/experiments.csv")
def experiments_csv():
    """导出全部实验的打分，用 Excel 打开（带 BOM，中文不乱码）。"""
    out = io.StringIO()
    out.write("﻿")
    w = csv.writer(out)
    w.writerow(["照片", "实验情况", "标准答案", "回答编号", "组别", "说对主要问题", "建议具体", "错误建议", "总分", "用时（秒）"])
    for info in list_experiments().get_json():
        for n, run_id in enumerate(info["order"], 1):
            r = next(x for x in info["runs"] if x["id"] == run_id)
            s = r.get("score") or {}
            total = s["hit"] + s["useful"] - s["wrong"] if None not in (s.get("hit"), s.get("useful"), s.get("wrong")) else ""
            w.writerow([info["name"], info["scenario"], info["truth"], f"回答 {n}",
                        "带环境数据" if r["with_data"] else "只看照片",
                        s.get("hit", ""), s.get("useful", ""), s.get("wrong", ""), total, r.get("seconds", "")])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=experiments.csv"})


# ---------------- 浇水装置（Uno） ----------------
def pump_enabled():
    """水泵测试通过前，.env 里不写 PUMP_ENABLED=1，网页上也不显示浇水按钮。"""
    return load_config().get("PUMP_ENABLED") == "1"


def uno_command(command):
    try:
        uno.send(command)
    except RuntimeError as e:
        return jsonify(error=str(e)), 503
    time.sleep(0.3)  # Uno 收到命令后会立刻回报一次状态
    return jsonify(uno.status())


@app.get("/api/sensors")
def sensors():
    return jsonify(uno.status())


@app.get("/api/sensors/history")
def sensors_history():
    return jsonify(list(uno.history))


@app.post("/api/water")
def water():
    if not pump_enabled():
        return jsonify(error="水泵还没测试，暂未启用"), 403
    seconds = (request.get_json(silent=True) or {}).get("seconds", 5)
    if not isinstance(seconds, (int, float)) or not 1 <= seconds <= MAX_WATER_SECONDS:
        return jsonify(error=f"浇水时长要在 1～{MAX_WATER_SECONDS} 秒之间"), 400
    return uno_command(f"WATER {int(seconds)}")


@app.post("/api/pump/stop")
def pump_stop():
    return uno_command("STOP")


@app.post("/api/auto")
def set_auto():
    if not pump_enabled():
        return jsonify(error="水泵还没测试，暂未启用"), 403
    on = bool((request.get_json(silent=True) or {}).get("on"))
    return uno_command(f"AUTO {int(on)}")


@app.post("/api/mute")
def set_mute():
    """蜂鸣器静音，和水泵无关，随时可用。"""
    on = bool((request.get_json(silent=True) or {}).get("on"))
    return uno_command(f"MUTE {int(on)}")


@app.post("/api/uno/<action>")
def uno_port(action):
    """给 uno/uno.sh 烧录固件用：先让出串口，烧完再连回来。只接受本机请求。"""
    if request.remote_addr not in ("127.0.0.1", "::1") or action not in ("release", "reconnect"):
        abort(404)
    if action == "release":
        uno.release()
    else:
        uno.reconnect()
    return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(cfg.get("PORT", 80)), threaded=True)
