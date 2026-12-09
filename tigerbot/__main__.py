"""TigerBot commands for an owner-controlled startup environment."""
import argparse
import json
import os
from pathlib import Path
import sys
import time

from trading_system.agent_evidence import EvidenceInvalid
from trading_system.redline.execution import StrictObservationError

from .scheduler import ACTIVE, Native, tick, utc_now


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="Inspect readiness without starting research")
    runner = commands.add_parser("tick", help="Check the morning schedule and reconcile the same run")
    runner.add_argument("--follow", action="store_true", help="Keep reconciling while work is active")
    commands.add_parser("serve", help="Serve the private, read-only workbench")
    commands.add_parser("publish", help="Publish the next verified paper report to Tiger PnL")
    args = parser.parse_args()
    os.umask(0o077)
    root = Path(os.environ.get("TIGERBOT_STATE_DIR", ".tigerbot-orca")).absolute()
    try:
        if args.command == "serve":
            from .web import serve
            serve(root, os.environ.get("TIGERBOT_BIND", "127.0.0.1"),
                  int(os.environ.get("TIGERBOT_PORT", "8776")),
                  os.environ.get("TIGERBOT_WEB_USER", ""), os.environ.get("TIGERBOT_WEB_PASSWORD", ""))
            return 0
        if args.command == "publish":
            from .site_delivery import publish_next, publish_daily_status
            from .website import publication_origin
            if not publication_origin():
                print(json.dumps({"status": "blocked", "code": "SITE_ORIGIN_MISSING"}))
                return 2
            token = os.environ.get("TIGER_PNL_RESEARCH_WRITE_TOKEN", "")
            outcome = publish_next(root, token)
            if token:
                notice = publish_daily_status(root, token)
                if notice:
                    print(json.dumps(notice, ensure_ascii=False), flush=True)
            print(json.dumps(outcome, ensure_ascii=False), flush=True)
            return 2 if outcome["status"] == "blocked" else 0
        native = Native(root)
        if args.command == "doctor":
            result = native.doctor()
            print(json.dumps(result, ensure_ascii=False), flush=True)
            return 0 if result["ready"] else 2
        previous = None
        while True:
            result = tick(root, native)
            # Journald receives identities and statuses, never report content or credentials.
            view = {key: result[key] for key in ("session", "status", "run_id", "error") if key in result}
            if view != previous:
                print(json.dumps(view, ensure_ascii=False), flush=True)
                previous = view
            if not args.follow or result["status"] not in ACTIVE or utc_now() >= result["follow_until"]:
                return 0
            time.sleep(20)
    except (EvidenceInvalid, StrictObservationError, OSError, ValueError) as exc:
        print(f"TigerBot startup or state error ({type(exc).__name__}). Check the private service configuration.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
