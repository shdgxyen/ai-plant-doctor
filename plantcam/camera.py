"""USB 摄像头：按需唤醒。有人要画面（预览或拍照）时才打开，没人用一会儿就关掉，省电也不占设备。"""
import glob
import threading
import time

import cv2


def find_device(spec="auto"):
    """spec 为 auto 时优先用 /dev/v4l/by-id 下的固定名字：USB 摄像头重新插拔后 /dev/videoN 的编号可能会变。"""
    if str(spec).isdigit():
        return int(spec)
    if spec not in ("", "auto"):
        return spec
    ids = sorted(glob.glob("/dev/v4l/by-id/*video-index0"))
    return ids[0] if ids else 0


def device_present(spec="auto"):
    dev = find_device(spec)
    return bool(glob.glob(f"/dev/video{dev}" if isinstance(dev, int) else dev))


class Camera:
    def __init__(self, device="auto", width=1280, height=720, fps=15, idle_timeout=10, warmup=1.5):
        self.device = device
        self.width = width
        self.height = height
        self.fps = fps
        self.idle_timeout = idle_timeout  # 这么多秒没人取帧就关摄像头
        self.warmup = warmup              # 刚打开时自动曝光还没稳定，拍照前至少等这么久
        self.error = None
        self._cond = threading.Condition()  # 底层是 RLock，可重入
        self._thread = None
        self._frame = None
        self._frame_id = 0
        self._started_at = 0.0
        self._last_used = 0.0

    @property
    def active(self):
        """摄像头当前是否开着（在出画面）。"""
        return self._thread is not None and self._thread.is_alive()

    def _ensure_running(self):
        self._last_used = time.monotonic()
        with self._cond:
            if not self.active:
                self._thread = threading.Thread(target=self._run, daemon=True)
                self._thread.start()

    def _run(self):
        dev = find_device(self.device)
        cap = cv2.VideoCapture(dev, cv2.CAP_V4L2)
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        cap.set(cv2.CAP_PROP_FPS, self.fps)  # 降帧率：少解码一半画面，CPU 和功耗都更低
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        if not cap.isOpened():
            self.error = f"打不开摄像头 {dev}，检查 USB 是否插好"
            with self._cond:
                self._cond.notify_all()
            return
        self._started_at = time.monotonic()
        failures = 0
        try:
            while time.monotonic() - self._last_used < self.idle_timeout:
                ok, frame = cap.read()
                if not ok:
                    failures += 1
                    if failures > 50:
                        self.error = "摄像头连续读取失败，可能被拔掉了"
                        return
                    time.sleep(0.1)
                    continue
                failures = 0
                self.error = None
                with self._cond:
                    self._frame = frame
                    self._frame_id += 1
                    self._cond.notify_all()
        finally:
            cap.release()
            with self._cond:
                self._frame = None
                self._cond.notify_all()

    def get_frame(self, after_id=0, timeout=5.0):
        """等一帧编号大于 after_id 的新画面，返回 (frame_id, BGR 图像)。"""
        self._ensure_running()
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._frame is None or self._frame_id <= after_id:
                if not self.active:
                    if self.error:
                        raise RuntimeError(self.error)
                    self._ensure_running()  # 恰好在空闲关闭的瞬间被调用，重新打开
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(self.error or "等待摄像头画面超时")
                self._cond.wait(min(remaining, 0.5))
            return self._frame_id, self._frame

    def photo(self):
        """拍照用：休眠中会先唤醒并等自动曝光稳定，返回一帧新画面。"""
        frame_id, frame = self.get_frame()
        wait = self.warmup - (time.monotonic() - self._started_at)
        if wait > 0:
            time.sleep(wait)
            frame_id, frame = self.get_frame(frame_id)
        return frame

    def status_error(self):
        """给网页显示的摄像头错误：开着时报运行错误，关着时只看设备在不在（旧错误可能已经过时）。"""
        if self.active:
            return self.error
        if not device_present(self.device):
            return "没有找到 USB 摄像头，检查是否插好"
        return None
