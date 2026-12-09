#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../governance"
pnpm setup
printf '%s\n' '数据库已迁移。运行 pnpm preview:all 启动 ORCA 治理工作台。'
