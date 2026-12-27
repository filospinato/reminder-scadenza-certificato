"""Client Sheets reale, con trasporto HTTP sintetico e attese disabilitate."""

import json
import sys
import time
from unittest.mock import Mock

import pytest
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from httplib2 import Response

from reminder_certificati import google_preflight_cli, runtime_cli
from reminder_certificati.admin_initializer import TrasportoStrutturaGoogleApi
from reminder_certificati.admin_migration import TrasportoMigrazioneGoogleApi
from reminder_certificati.admin_schema import crea_schema_amministrativo


def _risposta(stato, dati=None):
    corpo = dati if dati is not None else {"error": {"message": "corpo-riservato"}}
    risposta = Response({"status": str(stato), "content-type": "application/json"})
    return risposta, json.dumps(corpo).encode()


@pytest.fixture
def sheets(monkeypatch):
    monkeypatch.setattr(time, "sleep", Mock())
    http = Mock(spec=["request"])
    http.request.credentials = None
    servizio = build("sheets", "v4", http=http, static_discovery=True, cache_discovery=False)
    monkeypatch.setattr(
        "reminder_certificati.google_runtime.verifica_credenziali_google_temporanee",
        lambda env: None,
    )
    monkeypatch.setattr("googleapiclient.discovery.build", lambda *args, **kwargs: servizio)
    monkeypatch.setenv("ADMIN_SPREADSHEET_ID", "admin-riservato")
    monkeypatch.setenv("OPERATIVO_SPREADSHEET_ID", "sorgente-riservata")
    return servizio, http.request


def _struttura():
    schema = crea_schema_amministrativo()
    schede = [{"properties": {"title": tab.nome}} for tab in schema.tab]
    return [
        _risposta(200, {"sheets": schede}),
        *(_risposta(200, {"values": [tab.intestazioni]}) for tab in schema.tab),
    ]


def test_ritenta_solo_la_lettura_interrotta_senza_ripetere_la_sequenza(sheets):
    servizio, request = sheets
    struttura = TrasportoStrutturaGoogleApi(servizio)
    preview = TrasportoMigrazioneGoogleApi(servizio)
    metadati, intestazioni, *_ = _struttura()
    request.side_effect = [
        _risposta(503), metadati, _risposta(429), intestazioni, _risposta(408), intestazioni,
    ]
    assert "CONFIG" in struttura.elenca_tab(spreadsheet_id="admin")
    for lettore in (struttura, preview):
        assert lettore.leggi_valori(spreadsheet_id="admin", intervallo_a1="'CONFIG'!A1:C1")
    chiamate = request.call_args_list
    assert len(chiamate) == 6
    assert all(c.args[1] == "GET" for c in chiamate)
    assert [c.args[0] for c in chiamate[::2]] == [c.args[0] for c in chiamate[1::2]]
    assert time.sleep.call_count == 3


@pytest.mark.parametrize(
    ("letture_ok", "stato", "tentativi", "fase"),
    [
        (0, 503, 6, "elenco schede amministrative"),
        (1, 429, 6, "intestazioni amministrative CONFIG"),
        (2, 408, 2, "intestazioni amministrative NOTIFICHE"),
        (5, 500, 6, "lettura CONFIG"),
        (0, 403, 1, "elenco schede amministrative"),
        (5, 404, 1, "lettura CONFIG"),
    ],
)
def test_errore_in_avvio_isolato_e_sanitizzato(
    sheets, monkeypatch, tmp_path, capsys, caplog, letture_ok, stato, tentativi, fase
):
    _, request = sheets
    request.side_effect = _struttura()[:letture_ok] + [_risposta(stato)] * tentativi
    riepilogo = tmp_path / "riepilogo.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(riepilogo))
    monkeypatch.setattr(sys, "argv", ["reminder-certificati", "produzione"])
    registro, smtp = Mock(), Mock()
    monkeypatch.setattr(runtime_cli, "RegistroPersistente", registro)
    monkeypatch.setattr(runtime_cli, "TrasportoSmtpMdaemon", smtp)

    assert runtime_cli.main() == 2
    assert request.call_count == letture_ok + tentativi
    for chiamata in request.call_args_list:
        assert chiamata.args[1] == "GET"
        assert "admin-riservato" in chiamata.args[0]
    registro.assert_not_called()
    smtp.assert_not_called()
    assert "riservato" not in caplog.text
    for testo in (capsys.readouterr().out, riepilogo.read_text()):
        assert "GOOGLE_SHEETS_ERROR" in testo
        assert fase in testo and f"HTTP {stato}" in testo
        assert ("temporaneo" in testo) == (tentativi > 1)
        assert ("quote" in testo) == (stato == 429)
        assert "riservat" not in testo and "https://" not in testo


def test_preflight_separa_config_illeggibile_da_schema_invalido(sheets, capsys):
    _, request = sheets
    request.side_effect = [*_struttura(), *[_risposta(503)] * 6]
    assert google_preflight_cli.main() == 2
    output = json.loads(capsys.readouterr().out)
    assert output["error_code"] == "PREFLIGHT_ADMIN_UNREACHABLE"
    assert output["http_status"] == 503 and "CONFIG" in output["message"]
    assert "riservato" not in str(output)


@pytest.mark.parametrize(
    ("letture_ok", "fase"),
    [
        (0, "configurazione degli ID"),
        (1, "intestazioni amministrative CONFIG"),
        (5, "validazione CONFIG"),
    ],
)
def test_errori_locali_non_sono_temporanei(sheets, monkeypatch, capsys, letture_ok, fase):
    _, request = sheets
    if not letture_ok:
        monkeypatch.delenv("ADMIN_SPREADSHEET_ID")
    request.side_effect = _struttura()[:letture_ok] + [_risposta(200, {"values": []})]
    monkeypatch.setattr(sys, "argv", ["reminder-certificati", "produzione"])

    assert runtime_cli.main() == 2
    assert request.call_count == (letture_ok + 1 if letture_ok else 0)
    errore = capsys.readouterr().err
    assert fase in errore
    assert "HTTP" not in errore and "temporaneo" not in errore


def test_nessun_nuovo_tentativo_sulle_scritture(sheets):
    servizio, request = sheets
    request.return_value = _risposta(503)
    with pytest.raises(HttpError):
        TrasportoStrutturaGoogleApi(servizio).scrivi_valori(
            spreadsheet_id="admin", intervallo_a1="'CONFIG'!A1", valori=[["chiave"]]
        )
    assert request.call_count == 1
