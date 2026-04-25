#!/usr/bin/env python3
"""CLI entrypoint for manual KFC H5 login-state capture."""

from kfc_auth_state import bootstrap_main


if __name__ == "__main__":
    raise SystemExit(bootstrap_main())
