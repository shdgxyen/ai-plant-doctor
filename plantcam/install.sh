#!/bin/bash
# 在树莓派上运行：在虚拟环境里装 Python 依赖（清华 PyPI 镜像，比 apt 的 Debian 源快得多），
# 再把网页服务注册成开机自启
set -euo pipefail
cd "$(dirname "$0")"
APP_DIR="$PWD"
PIP_INDEX="${PIP_INDEX:-https://pypi.tuna.tsinghua.edu.cn/simple}"

echo "== 注册系统服务需要 sudo 权限"
sudo -v

echo "== 安装 Python 依赖"
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q --disable-pip-version-check -i "$PIP_INDEX" -r requirements.txt

mkdir -p photos
if [ ! -f .env ]; then
  cp .env.example .env
fi
chmod 600 .env

echo "== 注册系统服务 plantcam"
sudo tee /etc/systemd/system/plantcam.service >/dev/null <<EOF
[Unit]
Description=Plant camera web app
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/.venv/bin/python $APP_DIR/app.py
Environment=PYTHONUNBUFFERED=1
# 普通用户也能监听 80 端口
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable plantcam
sudo systemctl restart plantcam
sleep 2
systemctl --no-pager --lines=5 status plantcam || true
echo "== 完成：手机浏览器打开 http://$(hostname).local 或 http://$(hostname -I | awk '{print $1}')"
