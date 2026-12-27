"""Preflight Google in sola lettura e con output aggregato."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from typing import Mapping

from .google_preflight import (
    ErrorePreflightGoogle,
    PreflightGoogle,
    TrasportoPreflightGoogleApi,
)
from .google_runtime import ConfigurazioneRisorseGoogle, costruisci_servizio_sheets
from .diagnostics import GOOGLE_SHEETS_ERROR, diagnostica_google, pubblica


def _stampa(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def run(ambiente: Mapping[str, str]) -> int:
    try:
        risorse = ConfigurazioneRisorseGoogle.da_ambiente(ambiente)
        servizio = costruisci_servizio_sheets()
        esito = PreflightGoogle(TrasportoPreflightGoogleApi(servizio)).esegui(risorse=risorse)
        _stampa(
            {
                "operation": "google-preflight",
                "success": True,
                "operativo_headers_ok": esito.operativo_headers_ok,
                "admin_tabs_ok": esito.admin_tabs_ok,
                "admin_headers_ok": esito.admin_headers_ok,
                "admin_config_ok": esito.admin_config_ok,
                "operativo_data_rows_read": esito.operativo_data_rows_read,
                "writes_performed": esito.writes_performed,
                "smtp_checked": esito.smtp_checked,
                "admin_write_verified": esito.admin_write_verified,
                "pii_in_output": False,
            }
        )
        return 0
    except Exception as exc:
        if isinstance(exc, ErrorePreflightGoogle):
            dettaglio = exc.diagnostica
            base = replace(
                GOOGLE_SHEETS_ERROR,
                codice=dettaglio.codice.value,
                titolo=dettaglio.messaggio,
                azione=dettaglio.azione_runbook,
            )
        else:
            base = replace(GOOGLE_SHEETS_ERROR, codice="PREFLIGHT_UNEXPECTED_ERROR")
        d = diagnostica_google(exc, fase="preflight Google", fallback=base)
        pubblica(d)
        payload = {
            "operation": "google-preflight",
            "success": False,
            "error_code": d.codice,
            "message": d.titolo,
            "runbook_action": d.azione,
            "operativo_data_rows_read": 0,
            "writes_performed": 0,
            "smtp_checked": False,
            "pii_in_output": False,
        }
        if d.http is not None:
            payload["http_status"] = d.http
        if not isinstance(exc, ErrorePreflightGoogle):
            tipi_pubblici = (RuntimeError, ValueError, TypeError, TimeoutError, OSError)
            payload["detail"] = type(exc).__name__ if type(exc) in tipi_pubblici else d.codice
        _stampa(payload)
        return 2


def main() -> int:
    return run(os.environ)


if __name__ == "__main__":
    raise SystemExit(main())
