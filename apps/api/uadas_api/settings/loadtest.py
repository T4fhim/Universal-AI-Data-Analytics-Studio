from __future__ import annotations

from .dev import *  # noqa: F403
from .dev import UADAS_API

UADAS_API = {
    **UADAS_API,
    "throttles": {"render": "1000000/3600", "preview": "1000000/60"},
}
