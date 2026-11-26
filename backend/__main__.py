"""命令行入口。

用法：
    python3 -m backend serve [--data DIR] [--state FILE] [--host H] [--port N]
    python3 -m backend accept CASE [--at ISO] [--revision N]
    python3 -m backend show CASE [acceptance|plan|settlement|customer]
    python3 -m backend factory
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .api import make_server
from .errors import ExchangeError
from .service import Service

DEFAULT_DATA = Path(__file__).resolve().parents[1] / "inputs"
DEFAULT_STATE = Path(__file__).resolve().parents[1] / ".state" / "exchange.json"


def _print(payload) -> None:
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="backend", description=__doc__)
    parser.add_argument("--data", default=str(DEFAULT_DATA))
    parser.add_argument("--state", default=str(DEFAULT_STATE))
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="启动 JSON API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)

    accept = sub.add_parser("accept", help="受理核对")
    accept.add_argument("case")
    accept.add_argument("--at", default=None)
    accept.add_argument("--revision", type=int, default=None)

    show = sub.add_parser("show", help="查看视图")
    show.add_argument("case", nargs="?")
    show.add_argument("view", nargs="?", default="settlement",
                      choices=["acceptance", "plan", "settlement", "customer"])

    sub.add_parser("factory", help="厂方视图")

    args = parser.parse_args(argv)
    state = Path(args.state)
    service = Service.open(state, data_dir=args.data)

    try:
        if args.command == "serve":
            server = make_server(service, args.host, args.port)
            host, port = server.server_address
            print(f"listening on http://{host}:{port} (data={service.engine.purchase.id})",
                  file=sys.stderr)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            return 0
        if args.command == "accept":
            payload = {}
            if args.at:
                payload["accepted_at"] = args.at
            if args.revision is not None:
                payload["revision"] = args.revision
            _print(service.accept(args.case, payload))
            return 0
        if args.command == "show":
            if args.case is None:
                _print(service.summary())
                return 0
            view = args.view
            if view == "acceptance":
                _print(service.acceptance(args.case))
            elif view == "plan":
                _print(service.plan(args.case))
            elif view == "customer":
                _print(service.customer(args.case))
            else:
                _print(service.settlement(args.case))
            return 0
        if args.command == "factory":
            _print(service.factory())
            return 0
    except ExchangeError as exc:
        json.dump(exc.as_dict(), sys.stderr, ensure_ascii=False, indent=2)
        sys.stderr.write("\n")
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
