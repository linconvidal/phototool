from __future__ import annotations

import argparse

import pytest

from phototool_curation.cli import build_parser, validate_bind_host


def test_cli_defaults_to_loopback_and_read_only():
    arguments = build_parser().parse_args(["--library", "/tmp/library"])

    assert arguments.host == "127.0.0.1"
    assert arguments.enable_write is False


@pytest.mark.parametrize(
    "host", ["localhost", "127.0.0.1", "::1", "100.68.177.12", "fd7a:115c:a1e0::1234"]
)
def test_loopback_and_explicit_tailscale_bind_addresses_are_accepted(host: str):
    assert validate_bind_host(host) == host


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "8.8.8.8", "example.com"])
def test_public_lan_and_unspecified_bind_addresses_are_rejected(host: str):
    with pytest.raises(argparse.ArgumentTypeError):
        validate_bind_host(host)


def test_allowed_host_rejects_wildcards():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--library", "/tmp/library", "--allowed-host", "*.example.test"])
