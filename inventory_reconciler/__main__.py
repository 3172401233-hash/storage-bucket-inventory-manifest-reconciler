"""Enable ``python -m inventory_reconciler``."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
