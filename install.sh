#!/usr/bin/env bash
# netmon 一键安装脚本
# 用法：在 VPS 上以 root 运行  sudo bash install.sh
# 可选环境变量：NETMON_PORT（默认 8899）、NETMON_QUOTA_GB（月流量额度 GB，0=不限）、NETMON_IFACE（覆盖自动检测的网卡）
set -euo pipefail

INSTALL_DIR=/opt/netmon
PORT=${NETMON_PORT:-8899}

# 1. 检查环境：需要 root 和 python3
if [ "$(id -u)" -ne 0 ]; then
  echo "请用 root 运行：sudo bash install.sh" >&2
  exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "未找到 python3，请先安装：apt update && apt install -y python3" >&2
  exit 1
fi
PYTHON_BIN=$(command -v python3)

# 2. 放置探针程序
#    优先用脚本同目录下的 netmon.py；没有则从 NETMON_URL 下载
mkdir -p "$INSTALL_DIR"
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
if [ -f "$SCRIPT_DIR/netmon.py" ]; then
  cp "$SCRIPT_DIR/netmon.py" "$INSTALL_DIR/netmon.py"
  [ -f "$SCRIPT_DIR/index.html" ] && cp "$SCRIPT_DIR/index.html" "$INSTALL_DIR/index.html"
elif [ -n "${NETMON_URL:-}" ]; then
  curl -fsSL "$NETMON_URL" -o "$INSTALL_DIR/netmon.py"
else
  echo "找不到 netmon.py：请把 netmon.py 放在 install.sh 同目录，或设置 NETMON_URL" >&2
  exit 1
fi

# 3. 生成随机令牌（24 位），已存在则复用，避免重装后链接变化
TOKEN_FILE="$INSTALL_DIR/token"
if [ -f "$TOKEN_FILE" ]; then
  TOKEN=$(cat "$TOKEN_FILE")
else
  if command -v openssl >/dev/null 2>&1; then
    TOKEN=$(openssl rand -hex 12)
  else
    TOKEN=$("$PYTHON_BIN" -c 'import secrets; print(secrets.token_hex(12))')
  fi
  printf '%s' "$TOKEN" > "$TOKEN_FILE"
  chmod 600 "$TOKEN_FILE"
fi

# 4. 设置月流量额度（GB，0 表示不限）
QUOTA_FILE="$INSTALL_DIR/quota"
if [ -f "$QUOTA_FILE" ]; then
  DEFAULT_QUOTA=$(cat "$QUOTA_FILE")
else
  DEFAULT_QUOTA=600
fi

if [ -n "${NETMON_QUOTA_GB:-}" ]; then
  QUOTA_GB="$NETMON_QUOTA_GB"
elif [ -t 0 ]; then
  while true; do
    read -r -p "请输入月流量额度 GB（双向合计，回车默认 ${DEFAULT_QUOTA}，输 0 表示不限）: " INPUT_QUOTA
    QUOTA_GB="${INPUT_QUOTA:-$DEFAULT_QUOTA}"
    if [[ "$QUOTA_GB" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
      break
    fi
    echo "输入无效，请输入非负数字（例如 600、1000 或 0）。"
  done
else
  QUOTA_GB="$DEFAULT_QUOTA"
fi

if ! [[ "$QUOTA_GB" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
  echo "NETMON_QUOTA_GB 无效：$QUOTA_GB（应为非负数字）" >&2
  exit 1
fi
printf '%s' "$QUOTA_GB" > "$QUOTA_FILE"

# 5. 写 systemd 服务文件，令牌、端口和月流量额度通过环境变量传入
IFACE_LINE=""
if [ -n "${NETMON_IFACE:-}" ]; then
  IFACE_LINE="Environment=NETMON_IFACE=$NETMON_IFACE"
fi

cat > /etc/systemd/system/netmon.service <<EOF
[Unit]
Description=netmon lightweight node monitor
After=network.target

[Service]
Environment=NETMON_TOKEN=$TOKEN
Environment=NETMON_PORT=$PORT
Environment=NETMON_QUOTA_GB=$QUOTA_GB
$IFACE_LINE
ExecStart=$PYTHON_BIN $INSTALL_DIR/netmon.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# 6. 启动服务并设为开机自启
systemctl daemon-reload
systemctl enable netmon
systemctl restart netmon
sleep 1
systemctl is-active --quiet netmon || { echo "服务启动失败，看日志：journalctl -u netmon" >&2; exit 1; }

# 7. 打印访问链接（IPv6 自动加方括号，查询失败则用占位符）
if command -v curl >/dev/null 2>&1; then
  PUBLIC_IP=$(curl -fsS --max-time 5 https://api.ip.sb/ip 2>/dev/null || echo "你的服务器IP")
else
  PUBLIC_IP="你的服务器IP"
fi
PUBLIC_IP=${PUBLIC_IP//$'\n'/}
PUBLIC_IP=${PUBLIC_IP//$'\r'/}
if [[ "$PUBLIC_IP" == *:* ]]; then
  HOST="[$PUBLIC_IP]"
else
  HOST="$PUBLIC_IP"
fi

echo
echo "安装完成。月流量额度：${QUOTA_GB} GB（0 表示不限）"
echo "浏览器打开下面的链接查看监控（链接含令牌，不要转发）："
echo "http://${HOST}:${PORT}/${TOKEN}/"
echo
echo "提醒：如果打不开，检查云服务器安全组/防火墙是否放行了 TCP $PORT 端口。"
