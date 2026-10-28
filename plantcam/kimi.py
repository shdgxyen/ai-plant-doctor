"""把照片发给 Kimi 视觉模型（OpenAI 兼容接口）做植物识别和健康判断。"""
import base64

import cv2
import requests

SYSTEM_PROMPT = "你是经验丰富的植物学家和园艺师，擅长根据照片识别植物种类、诊断病虫害和养护问题。回答简洁、具体、可操作。"

DEFAULT_PROMPT = """请识别照片中的植物，并判断它当前是否健康。用中文、按下面的格式回答：

## 植物
名称（学名），识别把握：高 / 中 / 低

## 健康状况
健康 / 轻微问题 / 严重问题 —— 一句话结论

## 发现的问题
逐条列出看到的症状（叶色、斑点、虫害、萎蔫、徒长等）和可能原因；没有就写"未见明显问题"。

## 养护建议
浇水、光照、施肥、病虫害处理等，3～5 条。

如果照片里没有植物、太暗或太模糊，直接说明，并告诉我怎么重拍。"""

MAX_SIDE = 1600  # 发给模型前缩小，省流量和 token；植物细节这个尺寸足够


def _encode_image(path):
    img = cv2.imread(path)
    if img is None:
        raise RuntimeError("读不了这张照片")
    h, w = img.shape[:2]
    scale = MAX_SIDE / max(h, w)
    if scale < 1:
        img = cv2.resize(img, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])
    if not ok:
        raise RuntimeError("照片编码失败")
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode()


def analyze(path, prompt, config, context=None):
    """返回 (回答文本, usage 字典)。config 来自 .env：API key、base_url、model；
    context 是拍照时的传感器读数说明，有的话一起发给模型。"""
    api_key = config.get("MOONSHOT_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("还没有配置 Kimi API Key，按说明运行 set-key.sh")
    base_url = config.get("MOONSHOT_BASE_URL", "https://api.moonshot.cn/v1").rstrip("/")
    model = config.get("MOONSHOT_MODEL", "kimi-k3")
    text = prompt or DEFAULT_PROMPT
    if context:
        text = f"【拍照时的环境数据，来自传感器，可能有误差；与照片矛盾时以照片为准】\n{context}\n\n{text}"

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [  # 视觉模型要求 content 是数组
                    {"type": "image_url", "image_url": {"url": _encode_image(path)}},
                    {"type": "text", "text": text},
                ],
            },
        ],
    }
    try:
        resp = requests.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=(10, 300),  # kimi-k3 会先思考，回答可能要几十秒
        )
    except requests.RequestException as e:
        raise RuntimeError(f"连不上 Kimi 接口：{e}") from e
    if resp.status_code != 200:
        try:
            detail = resp.json().get("error", {}).get("message") or resp.text
        except ValueError:
            detail = resp.text
        raise RuntimeError(f"Kimi 接口返回 {resp.status_code}：{detail[:300]}")
    data = resp.json()
    return data["choices"][0]["message"]["content"], data.get("usage", {})
