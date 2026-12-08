#!/usr/bin/env bash
# ============================================================================
#  ssh-mcp 一键部署（本机运维 MCP，纯 Python 标准库，无第三方依赖）
#
#  最简（源码自动三选一：GitHub raw → jsDelivr → 自建站，谁活着用谁）：
#    curl -fsSL https://raw.githubusercontent.com/lszyk26/ssh-mcp-deploy/main/install.sh | sudo bash
#    curl -fsSL https://cdn.jsdelivr.net/gh/lszyk26/ssh-mcp-deploy@main/install.sh | sudo bash
#    curl -fsSL https://ops.0lt.top/i-f01a9d46de/install.sh | sudo bash
#
#  常用：
#    ... | sudo bash -s -- --name=us-1
#    ... | sudo bash -s -- --name=hk-1 --port=9090
#    ... | sudo bash -s -- --name=hk-1 --domain=hk.example.com   # 顺带上 HTTPS
#    ... | sudo bash -s -- --token=自己指定的token
#
#  幂等：重复执行会保留原 token、备份旧代码、重启服务。
# ============================================================================
set -euo pipefail

# 源码候选（按顺序试，第一个能拉到 files.txt 的就用它）
BASE_URLS="${SSHMCP_BASE_URLS:-https://raw.githubusercontent.com/lszyk26/ssh-mcp-deploy/main
https://cdn.jsdelivr.net/gh/lszyk26/ssh-mcp-deploy@main
https://ops.0lt.top/i-f01a9d46de}"
BASE_URL="${SSHMCP_BASE_URL:-}"
PREFIX="${SSHMCP_PREFIX:-/opt/ssh-mcp}"
UNIT="${SSHMCP_UNIT:-ssh-mcp}"
PORT="${SSHMCP_PORT:-9090}"
BIND="0.0.0.0"
TOKEN_ARG=""
DOMAIN=""
LABEL="$(hostname 2>/dev/null || echo server)"
OPEN_FW=1
DO_SYSTEMD=1
UNIT_FILE="/etc/systemd/system/${UNIT}.service"
LOG_FILE="/var/log/ssh-mcp.log"

c_g="\033[32m"; c_y="\033[33m"; c_r="\033[31m"; c_b="\033[36m"; c_0="\033[0m"
say()  { printf "%b\n" "$*"; }
ok()   { printf "${c_g}✔${c_0} %s\n" "$*"; }
warn() { printf "${c_y}!${c_0} %s\n" "$*"; }
die()  { printf "${c_r}✘ %s${c_0}\n" "$*" >&2; exit 1; }

usage() {
  cat <<'USAGE'
ssh-mcp 一键部署

  --name=<标签>       服务器标签，写进 systemd 描述（如 us-1 / hk-1）
  --port=<端口>       监听端口，默认 9090
  --token=<token>     指定访问 token（不给则自动生成；已装过会沿用旧 token）
  --domain=<域名>     配 nginx + Let's Encrypt 证书，走 https://域名/mcp
  --dir=<目录>        安装目录，默认 /opt/ssh-mcp
  --no-firewall       不改动防火墙
  --no-systemd        只落盘不装服务（调试用）
  -h, --help          显示帮助
USAGE
}

for a in "$@"; do
  case "$a" in
    --token=*) TOKEN_ARG="${a#*=}" ;;
    --port=*)  PORT="${a#*=}" ;;
    --domain=*) DOMAIN="${a#*=}" ;;
    --name=*)  LABEL="${a#*=}" ;;
    --dir=*)   PREFIX="${a#*=}" ;;
    --base-url=*) BASE_URL="${a#*=}" ;;
    --no-firewall) OPEN_FW=0 ;;
    --no-systemd)  DO_SYSTEMD=0 ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数：$a（--help 看用法）" ;;
  esac
done

say ""
say "${c_b}════════ ssh-mcp 一键部署 ════════${c_0}"
say "  服务器标签 : $LABEL"
say "  安装目录   : $PREFIX"
say "  监听       : ${BIND}:${PORT}"
say "  源码来源   : ${BASE_URL:-自动（GitHub → jsDelivr → 自建站）}"
say ""

# ---------------------------------------------------------------- 前置检查
[ "$(id -u)" -eq 0 ] || die "需要 root 权限。请这样跑：curl -fsSL <链接> | sudo bash"
[ -n "$PORT" ] && [[ "$PORT" =~ ^[0-9]+$ ]] || die "端口不合法：$PORT"

if [ "$DO_SYSTEMD" = 1 ]; then
  command -v systemctl >/dev/null 2>&1 || die "这台机器没有 systemd，请加 --no-systemd 或换受支持的镜像"
fi

pm_install() {
  if command -v apt-get >/dev/null 2>&1; then
    DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null 2>&1 || true
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@" >/dev/null
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y -q "$@" >/dev/null
  elif command -v yum >/dev/null 2>&1; then
    yum install -y -q "$@" >/dev/null
  elif command -v apk >/dev/null 2>&1; then
    apk add --no-cache "$@" >/dev/null
  else
    return 1
  fi
}

