"""Legacy ``techfig`` command line entry point (deprecated).

Runs the ``scintillate`` CLI unchanged.  Installed as the ``techfig`` console
script for one release so existing scripts and skill callers keep working.
"""

import sys


def main() -> None:
    sys.stderr.write(
        "warning: 'techfig' is deprecated and has been renamed to 'scintillate'; "
        "the 'techfig' command will be removed in a future release.\n"
    )
    from scintillate.cli import main as scintillate_main

    scintillate_main()


if __name__ == "__main__":
    main()
