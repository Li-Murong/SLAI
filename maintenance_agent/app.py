"""Compatibility entry point; implementation lives in cli/app.py."""
from cli.app import main

if __name__ == "__main__":
    raise SystemExit(main())
