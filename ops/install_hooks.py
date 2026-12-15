"""Install (or remove) the Claude Hub hooks: a short way to run `python -m hub.setup hooks`.

    python ops/install_hooks.py               # install into every profile of config.json
    python ops/install_hooks.py --dry-run     # show what would change
    python ops/install_hooks.py --uninstall   # remove only the hub's hooks
    python ops/install_hooks.py --settings X  # work on specific settings.json files
    python ops/install_hooks.py --diff        # also print the changes as a diff

Everything is done by hub/setup.py (see its text for what is changed, the backups and how
uninstall puts a file back); --profiles, --home and --data-dir are passed on to it.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hub import setup  # noqa: E402


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    action = "uninstall" if "--uninstall" in args else "install"
    return setup.main(["hooks", action] + [a for a in args if a != "--uninstall"])


if __name__ == "__main__":
    sys.exit(main())
