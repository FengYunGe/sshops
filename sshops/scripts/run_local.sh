#!/usr/bin/env bash
# 本地开发启动脚本：从固定环境文件读取密钥，避免每次重启更换 MASTER_KEY。
# 环境文件默认路径：~/.config/sshops/local.env（600 权限，不入仓库）；
# 兼容历史路径 ~/.config/sshops/env。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${SSHOPS_ENV_FILE:-$HOME/.config/sshops/local.env}"
if [[ ! -f "$ENV_FILE" && -f "$HOME/.config/sshops/env" ]]; then
  ENV_FILE="$HOME/.config/sshops/env"
fi

if [[ ! -f "$ENV_FILE" ]]; then
  echo "缺少本地环境文件：$ENV_FILE" >&2
  echo "请创建该文件并至少填写：MASTER_KEY（Base64 32 字节）、JWT_SECRET、POSTGRES_DSN" >&2
  exit 1
fi

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

cd "$ROOT"
exec .venv/bin/uvicorn app.main:app --host "${HOST:-0.0.0.0}" --port "${PORT:-8000}" --workers 1
