"""Run the real app.main as a separate, single-task A07 loopback pilot.

There is no HTTP enrollment, template execution, or production task resolver.
Stop this process to revoke the pilot. Pins are fixed for its lifetime.
"""
import argparse
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory

import uvicorn
from starlette.datastructures import Headers

from app.api.template_render_receipt import load_approved


_HOST = "127.0.0.1"
_ROUTE = "/api/sql/subfield-lineage"


class _LocalRenderTask:
    def __init__(self, app, *, task_id, port):
        self.app = app
        self.task_id = task_id
        self.server = (_HOST, port)
        self.host_header = f"{_HOST}:{port}"

    async def __call__(self, scope, receive, send):
        if (scope["type"] == "http" and scope.get("method") == "POST"
                and scope.get("path") == _ROUTE and scope.get("server") == self.server
                and scope.get("client") and scope["client"][0] == _HOST
                and Headers(scope=scope).getlist("host") == [self.host_header]):
            # The task is a deployment constant, not an HTTP header, origin,
            # cookie, receipt value, or SQL attribute. app.main's existing
            # LocalDeliveryGuard still enforces its normal request limits.
            scope = {**scope, "state": {
                **scope.get("state", {}), "subfield_render_task_id": self.task_id,
            }}
        await self.app(scope, receive, send)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--task-id", required=True)
    cli.add_argument("--registry", required=True)
    cli.add_argument("--registry-sha256", required=True)
    cli.add_argument("--state-dir", type=Path, required=True,
                     help="Existing absolute directory for a fresh isolated database")
    cli.add_argument("--port", type=int, default=0, help="0 selects a free port")
    args = cli.parse_args(argv)
    if not 0 <= args.port <= 65535:
        cli.error("port must be between 0 and 65535")
    if not args.state_dir.is_absolute() or not args.state_dir.is_dir():
        cli.error("state-dir must be an existing absolute directory")
    approved = load_approved(args.registry, args.registry_sha256)
    if approved is None or not any(pin.task_id == args.task_id for pin in approved.values()):
        cli.error("approved registry/digest has no pin for the configured task")

    with (TemporaryDirectory(prefix="a07-isolated-", dir=args.state_dir) as local_state,
          socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener):
        listener.bind((_HOST, args.port))
        port = listener.getsockname()[1]
        os.environ["SQL_LINEAGE_DB"] = str(Path(local_state) / "metadata.sqlite3")
        os.environ["SUBFIELD_RENDER_RECEIPT_FILE"] = args.registry
        os.environ["SUBFIELD_RENDER_RECEIPT_SHA256"] = args.registry_sha256

        # Set the private database and approved registry before app.main imports.
        from app.main import app

        app.add_middleware(_LocalRenderTask, task_id=args.task_id, port=port)
        config = uvicorn.Config(app, host=_HOST, port=port, workers=1, proxy_headers=False)
        print(f"A07_LOCAL_URL=http://{_HOST}:{port}", flush=True)
        server = uvicorn.Server(config)
        server.run(sockets=[listener])
        if not server.started:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
