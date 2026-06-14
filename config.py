"""Configuration for Brother QL Bridge."""

# TCP server settings
TCP_HOST = "0.0.0.0"  # Listen on all interfaces
TCP_PORT = 9100       # Standard raw printing port

# USB printer settings
# Set to None for auto-detection, or specify like "usb://0x04f9:0x2028"
USB_DEVICE = None

# Multi-printer support
# ---------------------
# Leave PRINTERS empty to run a single printer using TCP_PORT / USB_DEVICE above
# (the original behaviour). To drive several USB printers from one Pi, list them
# here — one TCP port per printer. Each printer is pinned to a physical unit by
# its USB serial number, so the mapping survives unplug/replug.
#
# NOTE: the serial→port mapping is specific to each Pi, so don't set it here in
# the git-tracked file (the nightly auto-update does `git reset --hard` and would
# wipe it). Instead create an untracked `config_local.py` next to this file — see
# `config_local.py.example`. Anything it defines overrides the values above.
#
# Run `python bridge.py --list` to discover the serial of each connected printer.
PRINTERS = []

# Printer model (used for brother_ql compatibility)
PRINTER_MODEL = "QL-570"

# Logging
LOG_LEVEL = "INFO"


# Per-host overrides (untracked). config_local.py is gitignored, so it survives
# the nightly `git reset --hard` auto-update. It can override any setting above,
# most usefully PRINTERS.
try:
    from config_local import *  # noqa: F401,F403
except ImportError:
    pass
