"""通过 USB 串口和 Uno 通信：后台读传感器数据，记录历史和浇水事件，转发浇水命令。

Uno 每 2 秒发一行 JSON（见 uno/plantcam_uno/plantcam_uno.ino），事件行带 "event" 字段。
历史数据每分钟记一个点，按天写进 data/sensors-YYYYMMDD.csv，重启后从文件恢复最近 24 小时。
"""
import csv
import glob
import json
import os
import socket
import termios
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

import serial

HISTORY_FIELDS = ["ts", "soil", "t", "h", "light", "water"]
FLASH_LOCK = "/tmp/plantcam-uno-flashing"  # uno/uno.sh 烧录时创建；存在期间绝不打开串口
IP_RESEND_SECONDS = 30  # 定时把树莓派 IP 发给 Uno，IP 变了屏幕也会跟着变


def local_ip():
    """树莓派当前在局域网里的 IPv4 地址（走默认路由的那块网卡）；拿不到返回 None。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # UDP connect 不会真的发包，只是选出网卡
            return s.getsockname()[0]
    except OSError:
        return None


EVENT_NAMES = {
    "pump_on": "开始浇水", "pump_off": "停止浇水", "refused": "拒绝浇水",
    "boot": "Uno 启动", "bad_command": "无效命令",
}
EVENT_DETAILS = {
    "auto": "自动", "manual": "手动", "done": "到时", "tank_low": "水箱缺水",
    "restart": "重新开始", "auto_on": "自动浇水开", "auto_off": "自动浇水关",
}


def faults(d):
    """根据原始读数判断哪些传感器像是接线有问题，返回 {传感器: 说明}。"""
    out = {}
    if d.get("soil_raw", 0) <= 5:
        out["soil"] = "读数一直是 0，信号线可能接到了 GND"
    elif d.get("soil_raw", 0) >= 1015:
        out["soil"] = "读数满量程，探头不在土里或信号线接到了 5V"
    if d.get("water", 0) >= 6.2:  # 换算前约 1015 以上，水位传感器泡满水也到不了
        out["water"] = "读数满量程，信号线可能接到了 5V"
    if d.get("dht_err"):
        out["dht"] = "DHT11 没有响应，检查 D4 接线"
    return out


class UnoLink:
    def __init__(self, data_dir, port=None, baud=9600):
        self.port = port
        self.baud = baud
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(exist_ok=True)
        self.latest = None
        self.latest_at = 0.0
        self.history = deque(maxlen=24 * 60)  # 每分钟一个点
        self.events = deque(maxlen=30)
        self._ser = None
        self._lock = threading.Lock()
        self._released = False
        self._last_point = 0.0
        self._ip_sent_at = 0.0
        self._load_history()
        threading.Thread(target=self._run, daemon=True).start()

    # ---------- 串口 ----------
    def _find_port(self):
        if self.port:
            return self.port
        ports = sorted(glob.glob("/dev/serial/by-id/*1a86*7523*")) + sorted(glob.glob("/dev/ttyUSB*"))
        return ports[0] if ports else None

    def _run(self):
        while True:
            busy = self._released or os.path.exists(FLASH_LOCK)
            port = None if busy else self._find_port()
            if not port:
                time.sleep(2)
                continue
            try:
                with serial.Serial(port, self.baud, timeout=1) as ser:
                    # 关串口时不拉低 DTR：之后重连就不会再让 Uno 复位
                    # （复位期间 D8 悬空，水泵可能被误触发；烧录时 avrdude 会自己拉 DTR 复位）
                    attrs = termios.tcgetattr(ser.fd)
                    attrs[2] &= ~termios.HUPCL
                    termios.tcsetattr(ser.fd, termios.TCSANOW, attrs)
                    with self._lock:
                        self._ser = ser
                    self._ip_sent_at = 0.0
                    while not self._released and not os.path.exists(FLASH_LOCK):
                        line = ser.readline()
                        if line:
                            self._handle(line)
                        self._send_ip_if_due()
            except (serial.SerialException, OSError):
                pass  # Uno 被拔掉或正在烧录，稍后重连
            finally:
                with self._lock:
                    self._ser = None
            time.sleep(2)

    def release(self, timeout=5):
        """烧录固件前让出串口。"""
        self._released = True
        deadline = time.monotonic() + timeout
        while self._ser is not None and time.monotonic() < deadline:
            time.sleep(0.1)

    def reconnect(self):
        self._released = False

    def _send_ip_if_due(self):
        if time.monotonic() - self._ip_sent_at < IP_RESEND_SECONDS:
            return
        self._ip_sent_at = time.monotonic()
        ip = local_ip()
        if ip:
            try:
                self.send(f"IP {ip}")
            except (RuntimeError, serial.SerialException, OSError):
                pass

    def send(self, command):
        with self._lock:
            if self._ser is None:
                raise RuntimeError("Uno 没有连接")
            self._ser.write((command + "\n").encode())

    # ---------- 数据 ----------
    def _handle(self, raw):
        try:
            msg = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return  # 刚复位时可能有半行乱码
        now = time.time()
        if "event" in msg:
            if msg["event"] == "boot":
                self._ip_sent_at = 0.0  # Uno 重启后 IP 丢了，马上重发
            stamp = datetime.now()
            self.events.appendleft({
                "time": stamp.strftime("%m-%d %H:%M:%S"),
                "event": msg["event"],
                "text": EVENT_NAMES.get(msg["event"], msg["event"]),
                "detail": EVENT_DETAILS.get(msg.get("detail", ""), msg.get("detail", "")),
            })
            self._append_csv("events", stamp, [stamp.isoformat(timespec="seconds"), msg["event"], msg.get("detail", "")])
            return
        self.latest, self.latest_at = msg, now
        if now - self._last_point >= 60:
            self._last_point = now
            point = {"ts": int(now), "soil": msg.get("soil"), "t": msg.get("t"), "h": msg.get("h"),
                     "light": msg.get("light"), "water": msg.get("water")}
            bad = faults(msg)  # 接线有问题的读数不进历史曲线
            if "dht" in bad:
                point["t"] = point["h"] = None
            if "soil" in bad:
                point["soil"] = None
            if "water" in bad:
                point["water"] = None
            self.history.append(point)
            self._append_csv("sensors", datetime.now(), [point[k] for k in HISTORY_FIELDS])

    def _append_csv(self, kind, stamp, row):
        path = self.data_dir / f"{kind}-{stamp:%Y%m%d}.csv"
        with path.open("a", newline="") as f:
            csv.writer(f).writerow(row)

    def _load_history(self):
        since = time.time() - 24 * 3600
        for day in (datetime.now() - timedelta(days=1), datetime.now()):
            path = self.data_dir / f"sensors-{day:%Y%m%d}.csv"
            if not path.exists():
                continue
            with path.open(newline="") as f:
                for row in csv.reader(f):
                    try:
                        point = {k: (float(v) if v not in ("", "None") else None) for k, v in zip(HISTORY_FIELDS, row)}
                    except ValueError:
                        continue
                    if point["ts"] and point["ts"] >= since:
                        point["ts"] = int(point["ts"])
                        self.history.append(point)

    @property
    def online(self):
        return self.latest is not None and time.time() - self.latest_at < 10

    def status(self):
        latest = self.latest if self.online else None
        return {"online": self.online, "latest": latest, "faults": faults(latest) if latest else {},
                "events": list(self.events)[:10]}

    def summary_for_ai(self):
        """给 Kimi 的环境数据说明；Uno 不在线时返回 None。"""
        if not self.online:
            return None
        d = self.latest
        bad = faults(d)  # 接线有问题的读数不发给模型，免得误导
        parts = []
        if "soil" not in bad:
            parts.append(f"土壤湿度 {d['soil']}%（低于 {d['dry']}% 视为偏干）")
        if "dht" not in bad:
            parts.append(f"空气温度 {d['t']}°C、空气湿度 {d['h']}%")
        parts.append(f"光照读数 {d['light']}/1023（越大越亮，500 以上算光线充足）")
        if "water" not in bad:
            parts.append(f"浇水水箱水位 {d['water']} cm" + ("（缺水）" if d.get("tank_low") else ""))
        last = next((e for e in self.events if e["event"] == "pump_on"), None)
        if last:
            parts.append(f"最近一次浇水：{last['time']}（{last['detail']}）")
        return "；".join(parts) + "。"
