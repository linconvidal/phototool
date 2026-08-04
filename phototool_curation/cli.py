from __future__ import annotations

import argparse
import ipaddress
import os
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from .web import create_curation_app

TAILSCALE_IPV4 = ipaddress.ip_network("100.64.0.0/10")
TAILSCALE_IPV6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def validate_bind_host(host: str) -> str:
    if host == "localhost":
        return host
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "Host must be localhost, a loopback IP, or an explicit Tailscale IP"
        ) from exc
    if address.is_loopback:
        return host
    if address in TAILSCALE_IPV4 or address in TAILSCALE_IPV6:
        return host
    raise argparse.ArgumentTypeError(
        "Refusing non-loopback, non-Tailscale bind address; public and LAN binds are disabled"
    )


def _allowed_host(value: str) -> str:
    if not value or "*" in value or any(char in value for char in "/\\\x00"):
        raise argparse.ArgumentTypeError("Allowed hosts must be exact hostnames or IP addresses")
    return value


def build_parser() -> argparse.ArgumentParser:
    default_cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phototool"
    parser = argparse.ArgumentParser(description="Run the local FastHTML photo curator")
    parser.add_argument("--library", required=True, type=Path, help="Configured photo library root")
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=default_cache,
        help="Rebuildable cache outside the library",
    )
    parser.add_argument(
        "--host",
        type=validate_bind_host,
        default="127.0.0.1",
        help="Loopback by default; pass a numeric Tailscale IP explicitly",
    )
    parser.add_argument("--port", type=int, default=5001)
    parser.add_argument(
        "--enable-write",
        action="store_true",
        help="Allow conflict-safe XMP sidecar updates in the configured library",
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        type=_allowed_host,
        help="Additional exact HTTP Host value, such as a tailnet DNS name",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    if not 1 <= arguments.port <= 65535:
        raise SystemExit("Port must be between 1 and 65535")
    allowed_hosts = {
        "127.0.0.1",
        "localhost",
        "[::1]",
        arguments.host,
        *arguments.allowed_host,
    }
    app = create_curation_app(
        arguments.library,
        arguments.cache_dir,
        write_enabled=arguments.enable_write,
        allowed_hosts=tuple(sorted(allowed_hosts)),
    )
    uvicorn.run(app, host=arguments.host, port=arguments.port, reload=False)
    return 0
