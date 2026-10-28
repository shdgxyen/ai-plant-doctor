#!/bin/bash
# 把 Kimi API Key 写进 .env（输入时不显示），然后用它测试一下接口
set -euo pipefail
cd "$(dirname "$0")"

read -rsp "粘贴 Kimi API Key（输入时不显示），按回车确认: " key
echo
if [ -z "$key" ]; then
  echo "没有输入，已取消"
  exit 1
fi

touch .env
chmod 600 .env
{ grep -v '^MOONSHOT_API_KEY=' .env || true; echo "MOONSHOT_API_KEY=$key"; } > .env.tmp
chmod 600 .env.tmp
mv .env.tmp .env
echo "已保存，正在测试……"

.venv/bin/python - <<'EOF'
import sys
import requests
sys.path.insert(0, ".")
from app import load_config

cfg = load_config()
base = cfg.get("MOONSHOT_BASE_URL", "https://api.moonshot.cn/v1").rstrip("/")
model = cfg.get("MOONSHOT_MODEL", "kimi-k3")
try:
    r = requests.get(f"{base}/models", headers={"Authorization": f"Bearer {cfg['MOONSHOT_API_KEY']}"}, timeout=15)
except requests.RequestException as e:
    sys.exit(f"连不上 {base}：{e}")
if r.status_code != 200:
    sys.exit(f"Key 不可用（{r.status_code}）：{r.text[:200]}\n如果是国际站的 Key，把 .env 里的 MOONSHOT_BASE_URL 改成 https://api.moonshot.ai/v1")
models = sorted(m["id"] for m in r.json().get("data", []))
print("Key 可用。账号可用的 kimi 模型：", ", ".join(m for m in models if "kimi" in m) or "（无）")
if model not in models:
    print(f"注意：当前配置的模型 {model} 不在列表里，请把 .env 里的 MOONSHOT_MODEL 改成上面某个支持图片的模型")
EOF
