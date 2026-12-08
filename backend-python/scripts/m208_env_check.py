"""M2-08 environment self-check inside an isolated one-shot container."""
from __future__ import annotations

import sys


def main() -> int:
    print("python", sys.version.split()[0])
    import alembic
    import sqlalchemy
    import psycopg

    print("alembic", alembic.__version__)
    print("sqlalchemy", sqlalchemy.__version__)
    print("psycopg", psycopg.__version__)
    try:
        import arq

        print("arq", getattr(arq, "VERSION", "unknown"))
    except ImportError:
        print("arq", "MISSING")
    try:
        import pytest

        print("pytest", pytest.__version__)
    except ImportError:
        print("pytest", "MISSING")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
