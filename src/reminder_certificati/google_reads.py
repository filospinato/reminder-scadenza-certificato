"""Tentativi limitati per le sole letture di Google Sheets."""

from __future__ import annotations

import random
import time
from typing import Any


def esegui_lettura_google(richiesta: Any) -> Any:
    # Il client applica il backoff a 429, 5xx e alcuni errori di trasporto.
    try:
        return richiesta.execute(num_retries=5)
    except Exception as exc:
        if getattr(getattr(exc, "resp", None), "status", None) != 408:
            raise
    # Il client non ritenta HTTP 408. Una sola nuova lettura, senza
    # riavviare il ciclo di retry se cambia il tipo di errore.
    time.sleep(1 + random.random())
    return richiesta.execute(num_retries=0)
