#!/bin/sh
set -eu

case "${1:-}" in
    tick)
        LLM_API_KEY=$(cat "${CREDENTIALS_DIRECTORY:?}/deepseek-key")
        export LLM_API_KEY
        ;;
    serve)
        TIGERBOT_WEB_PASSWORD=$(cat "${CREDENTIALS_DIRECTORY:?}/web-password")
        if [ -z "$TIGERBOT_WEB_PASSWORD" ]; then
            printf '%s\n' 'TigerBot web-password credential is empty.' >&2
            exit 1
        fi
        export TIGERBOT_WEB_PASSWORD
        ;;
    publish)
        TIGER_PNL_RESEARCH_WRITE_TOKEN=$(cat "${CREDENTIALS_DIRECTORY:?}/tiger-pnl-research-key")
        if [ -z "$TIGER_PNL_RESEARCH_WRITE_TOKEN" ]; then
            printf '%s\n' 'Tiger PnL research publication credential is empty.' >&2
            exit 1
        fi
        export TIGER_PNL_RESEARCH_WRITE_TOKEN
        ;;
    *)
        printf '%s\n' 'TigerBot service expects tick, serve or publish.' >&2
        exit 2
        ;;
esac

exec "${TIGERBOT_PYTHON:?}" -m tigerbot "$@"
