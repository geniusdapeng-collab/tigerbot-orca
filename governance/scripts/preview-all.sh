#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export SERVER_HOST=127.0.0.1 SERVICE_C_DEMO_AUTH=false WORKLOOM_TEST_FIXTURES=0
export SERVER_PORT="${SERVER_PORT:-9660}"
export WEB_PORT="${WEB_PORT:-4650}" WEBB_PORT="${WEBB_PORT:-4651}" WEBC_PORT="${WEBC_PORT:-4652}"
pnpm db:migrate
exec pnpm exec concurrently --kill-others --names server,pc,mobile,service \
  "pnpm -C apps/server start" \
  "pnpm -C apps/web exec vite --host 127.0.0.1 --port $WEB_PORT --strictPort" \
  "pnpm -C apps/webb exec vite --host 127.0.0.1 --port $WEBB_PORT --strictPort" \
  "pnpm -C apps/webc exec vite --host 127.0.0.1 --port $WEBC_PORT --strictPort"
