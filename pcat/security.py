from __future__ import annotations

import os


def reject_root_process(operation: str) -> None:
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
        raise PermissionError(
            f"Refusing to {operation} as root. Run pcat as a regular user; "
            "pcat does not provide an operating-system sandbox."
        )
