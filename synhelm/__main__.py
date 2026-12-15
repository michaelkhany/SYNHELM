from __future__ import annotations

import sys


def main(argv=None) -> int:
    from . import bootstrap

    args = list(sys.argv[1:] if argv is None else argv)
    bootstrap.ensure_deps(force=bool(args) and args[0] == "setup")

    from . import cli

    return cli.main(args)


if __name__ == "__main__":
    sys.exit(main())