MISSING=""
command -v python3 >/dev/null 2>&1 || MISSING="$MISSING python3"
command -v curl    >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 || MISSING="$MISSING curl"
if [ -n "$MISSING" ]; then
  say "安装基础依赖：$MISSING"
  pm_install $MISSING ca-certificates || die "依赖安装失败，请手动装：$MISSING"
fi
command -v python3 >/dev/null 2>&1 || die "python3 仍不可用"

# PyYAML：ssh_yaml 需要；装不上不影响其他工具
python3 -c "import yaml" 2>/dev/null || \
  pm_install python3-yaml >/dev/null 2>&1 || pm_install python3-pyyaml >/dev/null 2>&1 || \
  warn "PyYAML 未安装，ssh_yaml 会不可用（其他工具正常）"

fetch() { # fetch <url> <dest>
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 3 --connect-timeout 15 "$1" -o "$2"
  else
    wget -qO "$2" "$1"
  fi
}

# ---------------------------------------------------------------- 拉取程序
mkdir -p "$PREFIX"
STAMP="$(date +%Y%m%d%H%M%S)"
FILES="mcp_server.py oauth_mcp.py extra_tools.py extra_tools2.py extra_tools3.py extra_tools4.py extra_tools5.py"
MANIFEST="$(mktemp)"
for _u in ${BASE_URL:-} $BASE_URLS; do
  if fetch "$_u/files.txt" "$MANIFEST" 2>/dev/null && [ -s "$MANIFEST" ]; then
    BASE_URL="$_u"
    _fl="$(sed -e 's/#.*//' -e 's/[[:space:]]*$//' -e '/^$/d' "$MANIFEST" | tr -d '\r' | tr '\n' ' ')"
    [ -n "${_fl// /}" ] && FILES="$_fl"
    break
  fi
done
rm -f "$MANIFEST"
[ -n "$BASE_URL" ] || die "所有源码地址都拉不到 files.txt（GitHub / jsDelivr / 自建站全挂）"
ok "源码来源：$BASE_URL"
for f in $FILES; do
  [ -f "$PREFIX/$f" ] && cp -a "$PREFIX/$f" "$PREFIX/$f.bak-install-$STAMP"
  fetch "$BASE_URL/$f" "$PREFIX/$f.tmp" || die "下载失败：$BASE_URL/$f"
  mv -f "$PREFIX/$f.tmp" "$PREFIX/$f"
