"""Fake Host process entry. Real OCX mode is refused."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .host import read_authkey_from_stdin, serve_fake_host


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fake OCX Host (no real Kiwoom OCX)")
    parser.add_argument("--fake", action="store_true", help="required: Fake Host only")
    parser.add_argument("--real-ocx", action="store_true", help="refused in this stage")
    parser.add_argument("--pipe", required=True)
    parser.add_argument("--lock-file", required=True)
    parser.add_argument("--ready-file", default="")
    parser.add_argument("--allow-stock", required=True)
    parser.add_argument("--delay-sec", type=float, default=0.0)
    parser.add_argument("--tamper", default="")
    parser.add_argument("--unclear-response", action="store_true")
    parser.add_argument("--fail-start", action="store_true")
    args = parser.parse_args(argv)
    if args.real_ocx or not args.fake:
        sys.stderr.write("Real OCX Host execution is not approved.\n")
        return 2
    if args.fail_start:
        sys.stderr.write("Host start failed by request.\n")
        return 3
    authkey = read_authkey_from_stdin()
    stocks = [item.strip() for item in str(args.allow_stock).split(",") if item.strip()]
    ready = Path(args.ready_file) if args.ready_file else None
    return serve_fake_host(
        pipe_address=args.pipe,
        authkey=authkey,
        lock_file=Path(args.lock_file),
        allowed_stock_codes=stocks,
        delay_sec=float(args.delay_sec),
        tamper=str(args.tamper or ""),
        unclear_response=bool(args.unclear_response),
        ready_file=ready,
    )


if __name__ == "__main__":
    raise SystemExit(main())
