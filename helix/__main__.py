"""Entry point: ``python3 -m helix`` starts the Helix control centre.

Production startup differs from development in three ways, all handled here:

1. configuration is validated *before* the socket opens, so an unsafe posture
   (anonymous access on a non-loopback bind, an OIDC mode with no key source) is
   a refusal to boot rather than a runtime surprise;
2. shutdown is graceful by default, so a rolling restart does not strand runs;
3. the bind address is printed explicitly, because "which interface am I on" is
   the single most consequential operational fact about this service.
"""
from __future__ import annotations

import argparse
import sys

from .config import settings


def _preflight() -> list[str]:
    return settings.startup_errors()


def main() -> None:
    parser = argparse.ArgumentParser(prog="helix", description="Helix control centre")
    parser.add_argument("--host", default=settings.host,
                        help="bind address (default 127.0.0.1 — widen deliberately)")
    parser.add_argument("--port", type=int, default=settings.port)
    parser.add_argument("--reload", action="store_true", help="auto-reload on source changes")
    parser.add_argument("--log-level", default="info")
    parser.add_argument("--check-config", action="store_true",
                        help="validate configuration and exit without binding a socket")
    args = parser.parse_args()

    errors = _preflight()
    if errors:
        for err in errors:
            print(f"helix: configuration error: {err}", file=sys.stderr)
        if args.check_config:
            sys.exit(1)
        print("helix: refusing to start with an unsafe configuration", file=sys.stderr)
        sys.exit(1)

    if args.check_config:
        print("helix: configuration valid")
        print(f"  bind          {args.host}:{args.port}")
        print(f"  environment   {settings.environment}")
        print(f"  auth mode     {settings.auth.mode}")
        print(f"  database      {settings.database_url.split('://')[0]}")
        print(f"  rate limits   {'enabled' if settings.rate_limits.enabled else 'disabled'}")
        print(f"  checkpoints   {'enabled' if settings.checkpoints.enabled else 'disabled'}")
        return

    import uvicorn

    print(f"▸ Helix on http://{args.host}:{args.port}  (workspaces: open the UI to create one)")
    print(f"  environment={settings.environment} auth={settings.auth.mode} "
          f"rate_limits={'on' if settings.rate_limits.enabled else 'off'}")
    uvicorn.run("helix.api.app:app", host=args.host, port=args.port,
                reload=args.reload, log_level=args.log_level,
                # Graceful shutdown: stop accepting connections, let in-flight
                # requests finish, then run the shutdown handler (which cancels
                # runs, closes browsers and closes the database).
                timeout_graceful_shutdown=int(settings.shutdown.grace_s))


if __name__ == "__main__":
    main()