done
chmod 644 "$PREFIX"/*.py
python3 -m py_compile $PREFIX/*.py \
  || die "程序自检失败（文件可能下载不完整）"
ok "程序已就位（$(python3 -V 2>&1)，$(echo $FILES | wc -w) 个文件）"

# ---------------------------------------------------------------- token
if [ -z "$TOKEN_ARG" ] && [ -f "$UNIT_FILE" ]; then
  OLD_TOKEN="$(sed -n 's/^Environment=SSHMCP_TOKEN=//p' "$UNIT_FILE" | head -1)"
  [ -n "$OLD_TOKEN" ] && TOKEN_ARG="$OLD_TOKEN" && warn "沿用已安装的 token"
fi
if [ -z "$TOKEN_ARG" ]; then
  TOKEN_ARG="$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')"
  ok "已生成随机 token"
fi

# ---------------------------------------------------------------- 服务
if [ "$DO_SYSTEMD" = 1 ]; then
  cat > "$UNIT_FILE" <<EOF
[Unit]
Description=ssh-mcp server ops ($LABEL)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$PREFIX
Environment=SSHMCP_HOST=$BIND
Environment=SSHMCP_PORT=$PORT
Environment=SSHMCP_TOKEN=$TOKEN_ARG
Environment=SSHMCP_OAUTH_ADVERTISE=1
Environment=PYTHONUNBUFFERED=1
ExecStart=$(command -v python3) $PREFIX/mcp_server.py
Restart=always
RestartSec=3
StandardOutput=append:$LOG_FILE
StandardError=append:$LOG_FILE

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable "$UNIT" >/dev/null 2>&1 || true
  systemctl restart "$UNIT"
  ok "服务已启动：$UNIT"
else
  # 注意：必须把 PORT/TOKEN 通过环境变量传给进程，否则会退回默认 127.0.0.1:9090
  SSHMCP_HOST="$BIND" SSHMCP_PORT="$PORT" SSHMCP_TOKEN="$TOKEN_ARG" SSHMCP_OAUTH_ADVERTISE=1 \
    PYTHONUNBUFFERED=1 nohup python3 "$PREFIX/mcp_server.py" >>"$LOG_FILE" 2>&1 &
  ok "已后台启动（无 systemd 模式，pid=$!）"
fi

# ---------------------------------------------------------------- 自检
HEALTH=""
for i in $(seq 1 25); do
  HEALTH="$(curl -fsS "http://127.0.0.1:${PORT}/health?token=${TOKEN_ARG}" 2>/dev/null || true)"
  [ -n "$HEALTH" ] && break
  sleep 1
done
if [ -z "$HEALTH" ]; then
  warn "本机自检没通，最近日志："
  tail -n 20 "$LOG_FILE" 2>/dev/null || true
  die "启动失败，排查：systemctl status $UNIT -l"
fi
ok "本机自检通过：$(echo "$HEALTH" | head -c 160)"

TOOLN="$(curl -fsS -X POST "http://127.0.0.1:${PORT}/mcp?token=${TOKEN_ARG}" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' 2>/dev/null \
  | python3 -c 'import sys,json;print(len(json.load(sys.stdin)["result"]["tools"]))' 2>/dev/null || true)"
if [ -n "${TOOLN:-}" ]; then
  if [ "$TOOLN" -lt 59 ]; then
    warn "只加载到 ${TOOLN} 个工具（完整版 59），检查 $PREFIX 下 extra_tools*.py 是否齐、日志有无「加载失败」"
  else
    ok "工具数：${TOOLN}"
  fi
fi

# ---------------------------------------------------------------- 防火墙
if [ "$OPEN_FW" = 1 ]; then
  if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
    ufw allow "${PORT}/tcp" >/dev/null 2>&1 && ok "ufw 已放行 ${PORT}/tcp"
  elif command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    firewall-cmd --permanent --add-port="${PORT}/tcp" >/dev/null 2>&1 || true
    firewall-cmd --reload >/dev/null 2>&1 || true
    ok "firewalld 已放行 ${PORT}/tcp"
  fi
fi

# ---------------------------------------------------------------- 可选 HTTPS
SCHEME="http"; HOSTPART=""
if [ -n "$DOMAIN" ]; then
  say ""
  say "配置域名 $DOMAIN 的 HTTPS（nginx + certbot）…"
  if command -v apt-get >/dev/null 2>&1; then
    pm_install nginx certbot python3-certbot-nginx >/dev/null 2>&1 || warn "nginx/certbot 安装失败"
  elif command -v dnf >/dev/null 2>&1; then
    pm_install nginx certbot python3-certbot-nginx >/dev/null 2>&1 || warn "nginx/certbot 安装失败"
  fi
  if command -v nginx >/dev/null 2>&1 && command -v certbot >/dev/null 2>&1; then
    mkdir -p /var/www/certbot
    cat > "/etc/nginx/conf.d/ssh-mcp-${UNIT}.conf" <<EOF
server {
    listen 80;
    server_name $DOMAIN;
    access_log off;
    location /.well-known/acme-challenge/ { root /var/www/certbot; }
    location / {
        proxy_pass http://127.0.0.1:$PORT;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_buffering off;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
    }
}
EOF
    nginx -t >/dev/null 2>&1 && systemctl reload nginx >/dev/null 2>&1 || warn "nginx 配置检查失败"
    if certbot --nginx -d "$DOMAIN" --redirect --non-interactive --agree-tos \
         --register-unsafely-without-email >/tmp/certbot-sshmcp.log 2>&1; then
      ok "证书已签发：$DOMAIN"
      SCHEME="https"; HOSTPART="$DOMAIN"
      # 有 nginx 前置后只监听本机，避免绕过 HTTPS 直连端口
      sed -i 's/^Environment=SSHMCP_HOST=.*/Environment=SSHMCP_HOST=127.0.0.1/' "$UNIT_FILE"
      systemctl daemon-reload && systemctl restart "$UNIT"
    else
      warn "certbot 失败（域名是否已解析到本机？80 端口是否放行？）日志：/tmp/certbot-sshmcp.log"
      warn "先按 http://公网IP:PORT 使用，稍后可重跑 --domain= 补证书"
    fi
  else
    warn "没装上 nginx/certbot，跳过 HTTPS"
  fi
fi

if [ -z "$HOSTPART" ]; then
  PUBIP="$(curl -fsS --connect-timeout 5 https://api.ipify.org 2>/dev/null || true)"
  [ -n "$PUBIP" ] || PUBIP="$(curl -fsS --connect-timeout 5 https://ifconfig.me 2>/dev/null || true)"
  [ -n "$PUBIP" ] || PUBIP="$(hostname -I 2>/dev/null | awk '{print $1}')"
  HOSTPART="$PUBIP:$PORT"
fi
URL="${SCHEME}://${HOSTPART}/mcp?token=${TOKEN_ARG}"

say ""
say "${c_g}════════ 部署完成 ════════${c_0}"
say "  MCP 地址（直接粘进客户端）："
say "  ${c_b}${URL}${c_0}"
say ""
say "  本机验证："
say "  curl -s \"http://127.0.0.1:${PORT}/health?token=${TOKEN_ARG}\""
say ""
say "  常用命令：systemctl status ${UNIT} | journalctl -u ${UNIT} -n 50 | tail -f ${LOG_FILE}"
say "  重装/升级：重跑本脚本即可（token 与配置保留）"
say ""
