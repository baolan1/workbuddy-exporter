"""Allow running via `python -m wb_export`."""

import sys
from .cli import main

if __name__ == "__main__":
    sys.exit(main())
