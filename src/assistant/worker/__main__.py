"""``python -m assistant.worker``."""

import sys

from assistant.worker.process import main

if __name__ == "__main__":
    sys.exit(main())
