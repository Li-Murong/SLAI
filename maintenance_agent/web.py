"""Compatibility entry point for the web application."""
from web.server import main, make_server

if __name__ == "__main__":
    raise SystemExit(main())
